import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
from anyio import to_thread
from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Path as ApiPath, Request, Response
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, SecretStr, StringConstraints, field_validator

from app.admin import require_admin
from app.agent_defaults import managed_agent_systems
from app.ai_settings import LOCATION, ModelID, lock_ai_settings
from app.core_connectors import core_runtime_servers
from app.harnesses import require_opencode
from app.opencode import OpenCode

router = APIRouter(prefix="/admin/ai/routers", dependencies=[Depends(require_admin)])
ROUTER_PREFIX = "router-"
RouterSlug = Annotated[str, ApiPath(pattern=r"^[a-z0-9][a-z0-9-]{0,47}$")]
Protocol = Literal["openai-compatible", "anthropic-compatible"]
ENDPOINT_PATH = {"openai-compatible": "/chat/completions", "anthropic-compatible": "/messages"}


def reject_substitutions(value):
    if "{env:" in value or "{file:" in value:
        raise ValueError("Use a literal router setting")
    return value


class RouterInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    protocol: Protocol
    base_url: HttpUrl
    model_ids: list[ModelID] = Field(min_length=1, max_length=100)
    api_key: Annotated[SecretStr, Field(min_length=1, max_length=4096)] | None = None

    @field_validator("name")
    @classmethod
    def check_name(cls, value: str):
        return reject_substitutions(value)

    @field_validator("base_url")
    @classmethod
    def check_base_url(cls, value: HttpUrl):
        if value.username is not None or value.password is not None or value.query is not None or value.fragment is not None:
            raise ValueError("Use an HTTP or HTTPS endpoint without credentials, query, or fragment")
        return value

    @field_validator("model_ids")
    @classmethod
    def check_models(cls, values: list[str]):
        return list(dict.fromkeys(map(reject_substitutions, values)))

    @field_validator("api_key")
    @classmethod
    def check_key(cls, value: SecretStr | None):
        if value is None:
            return None
        key = reject_substitutions(value.get_secret_value().strip())
        if not key or not key.isprintable() or any(char.isspace() for char in key):
            raise ValueError("Enter a valid API key without whitespace")
        return SecretStr(key)

    def canonical_url(self) -> str:
        return str(self.base_url).rstrip("/").removesuffix(ENDPOINT_PATH[self.protocol]).rstrip("/")


class RouterProfile(BaseModel):
    slug: str
    provider_id: str
    name: str
    protocol: Protocol
    base_url: str
    model_ids: list[str]
    has_api_key: bool


def public_profile(provider_id: str, config: dict) -> RouterProfile:
    return RouterProfile(
        slug=provider_id.removeprefix(ROUTER_PREFIX), provider_id=provider_id,
        name=config["name"], protocol=config["protocol"], base_url=config["base_url"],
        model_ids=config["model_ids"], has_api_key=bool(config["api_key"]),
    )


def decode_profile(state, encrypted: bytes) -> dict:
    if state.settings_cipher is None:
        raise HTTPException(503, "The router encryption key is unavailable")
    try:
        return json.loads(state.settings_cipher.decrypt(encrypted))
    except InvalidToken as exc:
        raise HTTPException(503, "Router settings cannot be decrypted") from exc


def render_config(profiles: dict[str, dict]) -> dict:
    return {
        "providers": {
            provider_id: {
                "name": config["name"],
                "package": f"@opencode/ai/providers/{config['protocol']}",
                "settings": {"baseURL": config["base_url"], "apiKey": config["api_key"]},
                "models": {
                    model_id: {
                        "type": "chat",
                        "capabilities": {"tools": True, "input": ["text"], "output": ["text"]},
                        "limit": {"context": 32768, "output": 4096},
                    }
                    for model_id in config["model_ids"]
                },
            }
            for provider_id, config in profiles.items()
        },
    }


def write_config(destination: Path, payload: dict):
    temp = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=destination.parent, delete=False) as file:
            temp = Path(file.name)
            json.dump(payload, file, ensure_ascii=False)
        temp.replace(destination)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


async def sync_router_config(state, conn):
    destination = os.environ.get("OPENCODE_ROUTER_CONFIG")
    if not destination or state.harness.id != "opencode":
        return
    rows = await conn.fetch("SELECT provider_id, encrypted_config FROM ai_router_profiles ORDER BY provider_id")
    profiles = {row["provider_id"]: decode_profile(state, row["encrypted_config"]) for row in rows}
    agents = await conn.fetch("SELECT agent_id, instructions, policy, updated_at FROM agent_settings")
    config = render_config(profiles)
    core_names = await conn.fetch("SELECT name FROM core_mcp_overrides WHERE credential_id IS NOT NULL ORDER BY name")
    if core_names:
        config["mcp"] = {"servers": core_runtime_servers([row["name"] for row in core_names])}
    if agents:
        config["agents"] = {
            name: {"system": system} for name, system in managed_agent_systems(agents).items()
        }
    try:
        await to_thread.run_sync(write_config, Path(destination), config)
    except OSError as exc:
        raise HTTPException(503, "OpenCode router configuration storage is unavailable") from exc


