from dataclasses import dataclass
from datetime import datetime
from secrets import token_bytes, token_urlsafe
from typing import Annotated, Literal
from uuid import uuid4

import asyncpg
from anyio import CapacityLimiter, to_thread
from cryptography.exceptions import InvalidKey
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, EmailStr, Field, SecretStr, StringConstraints

from app.activity import mark_active, record_activity
from app.admin import UserID, has_admin_session, lock_user, reject_deleted_user, require_admin, token_digest

router = APIRouter()
admin = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])
bearer = HTTPBearer(auto_error=False, scheme_name="ChatBearer")
Credential = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Password = Annotated[SecretStr, Field(min_length=8, max_length=256)]


def hash_password(password: str) -> str:
    return Argon2id(
        salt=token_bytes(16), length=32, iterations=3, lanes=1, memory_cost=65536,
    ).derive_phc_encoded(password.encode())


DUMMY_HASH = hash_password(token_urlsafe(32))
PASSWORD_WORKERS = CapacityLimiter(4)


def password_matches(password: str, encoded: str) -> bool:
    try:
        Argon2id.verify_phc_encoded(password.encode(), encoded)
    except InvalidKey:
        return False
    return True


async def chat_user_id(state, token: str) -> str | None:
    return await state.db.fetchval(
        """SELECT credentials.user_id
           FROM (
               SELECT user_id FROM user_login_tokens WHERE token_hash = $1 AND expires_at > now()
               UNION ALL
               SELECT user_id FROM chat_access_tokens WHERE token_hash = $1 AND bearer_expires_at > now()
           ) credentials
           LEFT JOIN app_users u USING (user_id)
           WHERE u.deleted_at IS NULL
           LIMIT 1""",
        token_digest(token),
    )


def chat_auth_error() -> HTTPException:
    return HTTPException(401, "Bearer token required", headers={"WWW-Authenticate": "Bearer"})


@dataclass(frozen=True)
class ChatIdentity:
    role: Literal["user", "admin"]
    user_id: str


async def authenticate_chat(request: Request, credential: Credential) -> ChatIdentity:
    if credential:
        state = request.app.state
        token = credential.credentials
        if await has_admin_session(state, token):
            await mark_active(state.db, "admin", "admin")
            return ChatIdentity(role="admin", user_id="admin")
        user_id = await chat_user_id(state, token)
        if user_id is not None:
            await mark_active(state.db, "user", user_id)
            return ChatIdentity(role="user", user_id=user_id)
    raise chat_auth_error()


ChatActor = Annotated[ChatIdentity, Depends(authenticate_chat)]


class UserProfile(BaseModel):
    user_id: str
    name: str
    email: str


class AccessUser(BaseModel):
    user_id: str
    name: str | None
    email: str | None
    enabled: bool
    deleted_at: datetime | None
    last_login_at: datetime | None
    last_chat_at: datetime | None
    last_active_at: datetime | None


