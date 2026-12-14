import hashlib
import json
import os
import re
from datetime import datetime
from hmac import compare_digest, digest
from secrets import token_urlsafe
from typing import Annotated, Literal
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, SecretStr, StringConstraints, field_validator

from app.activity import mark_active, record_activity
from app.agent_policy import AgentPolicy
from app.branding import DEFAULT_BRAND_NAME
from app.connector_catalog import BUILTINS
from app.core_connectors import core_platform

router = APIRouter()
admin_bearer = HTTPBearer(auto_error=False, scheme_name="AdminBearer")
AdminCredential = Annotated[HTTPAuthorizationCredentials | None, Depends(admin_bearer)]
ADMIN_SESSION_PREFIX = "adm_"
UserID = Annotated[str, Path(min_length=1, max_length=128)]
ConnectorName = Annotated[str, Path(pattern=r"^[a-z][a-z0-9_-]{1,48}$")]
FieldName = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z][a-zA-Z0-9_.-]{0,63}$")]
ToolName = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_.-]{1,128}$")]


def token_digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


async def initialize_admin(app, conn):
    admin_token = os.environ.get("ADMIN_TOKEN", "")
    bridge_token = os.environ.get("KNOWLEDGE_CONFIG_TOKEN", "")
    secret_key = os.environ.get("ADMIN_SECRET_KEY", "")
    if len(admin_token) < 32 or not secret_key or len(bridge_token) < 32:
        raise ValueError("Admin requires ADMIN_TOKEN, ADMIN_SECRET_KEY, and KNOWLEDGE_CONFIG_TOKEN")
    if admin_token == bridge_token:
        raise ValueError("Admin and connector tokens must be distinct")
    app.state.admin_digest = token_digest(admin_token) if admin_token else None
    app.state.bridge_digest = token_digest(bridge_token) if bridge_token and secret_key else None
    app.state.settings_cipher = Fernet(secret_key.encode()) if secret_key else None


async def has_admin_session(state, token: str) -> bool:
    if state.admin_digest is None or not token.startswith(ADMIN_SESSION_PREFIX):
        return False
    return await state.db.fetchval(
        """SELECT EXISTS (SELECT 1 FROM admin_login_tokens
           WHERE token_hash = $1 AND expires_at > now())""",
        digest(state.admin_digest, token.encode(), "sha256"),
    )


def admin_auth_error() -> HTTPException:
    return HTTPException(401, "Admin credential required", headers={"WWW-Authenticate": "Bearer"})


async def require_admin(request: Request, credential: AdminCredential):
    state = request.app.state
    expected = state.admin_digest
    if expected is None:
        raise HTTPException(404, "Admin is disabled")
    if credential and (
        compare_digest(expected, token_digest(credential.credentials)) or await has_admin_session(state, credential.credentials)
    ):
        await mark_active(state.db, "admin", "admin")
        return
    raise admin_auth_error()


class AdminLoginInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: Annotated[SecretStr, Field(min_length=1, max_length=1024)]


class AdminLoginResult(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_at: datetime
    role: Literal["admin"] = "admin"


@router.post("/auth/admin/login", response_model=AdminLoginResult)
async def admin_login(body: AdminLoginInput, request: Request, response: Response):
    """Menukar ADMIN_TOKEN dengan sesi admin yang berlaku 24 jam."""
    state = request.app.state
    expected = state.admin_digest
    if expected is None:
        raise HTTPException(404, "Admin is disabled")
    if not compare_digest(expected, token_digest(body.token.get_secret_value())):
        await record_activity(state.db, "admin", "admin", "login_failed")
        raise admin_auth_error()
    token = ADMIN_SESSION_PREFIX + token_urlsafe(32)
    async with state.db.acquire() as conn, conn.transaction():
        await conn.execute("DELETE FROM admin_login_tokens WHERE expires_at <= now()")
        expires = await conn.fetchval(
            """INSERT INTO admin_login_tokens (token_hash, expires_at)
               VALUES ($1, now() + interval '24 hours') RETURNING expires_at""",
            digest(expected, token.encode(), "sha256"),
        )
        await record_activity(conn, "admin", "admin", "login_success")
        await mark_active(conn, "admin", "admin")
    response.headers["Cache-Control"] = "no-store"
    return AdminLoginResult(access_token=token, expires_at=expires)


@router.delete("/auth/admin/session", status_code=204, response_class=Response)
async def admin_logout(request: Request, credential: AdminCredential):
    """Mencabut sesi login admin yang dikirim sebagai Bearer."""
    state = request.app.state
    if not credential or not await has_admin_session(state, credential.credentials):
        raise admin_auth_error()
    async with state.db.acquire() as conn, conn.transaction():
        removed = await conn.fetchval(
            "DELETE FROM admin_login_tokens WHERE token_hash = $1 RETURNING true",
            digest(state.admin_digest, credential.credentials.encode(), "sha256"),
        )
        if removed:
            await record_activity(conn, "admin", "admin", "logout")


class Branding(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)] = DEFAULT_BRAND_NAME
    icon_url: HttpUrl | None = None
    browser_title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)] | None = None
    favicon_url: HttpUrl | None = None
    sidebar_title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)] | None = None
    sidebar_description: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)] | None = None

    @field_validator("icon_url", "favicon_url")
    @classmethod
    def validate_icon_url(cls, value):
        if value and (value.scheme != "https" or value.username or value.password):
            raise ValueError("Use an HTTPS icon URL without embedded credentials")
        return value