async def wait_for_router(agent: OpenCode, provider_id: str, expected: dict | None):
    try:
        async with asyncio.timeout(8):
            while True:
                response = await agent.client.get(f"/api/provider/{provider_id}", params=LOCATION, timeout=2)
                if expected is None and response.status_code == 404:
                    return
                if expected is not None and response.is_success:
                    provider = response.json()["data"]
                    settings = provider.get("settings", {})
                    if (
                        provider["name"] == expected["name"]
                        and provider["package"] == f"@opencode/ai/providers/{expected['protocol']}"
                        and settings.get("baseURL") == expected["base_url"]
                        and settings.get("apiKey") == expected["api_key"]
                    ):
                        catalog = await agent.request("GET", "/api/model", params=LOCATION, timeout=2)
                        models = {
                            row["id"] for row in catalog.json()["data"]
                            if row["providerID"] == provider_id and row.get("enabled")
                        }
                        if models == set(expected["model_ids"]):
                            return
                await asyncio.sleep(0.2)
    except (httpx.HTTPError, TimeoutError, ValueError, KeyError) as exc:
        raise HTTPException(503, "OpenCode did not load the router change") from exc


@asynccontextmanager
async def publish_change(state, conn, verify):
    published = False
    try:
        async with conn.transaction():
            yield
            await sync_router_config(state, conn)
            published = True
            await verify()
    except (Exception, asyncio.CancelledError):
        if published:
            await sync_router_config(state, conn)
        raise


async def ensure_retains_active_model(state, conn, provider_id: str, models: list[str]):
    selected = await conn.fetchval("SELECT model_selector FROM app_ai_settings WHERE singleton")
    active = OpenCode.parse_model(selected) if selected else require_opencode(state).model
    if active["providerID"] == provider_id and active["id"] not in models:
        raise HTTPException(409, "Select another active model before removing this model")


def check_write_available(state):
    if not os.environ.get("OPENCODE_ROUTER_CONFIG") or state.settings_cipher is None:
        raise HTTPException(503, "Router storage and encryption must be configured")


@router.get("", response_model=list[RouterProfile])
async def list_routers(request: Request):
    """Menampilkan router khusus tanpa nilai API key."""
    state = request.app.state
    rows = await state.db.fetch("SELECT provider_id, encrypted_config FROM ai_router_profiles ORDER BY provider_id")
    return [public_profile(row["provider_id"], decode_profile(state, row["encrypted_config"])) for row in rows]


@router.put("/{slug}", response_model=RouterProfile)
async def save_router(slug: RouterSlug, body: RouterInput, request: Request):
    """Menyimpan endpoint router, format API, dan satu atau beberapa model."""
    state = request.app.state
    check_write_available(state)
    provider_id = ROUTER_PREFIX + slug
    base_url = body.canonical_url()
    async with state.db.acquire() as conn, conn.transaction():
        await lock_ai_settings(conn)
        old = await conn.fetchval("SELECT encrypted_config FROM ai_router_profiles WHERE provider_id = $1", provider_id)
        old_profile = decode_profile(state, old) if old else None
        if body.api_key is None:
            if not old_profile:
                raise HTTPException(422, "An API key is required to add a router")
            previous, current = urlsplit(old_profile["base_url"]), urlsplit(base_url)
            if (previous.scheme, previous.netloc, old_profile["protocol"]) != (current.scheme, current.netloc, body.protocol):
                raise HTTPException(422, "Enter an API key when the router host or protocol changes")
            key = old_profile["api_key"]
        else:
            key = body.api_key.get_secret_value()
        await ensure_retains_active_model(state, conn, provider_id, body.model_ids)
        data = {"name": body.name, "base_url": base_url, "protocol": body.protocol, "model_ids": body.model_ids, "api_key": key}
        async with publish_change(state, conn, lambda: wait_for_router(require_opencode(state), provider_id, data)):
            await conn.execute(
                """INSERT INTO ai_router_profiles (provider_id, encrypted_config) VALUES ($1, $2)
                   ON CONFLICT (provider_id) DO UPDATE SET encrypted_config = excluded.encrypted_config""",
                provider_id, state.settings_cipher.encrypt(json.dumps(data).encode()),
            )
    return public_profile(provider_id, data)


@router.delete("/{slug}", status_code=204, response_class=Response)
async def delete_router(slug: RouterSlug, request: Request):
    """Menghapus router yang tidak digunakan sebagai model aktif."""
    state = request.app.state
    check_write_available(state)
    provider_id = ROUTER_PREFIX + slug
    async with state.db.acquire() as conn, conn.transaction():
        await lock_ai_settings(conn)
        await ensure_retains_active_model(state, conn, provider_id, [])
        async with publish_change(state, conn, lambda: wait_for_router(require_opencode(state), provider_id, None)):
            removed = await conn.fetchval(
                "DELETE FROM ai_router_profiles WHERE provider_id = $1 RETURNING true", provider_id,
            )
            if not removed:
                raise HTTPException(404, "Router not found")
