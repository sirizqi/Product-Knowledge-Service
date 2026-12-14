import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID, uuid4

import asyncpg
import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator
from scalar_fastapi import get_scalar_api_reference

from app.accounts import ChatActor, ChatIdentity, router as accounts_router
from app.activity import record_activity
from app.admin import UserID, initialize_admin, lock_user, public_settings, reject_deleted_user, require_admin, router as settings_router
from app.agent_defaults import initialize_agents
from app.agent_policy import AgentPolicy, SENSITIVE, read_policy
from app.agents import router as agents_router
from app.ai_routers import router as ai_routers_router, sync_router_config
from app.ai_settings import configured_agent, lock_ai_settings, router as ai_settings_router
from app.branding import DEFAULT_BRAND_NAME
from app.connector_catalog import seed_connector_platforms
from app.connections import router as connections_router
from app.core_connectors import core_overrides, migrate_core_credentials
from app.harness import AIHarness, AgentError, KnowledgeReply
from app.harnesses import open_harness, router as harnesses_router
from app.insights import router as insights_router
from app.knowledge_documents import retrieve_knowledge, router as knowledge_documents_router
from app.opencode import question_key
from app.provider_oauth import router as provider_oauth_router
from app.reply_languages import LANGUAGE_NAMES, ReplyLanguage, reply_text

logger = logging.getLogger(__name__)


@dataclass
class LiveTurn:
    changed: asyncio.Event = field(default_factory=asyncio.Event)


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.live = {}
    app.state.tasks = set()

    async with asyncpg.create_pool(
        host=os.environ["POSTGRES_HOST"],
        database=os.environ["POSTGRES_DB"],
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        min_size=1,
        max_size=10,
    ) as db, open_harness() as harness:
        app.state.harness = harness
        async with db.acquire() as conn, conn.transaction():
            await conn.execute(Path(__file__).with_name("schema.sql").read_text())
            await initialize_admin(app, conn)
            await lock_ai_settings(conn)
            await initialize_agents(conn)
            await seed_connector_platforms(conn)
            await migrate_core_credentials(app.state, conn)
            await sync_router_config(app.state, conn)
            await conn.execute("""
                WITH interrupted AS (
                    UPDATE turns SET status = 'failed', finished_at = now(), failure_code = 'server_restart'
                    WHERE status = 'running' RETURNING id, conversation_id
                ), logged AS (
                    INSERT INTO activity_events
                        (actor_role, user_id, action, conversation_id, turn_id, failure_code)
                    SELECT c.owner_role, c.owner_id, 'chat_failed', c.id, i.id, 'server_restart'
                    FROM interrupted i JOIN conversations c ON c.id = i.conversation_id
                    ON CONFLICT (conversation_id, turn_id, action) DO NOTHING
                )
                UPDATE conversations SET opencode_session_id = NULL
                WHERE id IN (SELECT conversation_id FROM interrupted)
            """)
        app.state.db = db
        try:
            yield
        finally:
            tasks = list(app.state.tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(
    title=f"{DEFAULT_BRAND_NAME} API",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
)
app.include_router(settings_router)
app.include_router(accounts_router)
app.include_router(ai_settings_router)
app.include_router(provider_oauth_router)
app.include_router(ai_routers_router)
app.include_router(agents_router)
app.include_router(knowledge_documents_router)
app.include_router(connections_router)
app.include_router(harnesses_router)
app.include_router(insights_router)


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    route = request.scope.get("route")
    if route and (route.path.startswith("/admin/") or route.path.startswith("/auth/") or route.path == "/me"):
        errors = [{key: error[key] for key in ("type", "loc", "msg")} for error in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": errors})
    return await request_validation_exception_handler(request, exc)


@app.get("/docs", include_in_schema=False, response_class=HTMLResponse)
async def api_reference(request: Request):
    prefix = request.scope.get("root_path", "").rstrip("/")
    branding = await public_settings(request)
    return get_scalar_api_reference(
        openapi_url=f"{prefix}{app.openapi_url}",
        title=branding.browser_title or branding.name,
        scalar_js_url=f"{prefix}/docs/scalar.js",
        scalar_favicon_url=str(branding.favicon_url or branding.icon_url or f"{prefix}/docs/favicon.svg"),
        show_developer_tools="never",
        telemetry=False,
    )


@app.get("/docs/favicon.svg", include_in_schema=False)
async def scalar_favicon():
    return FileResponse(Path(__file__).with_name("assets") / "lokaai.svg", media_type="image/svg+xml")


@app.get("/docs/scalar.js", include_in_schema=False)
async def scalar_script():
    return FileResponse(
        Path(__file__).resolve().parents[1] / "scalar.js",
        media_type="application/javascript",
    )


PageLimit = Annotated[int, Query(ge=1, le=100)]
PageOffset = Annotated[int, Query(ge=0)]


ConversationTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]


class ConversationInput(BaseModel):
    title: ConversationTitle


class ConversationUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: ConversationTitle | None = None
    pinned: bool | None = None

    @model_validator(mode="after")
    def validate_update(self):
        if not self.model_fields_set or any(getattr(self, key) is None for key in self.model_fields_set):
            raise ValueError("Supply a title or a pin state")
        return self


class PinInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pinned: bool


class ConversationItem(BaseModel):
    id: UUID
    title: str
    created_at: datetime
    pinned_at: datetime | None
    deleted_at: datetime | None


class TurnInput(BaseModel):
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]
    request_id: UUID | None = None
    preferred_language: ReplyLanguage = "id"