class PublicSettings(Branding):
    assistant_name: str = AgentPolicy.model_fields["display_name"].default


@router.get("/settings", response_model=PublicSettings)
async def public_settings(request: Request) -> PublicSettings:
    """Branding aplikasi dan nama agent yang ditampilkan di chat."""
    row = await request.app.state.db.fetchrow(
        """SELECT branding.name, branding.icon_url, branding.browser_title, branding.favicon_url,
                  branding.sidebar_title, branding.sidebar_description,
                  (SELECT policy->>'display_name' FROM agent_settings WHERE agent_id = 'product-knowledge') AS assistant_name
           FROM (VALUES (true)) AS settings(singleton)
           LEFT JOIN app_branding AS branding USING (singleton)""",
    )
    return PublicSettings.model_validate({key: value for key, value in row.items() if value is not None})


admin = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])


@admin.put("/branding", response_model=Branding)
async def update_branding(body: Branding, request: Request):
    """Mengubah branding aplikasi dan metadata tab browser."""
    row = await request.app.state.db.fetchrow(
        """INSERT INTO app_branding (singleton, name, icon_url, browser_title, favicon_url, sidebar_title, sidebar_description)
           VALUES (true, $1, $2, $3, $4, $5, $6)
           ON CONFLICT (singleton) DO UPDATE SET name = excluded.name, icon_url = excluded.icon_url,
             browser_title = CASE WHEN $7 THEN excluded.browser_title ELSE app_branding.browser_title END,
             favicon_url = CASE WHEN $8 THEN excluded.favicon_url ELSE app_branding.favicon_url END,
             sidebar_title = CASE WHEN $9 THEN excluded.sidebar_title ELSE app_branding.sidebar_title END,
             sidebar_description = CASE WHEN $10 THEN excluded.sidebar_description ELSE app_branding.sidebar_description END
           RETURNING name, icon_url, browser_title, favicon_url, sidebar_title, sidebar_description""",
        body.name, str(body.icon_url) if body.icon_url else None,
        body.browser_title, str(body.favicon_url) if body.favicon_url else None,
        body.sidebar_title, body.sidebar_description,
        "browser_title" in body.model_fields_set, "favicon_url" in body.model_fields_set,
        "sidebar_title" in body.model_fields_set, "sidebar_description" in body.model_fields_set,
    )
    return dict(row)


class IssuedToken(BaseModel):
    user_id: str
    token: str


async def lock_user(conn, user_id: str):
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", user_id)


async def reject_deleted_user(conn, user_id: str, status_code: int = 404):
    if await conn.fetchval("SELECT deleted_at FROM app_users WHERE user_id = $1", user_id):
        raise HTTPException(status_code, "User unavailable")


@admin.post("/users/{user_id}/token", response_model=IssuedToken)
async def issue_token(user_id: UserID, request: Request, response: Response):
    """Menerbitkan atau merotasi token untuk user ID yang sama. Token baru tampil sekali."""
    value = token_urlsafe(32)
    async with request.app.state.db.acquire() as conn, conn.transaction():
        await lock_user(conn, user_id)
        await reject_deleted_user(conn, user_id)
        await conn.execute(
            """INSERT INTO chat_access_tokens (user_id, token_hash, bearer_expires_at)
               VALUES ($1, $2, now() + interval '7 days')
               ON CONFLICT (user_id) DO UPDATE SET token_hash = excluded.token_hash,
                   bearer_expires_at = excluded.bearer_expires_at""",
            user_id, token_digest(value),
        )
        await conn.execute("DELETE FROM user_login_tokens WHERE user_id = $1 AND login_method = 'token'", user_id)
    response.headers["Cache-Control"] = "no-store"
    return IssuedToken(user_id=user_id, token=value)


