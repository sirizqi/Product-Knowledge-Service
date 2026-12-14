import asyncio
import base64
import json
import logging
import os
import re
from collections import defaultdict
from datetime import datetime
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, SecretStr, StringConstraints, field_validator

from app.admin import (
    ConnectorName, ConnectorSummary, clear_connector_check, lock_connector, require_admin, require_bridge,
)
from app.ai_routers import sync_router_config
from app.ai_settings import lock_ai_settings
from app.connector_catalog import BUILTINS, ConnectorPlatform
from app.core_connectors import clear_unused_credentials, core_platform, decrypt_config, store_credential
from app.harness import AIHarness
from app.harnesses import read_mcp_status

router = APIRouter()
admin = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])
logger = logging.getLogger(__name__)


class ConnectorCheck(BaseModel):
    status: Literal["verified", "failed"]
    checked_at: datetime
    detail: str | None


class ConnectorInfo(ConnectorSummary):
    platform: str
    label: str | None = None
    origin: str
    status: str
    editable: bool = True
    configuration: dict[str, str] = Field(default_factory=dict)
    credential_override: bool = False
    credential_group: str | None = None
    check: ConnectorCheck | None = None


class ConnectorPlatformInfo(ConnectorPlatform):
    connections: list[ConnectorInfo]


def core_connector_info(name: str, config: dict, credential_id, status: str = "configured") -> ConnectorInfo:
    platform = core_platform(name)
    settings = {key: config[key] for key in ("url", "organization") if config.get(key)}
    if config.get("projects"):
        settings["projects"] = ", ".join(config["projects"])
    enabled = bool(credential_id and (config.get("url") if platform == "outline" else config.get("organization")))
    return ConnectorInfo(
        name=name, platform=platform, label=config.get("label"), kind="mcp", enabled=enabled, origin="admin",
        status=status if enabled else "unconfigured", configuration=settings, credential_override=bool(credential_id),
        credential_group=str(credential_id) if credential_id else None,
    )


async def reconnect_core(harness: AIHarness, name: str):
    try:
        await harness.refresh_mcp(name)
    except httpx.HTTPError:
        logger.info("Could not refresh the %s tool catalog for %s", harness.name, name)


async def read_connections(state) -> list[ConnectorInfo]:
    core_rows, rows, checks = await asyncio.gather(
        state.db.fetch("SELECT name, encrypted_config, credential_id FROM core_mcp_overrides"),
        state.db.fetch("SELECT name, kind, enabled, encrypted_config FROM knowledge_connectors"),
        state.db.fetch("SELECT name, status, checked_at, detail FROM connector_checks"),
    )
    statuses = (await read_mcp_status(state.harness) or {}) if core_rows else {}
    connectors = {}
    for row in core_rows:
        name = row["name"]
        connectors[name] = core_connector_info(
            name, decrypt_config(state, row["encrypted_config"]), row["credential_id"], statuses.get(name, "configured"),
        )
    for row in rows:
        private = decrypt_config(state, row["encrypted_config"])
        platform = private.get("provider", "mcp")
        if row["kind"] == "mcp":
            public = {key: private[key] for key in ("url", "tool", "query_argument") if key in private}
        else:
            definition = BUILTINS.get(platform)
            settings = private.get("settings", {})
            public = {field.key: settings[field.key] for field in definition.fields
                      if field.type not in {"password", "email"} and field.key in settings} if definition else {}
        connectors[row["name"]] = ConnectorInfo(
            name=row["name"], platform=platform, kind=row["kind"], enabled=row["enabled"], origin="admin",
            status="configured" if row["enabled"] else "disabled", configuration=public,
            credential_override=bool(private.get("bearer_token")) if row["kind"] == "mcp" else True,
        )
    for row in checks:
        if row["name"] in connectors:
            connectors[row["name"]].check = ConnectorCheck.model_validate(dict(row))
    return list(sorted(connectors.values(), key=lambda item: item.name))


@admin.get("/connectors", response_model=list[ConnectorInfo])
async def list_connectors(request: Request):
    """Daftar koneksi pengetahuan yang tersimpan."""
    return await read_connections(request.app.state)