class TurnAccepted(BaseModel):
    id: UUID
    events_url: str


class TurnHistoryItem(BaseModel):
    id: UUID
    conversation_id: UUID
    question: str
    answer: str | None
    model: str | None
    reply_type: Literal["answer", "clarification", "unverified", "greeting", "out_of_scope"] | None
    status: Literal["running", "completed", "failed"]
    sources: list[str]
    created_at: datetime
    finished_at: datetime | None
    failure_code: str | None
    retry_at: datetime | None
    pinned_at: datetime | None
    deleted_at: datetime | None


TURN_COLUMNS = """id, conversation_id, question, answer, status, sources,
                  created_at, finished_at, failure_code, retry_at, model, reply_type, pinned_at, deleted_at"""
CONVERSATION_COLUMNS = "id, title, created_at, pinned_at, deleted_at"


@app.get("/health")
async def health(request: Request):
    try:
        await request.app.state.db.fetchval("SELECT 1")
        await request.app.state.harness.version()
    except (httpx.HTTPError, asyncpg.PostgresError, OSError) as exc:
        raise HTTPException(503, "Backend dependency unavailable") from exc
    return {"status": "ok"}


@app.post("/conversations", status_code=201, response_model=ConversationItem)
async def create_conversation(body: ConversationInput, request: Request, user: ChatActor):
    async with request.app.state.db.acquire() as conn, conn.transaction():
        await ensure_chat_write_access(conn, user)
        row = await conn.fetchrow(
            f"""INSERT INTO conversations (id, owner_id, title, owner_role) VALUES ($1, $2, $3, $4)
                RETURNING {CONVERSATION_COLUMNS}""",
            uuid4(), user.user_id, body.title, user.role,
        )
        await record_activity(conn, user.role, user.user_id, "conversation_created", conversation_id=row["id"])
    return dict(row)


@app.get("/conversations", response_model=list[ConversationItem])
async def list_conversations(
    request: Request, user: ChatActor, limit: PageLimit = 30, offset: PageOffset = 0,
):
    return await load_conversations(request.app.state.db, user, limit, offset)