@admin.delete("/users/{user_id}/token", status_code=204, response_class=Response)
async def revoke_token(user_id: UserID, request: Request):
    async with request.app.state.db.acquire() as conn, conn.transaction():
        await lock_user(conn, user_id)
        result = await conn.execute("UPDATE chat_access_tokens SET token_hash = NULL WHERE user_id = $1", user_id)
        if result == "UPDATE 0":
            raise HTTPException(404, "User not found")
        await conn.execute("DELETE FROM user_login_tokens WHERE user_id = $1 AND login_method = 'token'", user_id)


class BuiltinConnector(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["builtin"]
    provider: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{1,48}$")]
    settings: dict[str, SecretStr] = Field(max_length=8)
    enabled: bool = True

    @field_validator("provider")
    @classmethod
    def supported_provider(cls, value):
        if value not in BUILTINS:
            raise ValueError("Unsupported connector platform")
        return value


class RemoteConnector(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["mcp"]
    url: HttpUrl
    tool: ToolName
    query_argument: FieldName = "query"
    bearer_token: SecretStr | None = None
    enabled: bool = True

    @field_validator("url")
    @classmethod
    def validate_url(cls, value):
        if value.scheme != "https" or any((value.username, value.password, value.query, value.fragment)):
            raise ValueError("Use an HTTPS MCP endpoint without credentials, query, or fragment")
        return value


class ConnectorSummary(BaseModel):
    name: str
    kind: Literal["builtin", "mcp"]
    enabled: bool


async def lock_connector(conn, name: str):
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext('connector:' || $1)::bigint)", name)


async def clear_connector_check(conn, name: str):
    await conn.execute("DELETE FROM connector_checks WHERE name = $1", name)


def save_builtin_settings(body: BuiltinConnector, previous: dict) -> dict:
    platform = BUILTINS[body.provider]
    required = {field.key for field in platform.fields if not field.optional}
    allowed = {field.key for field in platform.fields}
    supplied = {key: value.get_secret_value() for key, value in body.settings.items()}
    stored = previous.get("settings", {})
    settings = {key: stored[key] for key in required if key in stored}
    settings.update(supplied)
    if not required <= settings.keys() <= allowed or any(
        not settings[key].strip() for key in required
    ):
        raise HTTPException(422, "Supply the documented provider settings")
    for field in platform.fields:
        if field.type == "url" and settings.get(field.key):
            try:
                url = HttpUrl(settings[field.key])
                if url.scheme != "https" or any((url.username, url.password, url.query, url.fragment)):
                    raise ValueError
            except ValueError as exc:
                raise HTTPException(422, "Use HTTPS connector URLs without credentials, query, or fragment") from exc
    if body.provider == "affine":
        endpoint = HttpUrl(settings["AFFINE_MCP_URL"])
        if not re.fullmatch(r"/api/workspaces/[A-Za-z0-9_-]{1,128}/mcp/?", endpoint.path or ""):
            raise HTTPException(422, "Use the AFFiNE workspace MCP endpoint")
        if not re.fullmatch(r"aff_mcp_v1\.[A-Za-z0-9_.-]+", settings["AFFINE_MCP_TOKEN"]):
            raise HTTPException(422, "Use an AFFiNE workspace MCP credential")
    if platform.api_host_field and stored:
        previous_host = urlsplit(stored[platform.api_host_field]).netloc.lower()
        next_host = urlsplit(settings[platform.api_host_field]).netloc.lower()
        if next_host != previous_host and any(field.type == "password" and field.key in required and field.key not in supplied
                                              for field in platform.fields):
            raise HTTPException(422, "Supply a token when changing the API host")
    if scope := platform.numeric_scope:
        ids = [item.strip() for item in settings[scope].split(",") if item.strip()]
        if not 1 <= len(ids) <= 8 or any(not item.isascii() or not item.isdigit() or len(item) > 32 for item in ids):
            raise HTTPException(422, "Provide one to eight numeric IDs separated by commas")
        settings[scope] = ",".join(dict.fromkeys(ids))
    host_setting, key_setting = {
        "jira": ("ATLASSIAN_SITE_URL", "ATLASSIAN_API_TOKEN"),
        "confluence": ("ATLASSIAN_SITE_URL", "ATLASSIAN_API_TOKEN"),
        "plane": ("PLANE_API_URL", "PLANE_API_KEY"),
    }.get(body.provider, (None, None))
    if host_setting and stored and key_setting not in supplied:
        old = urlsplit(stored.get(host_setting, "https://api.plane.so"))
        new = urlsplit(settings.get(host_setting, "https://api.plane.so"))
        if (old.scheme, old.netloc) != (new.scheme, new.netloc):
            raise HTTPException(422, "Supply a token when changing the API host")
    return {"provider": body.provider, "settings": settings}


@admin.put("/connectors/{name}", response_model=ConnectorSummary)
async def save_connector(
    name: ConnectorName,
    body: Annotated[BuiltinConnector | RemoteConnector, Field(discriminator="kind")],
    request: Request,
):
    """Menyimpan konfigurasi lengkap sumber tambahan tanpa menampilkan kredensial."""
    if core_platform(name) or name == "supplemental":
        raise HTTPException(422, "Connector name is reserved")
    if body.kind == "mcp":
        bearer_token = body.bearer_token.get_secret_value() if body.bearer_token else None
        private = {
            "url": str(body.url), "tool": body.tool, "query_argument": body.query_argument,
            "bearer_token": bearer_token,
        }
    cipher = request.app.state.settings_cipher
    async with request.app.state.db.acquire() as conn, conn.transaction():
        await lock_connector(conn, name)
        prior = await conn.fetchrow(
            "SELECT encrypted_config, kind FROM knowledge_connectors WHERE name = $1", name,
        )
        if not prior and name in BUILTINS and name != getattr(body, "provider", None):
            raise HTTPException(422, "Connector name is reserved")
        try:
            saved = json.loads(cipher.decrypt(prior["encrypted_config"])) if prior else {}
        except InvalidToken as exc:
            raise HTTPException(503, "Connector configuration cannot be decrypted") from exc
        if prior and (prior["kind"] != body.kind or saved.get("provider") != getattr(body, "provider", None)):
            raise HTTPException(409, "This connection name belongs to another platform")
        if body.kind == "builtin":
            private = save_builtin_settings(body, saved)
        elif saved and "bearer_token" not in body.model_fields_set:
            token = saved.get("bearer_token")
            if token and urlsplit(saved["url"]).netloc != urlsplit(private["url"]).netloc:
                raise HTTPException(422, "Supply a bearer token or null when changing the MCP host")
            private["bearer_token"] = token
        await conn.execute(
            """INSERT INTO knowledge_connectors (name, kind, enabled, encrypted_config) VALUES ($1, $2, $3, $4)
               ON CONFLICT (name) DO UPDATE SET kind = excluded.kind, enabled = excluded.enabled,
                   encrypted_config = excluded.encrypted_config""",
            name, body.kind, body.enabled, cipher.encrypt(json.dumps(private).encode()),
        )
        await clear_connector_check(conn, name)
    return ConnectorSummary(name=name, kind=body.kind, enabled=body.enabled)


@admin.delete("/connectors/{name}", status_code=204, response_class=Response)
async def remove_connector(name: ConnectorName, request: Request):
    async with request.app.state.db.acquire() as conn, conn.transaction():
        await lock_connector(conn, name)
        result = await conn.execute("DELETE FROM knowledge_connectors WHERE name = $1", name)
        if result == "DELETE 0":
            raise HTTPException(404, "Connector not found")
        await clear_connector_check(conn, name)


def require_bridge(request: Request):
    expected = request.app.state.bridge_digest
    token = request.headers.get("authorization", "").removeprefix("Bearer ")
    if expected is None or not compare_digest(expected, token_digest(token)):
        raise HTTPException(404, "Not found")


@router.get("/internal/connectors", include_in_schema=False, dependencies=[Depends(require_bridge)])
async def bridge_list(request: Request):
    rows = await request.app.state.db.fetch("SELECT name, enabled FROM knowledge_connectors ORDER BY name")
    return [dict(row) for row in rows]


@router.get("/internal/connectors/{name}", include_in_schema=False, dependencies=[Depends(require_bridge)])
async def bridge_connector(name: ConnectorName, request: Request, response: Response):
    row = await request.app.state.db.fetchrow(
        "SELECT kind, enabled, encrypted_config FROM knowledge_connectors WHERE name = $1", name,
    )
    if row is None:
        raise HTTPException(404, "Connector not found")
    response.headers["Cache-Control"] = "no-store"
    if not row["enabled"]:
        return {"enabled": False}
    try:
        private = json.loads(request.app.state.settings_cipher.decrypt(row["encrypted_config"]))
    except InvalidToken as exc:
        raise HTTPException(503, "Connector configuration cannot be decrypted") from exc
    return {"kind": row["kind"], "enabled": True, **private}


router.include_router(admin)