@admin.get("/connector-platforms", response_model=list[ConnectorPlatformInfo])
async def list_connector_platforms(request: Request):
    """Katalog platform, kebutuhan konfigurasi, dan koneksi yang telah ditambahkan."""
    state = request.app.state
    rows, connections = await asyncio.gather(
        state.db.fetch("SELECT definition FROM connector_platforms ORDER BY position, id"),
        read_connections(state),
    )
    by_platform = defaultdict(list)
    for connection in connections:
        by_platform[connection.platform].append(connection)
    platforms = [ConnectorPlatform.model_validate_json(row["definition"]) for row in rows]
    return [
        ConnectorPlatformInfo(**platform.model_dump(), connections=by_platform[platform.id])
        for platform in platforms
    ]


@admin.post("/connectors/{name}/test", response_model=ConnectorCheck)
async def test_connector(name: ConnectorName, request: Request):
    """Menguji akses baca dari MCP ke platform dan mencatat hasilnya."""
    base_url = os.environ.get("KNOWLEDGE_VERIFY_URL")
    token = os.environ.get("KNOWLEDGE_CONFIG_TOKEN")
    if not base_url or not token:
        raise HTTPException(503, "Connector verification is unavailable")
    async with request.app.state.db.acquire() as conn, conn.transaction():
        await lock_connector(conn, name)
        enabled = await conn.fetchval("SELECT enabled FROM knowledge_connectors WHERE name = $1", name)
        if enabled is False:
            raise HTTPException(409, "Enable the connector before testing")
        if enabled is None:
            core = await conn.fetchrow("SELECT encrypted_config, credential_id FROM core_mcp_overrides WHERE name = $1", name)
            if core is None:
                raise HTTPException(404, "Connector not found")
            if not core["credential_id"]:
                raise HTTPException(409, "Configure the connector before testing")
        try:
            async with httpx.AsyncClient(timeout=25) as client:
                response = await client.post(f"{base_url.rstrip('/')}/verify/{name}", headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError as exc:
            raise HTTPException(503, "Connector verification is unavailable") from exc
        if response.status_code == 204:
            status, detail = "verified", None
        elif response.status_code == 422:
            status = "failed"
            reason = response.json().get("detail", "")
            detail = reason if re.fullmatch(r"Platform HTTP [1-5]\d\d", reason) else "Platform or MCP verification failed"
        else:
            raise HTTPException(503, "Connector verification is unavailable")
        row = await conn.fetchrow(
            """INSERT INTO connector_checks (name, status, detail) VALUES ($1, $2, $3)
               ON CONFLICT (name) DO UPDATE SET status = excluded.status, detail = excluded.detail,
                   checked_at = excluded.checked_at
               RETURNING status, checked_at, detail""",
            name, status, detail,
        )
    return dict(row)


class CoreMcpUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: HttpUrl | None = None
    organization: Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9-]{0,63}$")] | None = None
    label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)] | None = None
    projects: Annotated[list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]],
                        Field(max_length=20)] | None = None
    token: SecretStr | None = None
    credential_from: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{1,48}$")] | None = None

    @field_validator("url")
    @classmethod
    def check_url(cls, value):
        if value and (value.scheme != "https" or any((value.username, value.password, value.query, value.fragment))):
            raise ValueError("Use an HTTPS URL without credentials, query, or fragment")
        return value