async def load_conversations(db, user: ChatIdentity, limit: int, offset: int, *, include_deleted: bool = False):
    rows = await db.fetch(
        f"""SELECT {CONVERSATION_COLUMNS} FROM conversations
            WHERE owner_id = $1 AND owner_role = $4 AND ($5 OR deleted_at IS NULL)
            ORDER BY pinned_at DESC NULLS LAST, created_at DESC, id DESC LIMIT $2 OFFSET $3""",
        user.user_id, limit, offset, user.role, include_deleted,
    )
    return [dict(row) for row in rows]


@app.get("/admin/users/{user_id}/conversations", dependencies=[Depends(require_admin)], response_model=list[ConversationItem])
async def admin_conversations(
    user_id: UserID, request: Request, limit: PageLimit = 30, offset: PageOffset = 0, include_deleted: bool = True,
):
    """Daftar percakapan pengguna, termasuk percakapan yang dihapus lunak."""
    return await load_conversations(
        request.app.state.db, ChatIdentity("user", user_id), limit, offset, include_deleted=include_deleted,
    )


async def ensure_chat_write_access(conn, user: ChatIdentity):
    if user.role == "user":
        await lock_user(conn, user.user_id)
        await reject_deleted_user(conn, user.user_id, status_code=401)


async def owned_conversation(
    db, conversation_id: UUID, user: ChatIdentity, *, for_update: bool = False, include_deleted: bool = False,
):
    query = """SELECT id, title, opencode_session_id, deleted_at FROM conversations
               WHERE id = $1 AND owner_id = $2 AND owner_role = $3 AND ($4 OR deleted_at IS NULL)"""
    if for_update:
        query += " FOR UPDATE"
    row = await db.fetchrow(
        query, conversation_id, user.user_id, user.role, include_deleted,
    )
    if row is None:
        raise HTTPException(404, "Conversation not found")
    return row


@app.patch("/conversations/{conversation_id}", response_model=ConversationItem)
async def update_conversation(conversation_id: UUID, body: ConversationUpdate, request: Request, user: ChatActor):
    """Mengganti judul, menyematkan, atau melepas sematan percakapan milik sendiri."""
    async with request.app.state.db.acquire() as conn, conn.transaction():
        await ensure_chat_write_access(conn, user)
        await owned_conversation(conn, conversation_id, user, for_update=True)
        row = await conn.fetchrow(
            f"""UPDATE conversations SET title = COALESCE($2, title),
                pinned_at = CASE WHEN $3 THEN COALESCE(pinned_at, statement_timestamp())
                                 WHEN NOT $3 THEN NULL ELSE pinned_at END
                WHERE id = $1 RETURNING {CONVERSATION_COLUMNS}""",
            conversation_id, body.title, body.pinned,
        )
    return dict(row)


@app.delete(
    "/conversations/{conversation_id}",
    status_code=204,
    response_class=Response,
    summary="Hapus percakapan",
    responses={
        404: {"description": "Percakapan tidak ditemukan."},
        409: {"description": "Jawaban masih dalam proses."},
        503: {"description": "Sesi harness belum dapat dihapus."},
    },
)
async def delete_conversation(conversation_id: UUID, request: Request, user: ChatActor):
    """User menyembunyikan percakapan. Admin menghapus percakapannya secara permanen."""
    await remove_chat(request.app.state, user, user, conversation_id)


@app.delete("/admin/users/{user_id}/conversations/{conversation_id}", status_code=204, response_class=Response,
            dependencies=[Depends(require_admin)])
async def purge_user_conversation(user_id: UserID, conversation_id: UUID, request: Request):
    """Menghapus percakapan pengguna secara permanen, termasuk yang dihapus lunak."""
    await remove_chat(request.app.state, ChatIdentity("admin", "admin"), ChatIdentity("user", user_id), conversation_id)