class NewUser(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Name
    email: EmailStr
    password: Password


class AdminEditUser(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Name | None = None
    email: EmailStr | None = None
    password: Password | None = None


class LoginInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: EmailStr
    password: Annotated[SecretStr, Field(min_length=1, max_length=256)]


class UserSession(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_at: datetime
    role: Literal["user"] = "user"


class LoginResult(UserSession):
    user: UserProfile


@admin.get("/users", response_model=list[AccessUser])
async def list_users(request: Request, include_deleted: bool = False):
    rows = await request.app.state.db.fetch("""
        WITH users AS (
            SELECT COALESCE(u.user_id, t.user_id) AS user_id, u.name, u.email, u.deleted_at,
                   (u.deleted_at IS NULL AND (u.password_hash IS NOT NULL OR t.token_hash IS NOT NULL)) AS enabled
            FROM app_users u FULL JOIN chat_access_tokens t ON t.user_id = u.user_id
            WHERE $1 OR u.deleted_at IS NULL
        )
        SELECT u.*, login.occurred_at AS last_login_at,
               COALESCE(chat.occurred_at, prior_chat.created_at) AS last_chat_at,
               GREATEST(p.last_active_at, login.occurred_at, chat.occurred_at, prior_chat.created_at) AS last_active_at
        FROM users u
        LEFT JOIN activity_presence p ON p.user_id = u.user_id AND p.actor_role = 'user'
        LEFT JOIN LATERAL (
            SELECT occurred_at FROM activity_events
            WHERE user_id = u.user_id AND actor_role = 'user' AND action = 'login_success'
            ORDER BY occurred_at DESC LIMIT 1
        ) login ON true
        LEFT JOIN LATERAL (
            SELECT occurred_at FROM activity_events
            WHERE user_id = u.user_id AND actor_role = 'user' AND action = 'chat_sent'
            ORDER BY occurred_at DESC LIMIT 1
        ) chat ON true
        LEFT JOIN LATERAL (
            SELECT max(latest.created_at) AS created_at
            FROM conversations c
            CROSS JOIN LATERAL (
                SELECT created_at FROM turns WHERE conversation_id = c.id ORDER BY created_at DESC LIMIT 1
            ) latest
            WHERE chat.occurred_at IS NULL AND c.owner_id = u.user_id AND c.owner_role = 'user'
        ) prior_chat ON true
        ORDER BY u.deleted_at IS NOT NULL, u.user_id
    """, include_deleted)
    return [dict(row) for row in rows]


@admin.post("/users", status_code=201, response_model=UserProfile)
async def create_user(body: NewUser, request: Request):
    """Membuat akun dengan nama, email, dan password."""
    encoded = await run_password_hash(body.password)
    try:
        row = await request.app.state.db.fetchrow(
            """INSERT INTO app_users (user_id, name, email, password_hash) VALUES ($1, $2, $3, $4)
               RETURNING user_id, name, email""",
            str(uuid4()), body.name, body.email.casefold(), encoded,
        )
    except asyncpg.UniqueViolationError as exc:
        raise HTTPException(409, "Email is already registered") from exc
    return dict(row)


@admin.patch("/users/{user_id}", response_model=UserProfile)
async def admin_edit_user(user_id: UserID, body: AdminEditUser, request: Request):
    """Mengubah nama, email, atau password akun yang dipilih."""
    encoded = await run_password_hash(body.password) if body.password else None
    email = body.email.casefold() if body.email else None
    try:
        async with request.app.state.db.acquire() as conn, conn.transaction():
            await lock_user(conn, user_id)
            await reject_deleted_user(conn, user_id)
            old = await conn.fetchrow("SELECT email FROM app_users WHERE user_id = $1 FOR UPDATE", user_id)
            if old is None or old["email"] is None:
                if old is None and not await conn.fetchval("SELECT user_id FROM chat_access_tokens WHERE user_id = $1", user_id):
                    raise HTTPException(404, "User not found")
                if not (body.name and email and encoded):
                    raise HTTPException(422, "Name, email, and password are required to activate this token-only account")
                row = await conn.fetchrow(
                    """INSERT INTO app_users (user_id, name, email, password_hash) VALUES ($1, $2, $3, $4)
                       ON CONFLICT (user_id) DO UPDATE SET name = excluded.name, email = excluded.email,
                           password_hash = excluded.password_hash
                       RETURNING user_id, name, email""",
                    user_id, body.name, email, encoded,
                )
            else:
                row = await conn.fetchrow(
                    """UPDATE app_users SET name = COALESCE($2, name), email = COALESCE($3, email),
                       password_hash = COALESCE($4, password_hash)
                       WHERE user_id = $1 RETURNING user_id, name, email""",
                    user_id, body.name, email, encoded,
                )
                if encoded or (email and email != old["email"]):
                    await conn.execute("DELETE FROM user_login_tokens WHERE user_id = $1", user_id)
    except asyncpg.UniqueViolationError as exc:
        raise HTTPException(409, "Email is already registered") from exc
    return dict(row)


@admin.delete("/users/{user_id}", status_code=204, response_class=Response)
async def delete_user(user_id: UserID, request: Request):
    """Mencabut seluruh akses akun dan tetap menyediakan riwayatnya untuk admin."""
    async with request.app.state.db.acquire() as conn, conn.transaction():
        await lock_user(conn, user_id)
        existing = await conn.fetchrow("SELECT deleted_at FROM app_users WHERE user_id = $1 FOR UPDATE", user_id)
        if existing is None and not await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM chat_access_tokens WHERE user_id = $1)", user_id,
        ):
            raise HTTPException(404, "User not found")
        if existing is not None and existing["deleted_at"]:
            return
        await conn.execute(
            """INSERT INTO app_users (user_id, deleted_at) VALUES ($1, statement_timestamp())
               ON CONFLICT (user_id) DO UPDATE SET deleted_at = excluded.deleted_at, password_hash = NULL""",
            user_id,
        )
        await conn.execute("DELETE FROM user_login_tokens WHERE user_id = $1", user_id)
        await conn.execute("UPDATE chat_access_tokens SET token_hash = NULL WHERE user_id = $1", user_id)
        await record_activity(conn, "admin", "admin", "user_deleted", target_user_id=user_id)


async def issue_user_session(conn, user_id: str, response: Response, method: str) -> UserSession:
    token = token_urlsafe(32)
    await conn.execute("DELETE FROM user_login_tokens WHERE user_id = $1 AND expires_at <= now()", user_id)
    expires = await conn.fetchval(
        """INSERT INTO user_login_tokens (token_hash, user_id, expires_at, login_method)
           VALUES ($1, $2, now() + interval '7 days', $3) RETURNING expires_at""",
        token_digest(token), user_id, method,
    )
    await record_activity(conn, "user", user_id, "login_success")
    await mark_active(conn, "user", user_id)
    response.headers["Cache-Control"] = "no-store"
    return UserSession(access_token=token, expires_at=expires)


@router.post("/auth/login", response_model=LoginResult)
async def login(body: LoginInput, request: Request, response: Response):
    """Masuk menggunakan email dan password. Sesi berlaku tujuh hari."""
    db = request.app.state.db
    email = body.email.casefold()
    user = await db.fetchrow(
        "SELECT user_id, name, email, password_hash FROM app_users WHERE email = $1 AND deleted_at IS NULL", email,
    )
    valid = await run_password_check(body.password, user["password_hash"] if user else DUMMY_HASH)
    if not user or not valid:
        await record_activity(db, "user", user["user_id"] if user else None, "login_failed")
        raise HTTPException(401, "Invalid email or password")
    async with db.acquire() as conn, conn.transaction():
        await lock_user(conn, user["user_id"])
        current = await conn.fetchrow(
            """SELECT user_id, name, email, password_hash FROM app_users
               WHERE user_id = $1 AND deleted_at IS NULL FOR UPDATE""",
            user["user_id"],
        )
        if not current or current["password_hash"] != user["password_hash"] or current["email"] != email:
            raise HTTPException(401, "Invalid email or password")
        session = await issue_user_session(conn, user["user_id"], response, "password")
    return LoginResult(**session.model_dump(), user=UserProfile.model_validate(dict(current)))


@router.post("/auth/token/login", response_model=UserSession)
async def login_with_chat_token(request: Request, response: Response, credential: Credential):
    """Menukar token chat dengan sesi pengguna berumur tujuh hari."""
    if not credential:
        raise chat_auth_error()
    db = request.app.state.db
    user_id = await db.fetchval(
        """SELECT t.user_id FROM chat_access_tokens t LEFT JOIN app_users u USING (user_id)
           WHERE t.token_hash = $1 AND u.deleted_at IS NULL""",
        token_digest(credential.credentials),
    )
    if user_id is None:
        await record_activity(db, "user", None, "login_failed")
        raise chat_auth_error()
    async with db.acquire() as conn, conn.transaction():
        await lock_user(conn, user_id)
        if not await conn.fetchval(
            "SELECT true FROM chat_access_tokens WHERE user_id = $1 AND token_hash = $2",
            user_id, token_digest(credential.credentials),
        ):
            raise chat_auth_error()
        await conn.execute("INSERT INTO app_users (user_id) VALUES ($1) ON CONFLICT DO NOTHING", user_id)
        return await issue_user_session(conn, user_id, response, "token")


@router.delete("/auth/session", status_code=204, response_class=Response)
async def logout_user(request: Request, credential: Credential):
    """Mencabut sesi pengguna yang dipakai untuk permintaan ini."""
    if not credential:
        raise chat_auth_error()
    async with request.app.state.db.acquire() as conn, conn.transaction():
        user_id = await conn.fetchval(
            "DELETE FROM user_login_tokens WHERE token_hash = $1 RETURNING user_id",
            token_digest(credential.credentials),
        )
        if user_id:
            await record_activity(conn, "user", user_id, "logout")


@router.get("/me", response_model=UserProfile)
async def get_profile(request: Request, credential: Credential):
    """Membaca identitas akun chat untuk ditampilkan di antarmuka."""
    if not credential:
        raise chat_auth_error()
    user = await chat_user_id(request.app.state, credential.credentials)
    if user is None:
        raise chat_auth_error()
    row = await request.app.state.db.fetchrow(
        """SELECT user_id, name, email FROM app_users WHERE user_id = $1 AND deleted_at IS NULL
           AND name IS NOT NULL AND email IS NOT NULL""", user,
    )
    if row is None:
        raise HTTPException(404, "User profile not found")
    return dict(row)


async def run_password_hash(password: SecretStr) -> str:
    return await to_thread.run_sync(hash_password, password.get_secret_value(), limiter=PASSWORD_WORKERS)


async def run_password_check(password: SecretStr, encoded: str) -> bool:
    return await to_thread.run_sync(password_matches, password.get_secret_value(), encoded, limiter=PASSWORD_WORKERS)


router.include_router(admin)