@admin.patch("/connectors/{name}", response_model=ConnectorInfo)
async def edit_core_connector(name: ConnectorName, body: CoreMcpUpdate, request: Request):
    """Menambah atau mengubah koneksi Outline atau Azure DevOps."""
    platform = core_platform(name)
    if not platform:
        raise HTTPException(404, "Use an Outline or Azure DevOps connection ID")
    outline = platform == "outline"
    if (outline and (body.organization or body.projects is not None)) or (not outline and body.url):
        raise HTTPException(422, "Outline uses url and Azure DevOps uses organization")
    if body.token and body.credential_from:
        raise HTTPException(422, "Choose an existing credential or enter a new token")
    changes = body.model_dump(include={"organization", "label", "projects"}, exclude_none=True)
    if body.url:
        changes["url"] = str(body.url)
    token = None
    if body.token:
        token = body.token.get_secret_value().strip()
        if not token or any(char.isspace() for char in token):
            raise HTTPException(422, "Invalid token")
        if not outline:
            padded = token + "=" * (-len(token) % 4)
            try:
                username, pat = base64.b64decode(padded, validate=True).split(b":", 1)
                if not username or not pat:
                    raise ValueError()
                token = padded
            except ValueError:
                if not re.fullmatch(r"[A-Za-z0-9_-]{20,200}", token):
                    raise HTTPException(422, "Enter a PAT or base64(username:PAT)")
                token = base64.b64encode(f"ado:{token}".encode()).decode()
    if not (changes or token or body.credential_from):
        raise HTTPException(422, "Supply at least one connection setting")
    state = request.app.state
    async with state.db.acquire() as conn, conn.transaction():
        await lock_ai_settings(conn)
        await lock_connector(conn, name)
        prior = await conn.fetchrow("SELECT encrypted_config, credential_id FROM core_mcp_overrides WHERE name = $1", name)
        config = decrypt_config(state, prior["encrypted_config"]) if prior else {}
        prior_credential = prior["credential_id"] if prior else None
        credential_id = prior_credential
        previous_url = config.get("url", "")
        config.update(changes)
        if body.credential_from:
            source = await conn.fetchrow(
                "SELECT encrypted_config, credential_id FROM core_mcp_overrides WHERE name = $1", body.credential_from,
            )
            if not source or not source["credential_id"] or core_platform(body.credential_from) != platform:
                raise HTTPException(422, "Choose a saved credential for the same platform")
            if outline:
                source_config = decrypt_config(state, source["encrypted_config"])
                if urlsplit(config.get("url", "")).netloc != urlsplit(source_config.get("url", "")).netloc:
                    raise HTTPException(422, "An Outline credential can only be reused for the same host")
            credential_id = source["credential_id"]
        elif token:
            credential_id = await store_credential(state, conn, platform, token)
        elif outline and credential_id and urlsplit(config.get("url", "")).netloc != urlsplit(previous_url).netloc:
            raise HTTPException(422, "Supply a token when changing the Outline host")
        saved = core_connector_info(name, config, credential_id)
        await conn.execute(
            """INSERT INTO core_mcp_overrides (name, encrypted_config, credential_id) VALUES ($1, $2, $3)
               ON CONFLICT (name) DO UPDATE SET encrypted_config = excluded.encrypted_config,
                  credential_id = excluded.credential_id""",
            name, state.settings_cipher.encrypt(json.dumps(config).encode()), credential_id,
        )
        await clear_connector_check(conn, name)
        await clear_unused_credentials(conn)
        if bool(prior_credential) != bool(credential_id):
            await sync_router_config(state, conn)
    if saved.enabled:
        await reconnect_core(state.harness, name)
    return saved


@admin.delete("/connectors/{name}/override", status_code=204, response_class=Response)
async def reset_core_connector(name: ConnectorName, request: Request):
    """Menghapus satu koneksi dari platform."""
    state = request.app.state
    async with state.db.acquire() as conn, conn.transaction():
        await lock_ai_settings(conn)
        await lock_connector(conn, name)
        removed = await conn.fetchval("DELETE FROM core_mcp_overrides WHERE name = $1 RETURNING true", name)
        if not removed:
            raise HTTPException(404, "Connection not found")
        await clear_connector_check(conn, name)
        await clear_unused_credentials(conn)
        await sync_router_config(state, conn)


@router.get("/internal/core-mcp/{name}", include_in_schema=False, dependencies=[Depends(require_bridge)])
async def read_core_override(name: ConnectorName, request: Request, response: Response):
    if not core_platform(name):
        raise HTTPException(404, "Connection not found")
    state = request.app.state
    prior = await state.db.fetchrow(
        """SELECT r.encrypted_config, c.encrypted_token FROM core_mcp_overrides r
           JOIN core_mcp_credentials c ON r.credential_id = c.id WHERE r.name = $1""", name,
    )
    response.headers["Cache-Control"] = "no-store"
    if not prior:
        return {}
    return {
        **decrypt_config(state, prior["encrypted_config"]),
        "token": state.settings_cipher.decrypt(prior["encrypted_token"]).decode(),
    }


router.include_router(admin)