async def remove_chat(state, actor: ChatIdentity, owner: ChatIdentity, conversation_id: UUID, turn_id: UUID | None = None):
    permanent = actor.role == "admin"
    async with state.db.acquire() as conn, conn.transaction():
        await ensure_chat_write_access(conn, actor)
        conversation = await owned_conversation(conn, conversation_id, owner, for_update=True, include_deleted=permanent)
        if turn_id is not None:
            await require_turn(conn, conversation_id, turn_id, include_deleted=permanent)
        if await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM turns WHERE conversation_id = $1 AND status = 'running')", conversation_id,
        ):
            raise HTTPException(409, "A turn is still running. Try again when it finishes.")

        if permanent:
            await remove_harness_sessions(state, conn, conversation)
        if turn_id is not None:
            if permanent:
                await conn.execute("DELETE FROM turns WHERE id = $1", turn_id)
            else:
                await conn.execute("UPDATE turns SET deleted_at = statement_timestamp(), pinned_at = NULL WHERE id = $1", turn_id)
            # The next answer rebuilds context without the removed turn from PostgreSQL.
            await conn.execute("UPDATE conversations SET opencode_session_id = NULL WHERE id = $1", conversation_id)
        elif permanent:
            await conn.execute("DELETE FROM turns WHERE conversation_id = $1", conversation_id)
            await conn.execute("DELETE FROM conversations WHERE id = $1", conversation_id)
        else:
            await conn.execute(
                "UPDATE conversations SET deleted_at = statement_timestamp(), pinned_at = NULL WHERE id = $1", conversation_id,
            )
        await record_activity(
            conn, actor.role, actor.user_id,
            ("conversation_purged" if permanent else "conversation_deleted") if turn_id is None
            else ("turn_purged" if permanent else "turn_deleted"),
            conversation_id=conversation_id, turn_id=turn_id, target_user_id=owner.user_id if actor != owner else None,
        )


async def remove_harness_sessions(state, conn, conversation):
    ids = {row["id"] for row in await conn.fetch(
        "SELECT id FROM conversation_harness_sessions WHERE conversation_id = $1", conversation["id"],
    )}
    if conversation["opencode_session_id"]:
        ids.add(conversation["opencode_session_id"])
    try:
        async with asyncio.timeout(8):
            for session_id in ids:
                await state.harness.delete_session(session_id)
    except (httpx.HTTPError, TimeoutError) as exc:
        raise HTTPException(503, "Could not delete the harness sessions. Try again.") from exc
    await conn.execute("DELETE FROM conversation_harness_sessions WHERE conversation_id = $1", conversation["id"])


async def require_turn(conn, conversation_id: UUID, turn_id: UUID, *, include_deleted: bool = False):
    row = await conn.fetchrow(
        "SELECT status FROM turns WHERE conversation_id = $1 AND id = $2 AND ($3 OR deleted_at IS NULL)",
        conversation_id, turn_id, include_deleted,
    )
    if row is None:
        raise HTTPException(404, "Turn not found")
    return row


@app.patch("/conversations/{conversation_id}/turns/{turn_id}", response_model=TurnHistoryItem)
async def pin_turn(conversation_id: UUID, turn_id: UUID, body: PinInput, request: Request, user: ChatActor):
    """Menyematkan atau melepas sematan pesan beserta jawabannya."""
    async with request.app.state.db.acquire() as conn, conn.transaction():
        await ensure_chat_write_access(conn, user)
        await owned_conversation(conn, conversation_id, user, for_update=True)
        row = await conn.fetchrow(
            f"""UPDATE turns SET pinned_at = CASE WHEN $3 THEN COALESCE(pinned_at, statement_timestamp()) ELSE NULL END
                WHERE conversation_id = $1 AND id = $2 AND deleted_at IS NULL RETURNING {TURN_COLUMNS}""",
            conversation_id, turn_id, body.pinned,
        )
        if row is None:
            raise HTTPException(404, "Turn not found")
    return dict(row)


@app.delete("/conversations/{conversation_id}/turns/{turn_id}", status_code=204, response_class=Response)
async def delete_turn(conversation_id: UUID, turn_id: UUID, request: Request, user: ChatActor):
    """Menghapus satu pesan dan jawabannya. Penghapusan permanen khusus admin."""
    await remove_chat(request.app.state, user, user, conversation_id, turn_id)


@app.delete("/admin/users/{user_id}/conversations/{conversation_id}/turns/{turn_id}", status_code=204,
            response_class=Response, dependencies=[Depends(require_admin)])
async def purge_user_turn(user_id: UserID, conversation_id: UUID, turn_id: UUID, request: Request):
    """Menghapus satu pesan pengguna beserta jawabannya secara permanen."""
    await remove_chat(request.app.state, ChatIdentity("admin", "admin"), ChatIdentity("user", user_id), conversation_id, turn_id)


@app.get("/conversations/{conversation_id}/turns", summary="Lihat riwayat chat")
async def history(
    conversation_id: UUID, request: Request, user: ChatActor,
    limit: PageLimit = 30, offset: PageOffset = 0, pinned_only: bool = False,
) -> list[TurnHistoryItem]:
    """Mengembalikan daftar giliran chat yang sudah dikirim, dari yang terbaru.

    Percakapan baru mengembalikan array kosong sampai pertanyaan pertama dikirim.
    Field `answer` bernilai null saat giliran masih berjalan atau gagal.
    """
    return await load_history(request.app.state.db, conversation_id, user, limit, offset, pinned_only=pinned_only)


@app.get("/admin/users/{user_id}/conversations/{conversation_id}/turns", dependencies=[Depends(require_admin)])
async def admin_history(
    user_id: UserID, conversation_id: UUID, request: Request, limit: PageLimit = 30, offset: PageOffset = 0,
    include_deleted: bool = True,
) -> list[TurnHistoryItem]:
    """Membaca riwayat chat pengguna beserta jawaban, sumber, dan status."""
    return await load_history(
        request.app.state.db, conversation_id, ChatIdentity("user", user_id), limit, offset, include_deleted=include_deleted,
    )


async def load_history(
    db, conversation_id: UUID, user: ChatIdentity, limit: int, offset: int, *,
    include_deleted: bool = False, pinned_only: bool = False,
):
    await owned_conversation(db, conversation_id, user, include_deleted=include_deleted)
    rows = await db.fetch(
        f"""SELECT {TURN_COLUMNS} FROM turns WHERE conversation_id = $1 AND ($4 OR deleted_at IS NULL)
            AND ($4 OR EXISTS (SELECT 1 FROM conversations WHERE id = $1 AND deleted_at IS NULL))
            AND (NOT $5 OR pinned_at IS NOT NULL)
            ORDER BY created_at DESC, id DESC LIMIT $2 OFFSET $3""",
        conversation_id, limit, offset, include_deleted, pinned_only,
    )
    return [TurnHistoryItem.model_validate(dict(row)) for row in rows]


@app.post("/conversations/{conversation_id}/turns", status_code=202, summary="Kirim pertanyaan")
async def start_turn(
    conversation_id: UUID, body: TurnInput, request: Request, user: ChatActor,
) -> TurnAccepted:
    """Memulai giliran chat. Buka `events_url` untuk mengikuti proses jawabannya."""
    state = request.app.state
    async with state.db.acquire() as conn, conn.transaction():
        await ensure_chat_write_access(conn, user)
        conversation = await owned_conversation(conn, conversation_id, user, for_update=True)
        turn_id = body.request_id or uuid4()
        saved = await conn.fetchrow(
            "SELECT conversation_id, question, deleted_at FROM turns WHERE id = $1", turn_id,
        )
        if saved:
            if saved["conversation_id"] != conversation_id or saved["question"] != body.question or saved["deleted_at"]:
                raise HTTPException(409, "Request ID already used")
        else:
            try:
                await conn.execute(
                    "INSERT INTO turns (id, conversation_id, question) VALUES ($1, $2, $3)",
                    turn_id, conversation_id, body.question,
                )
            except asyncpg.UniqueViolationError as exc:
                raise HTTPException(409, "A turn is already running or this request ID is in use") from exc
            await record_activity(
                conn, user.role, user.user_id, "chat_sent", conversation_id=conversation_id, turn_id=turn_id,
            )
    if not saved:
        live = state.live[turn_id] = LiveTurn()
        task = asyncio.create_task(run_turn(state, conversation, user, turn_id, body.question, live, body.preferred_language))
        state.tasks.add(task)
        task.add_done_callback(state.tasks.discard)

    return TurnAccepted(
        id=turn_id,
        events_url=f"/conversations/{conversation_id}/turns/{turn_id}/events",
    )


@app.get(
    "/conversations/{conversation_id}/turns/{turn_id}/events",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}}},
)
async def turn_events(conversation_id: UUID, turn_id: UUID, request: Request, user: ChatActor):
    state = request.app.state
    await owned_conversation(state.db, conversation_id, user)

    async def load_turn():
        return await state.db.fetchrow(
            """SELECT status, answer, sources, failure_code, retry_at, model, reply_type
               FROM turns WHERE conversation_id = $1 AND id = $2 AND deleted_at IS NULL
               AND EXISTS (SELECT 1 FROM conversations WHERE id = $1 AND deleted_at IS NULL)""",
            conversation_id, turn_id,
        )

    if await load_turn() is None:
        raise HTTPException(404, "Turn not found")

    async def events():
        last_sent = monotonic()
        while True:
            live = state.live.get(turn_id)
            if live:
                live.changed.clear()
            row = await load_turn()
            if row is None:
                yield sse_event(
                    "failed", {"code": "conversation_deleted", "message": "Percakapan sudah dihapus."},
                )
                return
            if row["status"] == "completed":
                yield sse_event(
                    "done",
                    {
                        "status": row["status"], "answer": row["answer"],
                        "sources": row["sources"], "model": row["model"], "reply_type": row["reply_type"],
                    },
                )
                return
            if row["status"] == "failed":
                code = row["failure_code"] or "agent_error"
                message = "Jawaban gagal dibuat."
                if code == "model_rate_limited":
                    message = "Batas penggunaan model tercapai. Coba lagi saat kuota tersedia."
                data = {"code": code, "message": message}
                if row["retry_at"] is not None:
                    data["retry_at"] = row["retry_at"].isoformat()
                yield sse_event("failed", data)
                return
            if monotonic() - last_sent >= 15:
                last_sent = monotonic()
                yield ": keepalive\n\n"
            if live:
                try:
                    await asyncio.wait_for(live.changed.wait(), timeout=1)
                except TimeoutError:
                    pass
            else:
                await asyncio.sleep(0.25)

    return StreamingResponse(
        events(), media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


def sse_event(name: str, data: dict) -> str:
    return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def direct_reply(decision: str, policy: AgentPolicy | None, locale: str) -> KnowledgeReply | None:
    kinds = {"GREETING": "greeting", "CLARIFY": "clarification",
             "OUT_OF_SCOPE": "out_of_scope", "RESTRICTED": "out_of_scope"}
    if decision not in kinds:
        return None
    if decision == "GREETING":
        text = (reply_text(locale, "greeting_named", name=policy.display_name)
                if policy else reply_text(locale, "greeting"))
    elif decision == "CLARIFY":
        if locale == "id" and policy:
            address = {"formal": "Anda", "neutral": "kamu", "casual": "lo"}[policy.language_register]
            text = f"Layanan, proyek, atau dokumen apa yang {address} maksud?"
        else:
            text = reply_text(locale, "clarify")
    else:
        text = policy.refusal(locale) if policy else reply_text(locale, "out_of_scope")
    return KnowledgeReply(text, kinds[decision])


async def knowledge_context(db, policy: AgentPolicy | None, question: str, strategy: str):
    if strategy == "context" and policy:
        if policy.max_age_days and policy.context_updated_on < date.today() - timedelta(days=policy.max_age_days):
            return []
        return [{"text": policy.context_text, "url": str(policy.context_url), "owner": policy.knowledge_owner,
                 "updated_on": policy.context_updated_on.isoformat() if policy.context_updated_on else None}]
    if strategy == "rag" and policy:
        return await retrieve_knowledge(db, question, policy.max_age_days)
    return None


async def workspace_sources(state, agent: AIHarness) -> AIHarness:
    core, supplemental = await asyncio.gather(
        core_overrides(state), state.db.fetch("SELECT name FROM knowledge_connectors WHERE enabled ORDER BY name"),
    )
    return agent.with_knowledge_sources(
        [settings["url"] for settings in core.values() if settings.get("url")],
        [settings["organization"] for settings in core.values() if settings.get("organization")],
        [row["name"] for row in supplemental],
    )


async def run_turn(
    state, conversation, user: ChatIdentity, turn_id: UUID, question: str,
    live: LiveTurn, preferred_language: ReplyLanguage = "id",
):
    db, agent = state.db, state.harness
    conversation_id = conversation["id"]
    session_id = None
    temporary_session = False
    reset_session = False
    try:
        async with asyncio.timeout(180):
            agent = await configured_agent(state)
            policy = read_policy(await db.fetchval("SELECT policy FROM agent_settings WHERE agent_id = 'product-knowledge'"))
            previous = await db.fetch(
                """SELECT question, answer, reply_type FROM turns
                   WHERE conversation_id = $1 AND status = 'completed' AND deleted_at IS NULL
                   ORDER BY created_at DESC, id DESC LIMIT 6""",
                conversation_id,
            )
            context = [
                {"question": SENSITIVE.sub("[redacted]", row["question"][:2000]),
                 "reply": SENSITIVE.sub("[redacted]", row["answer"][:2000]), "reply_type": row["reply_type"]}
                for row in reversed(previous)
            ]
            if SENSITIVE.search(question):
                decision, detected = "RESTRICTED", ""
            else:
                decision, _, detected = (
                    await agent.classify(question, context, include_locale=policy is None or policy.language == "auto")
                ).partition(" ")
            if policy and policy.language != "auto":
                locale = policy.language
            else:
                locale = detected if detected in LANGUAGE_NAMES else preferred_language
            output = direct_reply(decision, policy, locale)
            strategy = "live" if decision == "LIVE" else policy.strategy if policy else "tools"
            live_connector = policy.live_connector if policy and strategy == "live" else ""
            previous_clarification = context[-1]["reply"] if context and context[-1]["reply_type"] == "clarification" else None
            if policy and output and output.kind == "clarification" and previous_clarification:
                if question_key(output.text) == question_key(previous_clarification):
                    output = KnowledgeReply(policy.unknown(locale), "unverified")
            if not output:
                if strategy == "live" and (
                    not live_connector or not await db.fetchval(
                        "SELECT enabled FROM knowledge_connectors WHERE name = $1 AND kind = 'mcp'", live_connector,
                    )
                ):
                    output = KnowledgeReply(policy.unknown(locale) if policy else reply_text(locale, "unknown"), "unverified")
                search = f"{context[-1]['question']}\n{question}" if previous_clarification else question
                local_context = await knowledge_context(db, policy, search, strategy)
                if local_context == []:
                    output = KnowledgeReply(policy.unknown(locale), "unverified")
                elif strategy == "tools":
                    agent = await workspace_sources(state, agent)
                    if not (agent.required_platforms or agent.supplemental_connections):
                        output = KnowledgeReply(policy.unknown(locale) if policy else reply_text(locale, "unknown"), "unverified")
            if not output:
                temporary_session = policy is not None
                session_id = None if temporary_session else conversation["opencode_session_id"]
                if session_id is None or not await agent.configure_session_model(session_id):
                    session_id = await agent.create_session(conversation["title"])
                    async with db.acquire() as conn, conn.transaction():
                        await conn.execute(
                            "INSERT INTO conversation_harness_sessions (id, conversation_id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
                            session_id, conversation_id,
                        )
                        if not temporary_session:
                            await conn.execute(
                                "UPDATE conversations SET opencode_session_id = $1 WHERE id = $2", session_id, conversation_id,
                            )
                payload = {
                    "previous_turns": context, "current_message": question, "source_mode": strategy,
                    "reply_language": LANGUAGE_NAMES[locale],
                }
                if strategy == "tools":
                    payload["required_platforms"] = sorted(agent.required_platforms)
                if local_context is not None:
                    payload["knowledge_context"] = local_context
                if live_connector:
                    payload["live_connector"] = live_connector
                prompt = json.dumps(payload, ensure_ascii=False)
                try:
                    reply = await agent.answer(session_id, prompt, use_core_sources=strategy == "tools")
                    output = agent.knowledge_reply(
                        reply, previous_clarification, policy=policy, locale=locale,
                        local_sources={entry["url"] for entry in local_context} if local_context is not None else None,
                        live_connector=live_connector,
                    )
                except AgentError as exc:
                    if exc.code != "knowledge_unavailable":
                        raise
                    output = KnowledgeReply(policy.unknown(locale) if policy else reply_text(locale, "unknown"), "unverified")
            answer, model, reply_type = output.text, output.model, output.kind
            sources = list(output.sources)
            async with db.acquire() as conn, conn.transaction():
                latency = await conn.fetchval(
                    """UPDATE turns SET status = 'completed', answer = $1, sources = $2,
                       model = $3, reply_type = $4, finished_at = statement_timestamp() WHERE id = $5
                       RETURNING (EXTRACT(EPOCH FROM finished_at - created_at) * 1000)::integer""",
                    answer, sources, model, reply_type, turn_id,
                )
                if latency is not None:
                    await record_activity(
                        conn, user.role, user.user_id, "chat_completed", conversation_id=conversation_id,
                        turn_id=turn_id, model=model, latency_ms=latency,
                    )
    except (Exception, asyncio.CancelledError) as exc:
        failure_code = "agent_error"
        retry_at = None
        if isinstance(exc, AgentError):
            detail = str(exc)
            failure_code = exc.code
            if exc.retry_after_ms is not None:
                retry_at = datetime.now(UTC) + timedelta(milliseconds=exc.retry_after_ms)
        elif isinstance(exc, httpx.HTTPStatusError):
            detail = f"{agent.name} HTTP {exc.response.status_code}"
        else:
            detail = type(exc).__name__
        logger.warning("Turn %s failed (%s)", turn_id, detail)
        if session_id:
            try:
                async with asyncio.timeout(5):
                    await agent.interrupt(session_id)
            except (httpx.HTTPError, TimeoutError):
                reset_session = True
        async with db.acquire() as conn, conn.transaction():
            failed = await conn.fetchval(
                """UPDATE turns SET status = 'failed', finished_at = now(),
                   failure_code = $2, retry_at = $3
                   WHERE id = $1 AND status = 'running' RETURNING id""",
                turn_id, failure_code, retry_at,
            )
            if failed and reset_session and not temporary_session:
                await conn.execute(
                    "UPDATE conversations SET opencode_session_id = NULL WHERE id = $1",
                    conversation_id,
                )
            if failed:
                await record_activity(
                    conn, user.role, user.user_id, "chat_failed", conversation_id=conversation_id,
                    turn_id=turn_id, failure_code=failure_code,
                )
        if isinstance(exc, asyncio.CancelledError):
            raise
    finally:
        state.live.pop(turn_id, None)
        live.changed.set()
        if temporary_session and session_id:
            try:
                async with asyncio.timeout(4):
                    await agent.delete_session(session_id)
                await db.execute("DELETE FROM conversation_harness_sessions WHERE id = $1", session_id)
            except (httpx.HTTPError, asyncpg.PostgresError, TimeoutError):
                logger.warning("Could not delete temporary %s knowledge session", agent.name)
