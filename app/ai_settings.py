import asyncio
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints, field_validator

from app.admin import require_admin
from app.branding import DEFAULT_BRAND_NAME
from app.harness import AIHarness
from app.harnesses import require_opencode
from app.opencode import WORKSPACE, AgentError, OpenCode

router = APIRouter(prefix="/admin/ai", dependencies=[Depends(require_admin)])
PROVIDER_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"
LOCATION = {"location[directory]": WORKSPACE["directory"]}
ProviderID = Annotated[str, StringConstraints(pattern=PROVIDER_PATTERN)]
IntegrationPath = Annotated[str, Path(pattern=PROVIDER_PATTERN)]
ModelID = Annotated[str, StringConstraints(pattern=r"^[^\s#\x00-\x1f]{1,260}$")]


class ModelSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: ProviderID
    model_id: ModelID
    variant: ModelID | None = None

    def selector(self) -> str:
        model = f"{self.provider_id}/{self.model_id}"
        return f"{model}#{self.variant}" if self.variant else model

    @classmethod
    def from_opencode(cls, model: dict[str, str]):
        return cls(provider_id=model["providerID"], model_id=model["id"], variant=model.get("variant"))


class ActiveModel(BaseModel):
    active: ModelSelection
    origin: Literal["admin", "deployment"]


class ModelOption(ModelSelection):
    name: str
    variants: list[str]
    free_tier: bool


class OAuthMethod(BaseModel):
    id: str
    label: str
    fields: list[dict]


class ProviderOption(BaseModel):
    id: str
    name: str
    supports_api_key: bool
    credential_connected: bool
    oauth_methods: list[OAuthMethod] = Field(default_factory=list)


class Options(ActiveModel):
    providers: list[ProviderOption]
    models: list[ModelOption]


class ProviderKey(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_key: Annotated[SecretStr, Field(min_length=1, max_length=4096)]

    @field_validator("api_key")
    @classmethod
    def check_key(cls, value: SecretStr) -> SecretStr:
        key = value.get_secret_value().strip()
        if not key or any(char.isspace() for char in key):
            raise ValueError("Enter a provider API key without spaces")
        return SecretStr(key)


async def configured_agent(state) -> AIHarness:
    selected = await state.db.fetchval("SELECT model_selector FROM app_ai_settings WHERE singleton")
    return state.harness.with_model(selected) if selected else state.harness


async def lock_ai_settings(conn) -> None:
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('app-ai-settings', 0))")


async def active_model(state) -> ActiveModel:
    selected = await state.db.fetchval("SELECT model_selector FROM app_ai_settings WHERE singleton")
    model = OpenCode.parse_model(selected) if selected else require_opencode(state).model
    return ActiveModel(active=ModelSelection.from_opencode(model), origin="admin" if selected else "deployment")


async def catalog_request(agent: OpenCode, path: str):
    try:
        return (await agent.request("GET", path, params=LOCATION, timeout=12)).json()["data"]
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404 and path.startswith("/api/integration/"):
            raise HTTPException(404, "Provider integration not found") from exc
        raise HTTPException(502, "OpenCode catalog is unavailable") from exc
    except (httpx.RequestError, ValueError, KeyError) as exc:
        raise HTTPException(502, "OpenCode catalog is unavailable") from exc


def supports_api_key(integration: dict) -> bool:
    key_methods = [method for method in integration["methods"] if method["type"] == "key"]
    return len(key_methods) == 1 and not key_methods[0].get("form")


def oauth_methods(integration: dict) -> list[OAuthMethod]:
    return [
        OAuthMethod(
            id=method["id"], label=method["label"],
            fields=[field for field in method.get("form", []) if not field.get("hidden")],
        )
        for method in integration["methods"] if method["type"] == "oauth"
    ]


async def list_models(agent: OpenCode) -> list[ModelOption]:
    models = await catalog_request(agent, "/api/model")
    return [
        ModelOption(
            provider_id=row["providerID"], model_id=row["id"], name=row["name"],
            variants=[item["id"] for item in row.get("variants", []) or []],
            free_tier=row["providerID"] == "opencode" and row["id"].endswith("-free"),
        )
        for row in models
        if row.get("enabled") and row.get("type") == "chat" and row.get("capabilities", {}).get("tools") is True
    ]


async def validate_model(agent: OpenCode, selected: ModelSelection):
    for model in await list_models(agent):
        if model.provider_id == selected.provider_id and model.model_id == selected.model_id:
            if selected.variant is None or selected.variant in model.variants:
                return
            raise HTTPException(422, "Model variant is unavailable")
    raise HTTPException(422, "Select an available chat model with tool calling")


@router.get("", response_model=Options)
async def model_settings(request: Request):
    """Katalog model OpenCode dan pilihan aktif. Kredensial provider tidak ditampilkan."""
    state = request.app.state
    active, models, integrations, custom = await asyncio.gather(
        active_model(state), list_models(require_opencode(state)), catalog_request(require_opencode(state), "/api/integration"),
        state.db.fetch("SELECT provider_id FROM ai_router_profiles"),
    )
    custom_ids = {row["provider_id"] for row in custom}
    providers = {
        row["id"]: ProviderOption(
            id=row["id"], name=row["name"], supports_api_key=row["id"] not in custom_ids and supports_api_key(row),
            credential_connected=row["id"] in custom_ids or bool(row.get("connections")),
            oauth_methods=oauth_methods(row) if row["id"] not in custom_ids else [],
        )
        for row in integrations
    }
    for model in models:
        if model.provider_id not in providers:
            providers[model.provider_id] = ProviderOption(
                id=model.provider_id, name=model.provider_id, supports_api_key=False,
                credential_connected=model.provider_id in custom_ids,
            )
    eligible = {model.provider_id for model in models} | {active.active.provider_id}
    listed = [
        provider for provider in providers.values()
        if provider.supports_api_key or provider.oauth_methods or provider.id in eligible
    ]
    return Options(**active.model_dump(), models=models, providers=sorted(listed, key=lambda p: p.name.casefold()))


@router.put("/model", response_model=ActiveModel)
async def set_model(body: ModelSelection, request: Request):
    """Memilih model untuk giliran chat berikutnya."""
    state = request.app.state
    async with state.db.acquire() as conn, conn.transaction():
        await lock_ai_settings(conn)
        await validate_model(require_opencode(state), body)
        await conn.execute(
            """INSERT INTO app_ai_settings (singleton, model_selector) VALUES (true, $1)
               ON CONFLICT (singleton) DO UPDATE SET model_selector = excluded.model_selector""",
            body.selector(),
        )
    return ActiveModel(active=body, origin="admin")


@router.delete("/model", response_model=ActiveModel)
async def reset_model(request: Request):
    """Kembali menggunakan model yang dikonfigurasi saat deployment."""
    state = request.app.state
    async with state.db.acquire() as conn, conn.transaction():
        await lock_ai_settings(conn)
        await conn.execute("DELETE FROM app_ai_settings WHERE singleton")
    return ActiveModel(active=ModelSelection.from_opencode(require_opencode(state).model), origin="deployment")


@router.post("/providers/{integration_id}/key", status_code=204, response_class=Response)
async def connect_provider(integration_id: IntegrationPath, body: ProviderKey, request: Request):
    """Menghubungkan API key melalui penyimpanan kredensial OpenCode."""
    state = request.app.state
    if await state.db.fetchval("SELECT true FROM ai_router_profiles WHERE provider_id = $1", integration_id):
        raise HTTPException(422, "Update the API key in the router settings")
    agent = require_opencode(state)
    integration_path = f"/api/integration/{integration_id}"
    if not supports_api_key(await catalog_request(agent, integration_path)):
        raise HTTPException(422, "This provider requires a different connection method")
    try:
        await agent.request(
            "POST", f"{integration_path}/connect/key", params=LOCATION, timeout=20,
            json={"key": body.api_key.get_secret_value(), "label": DEFAULT_BRAND_NAME},
        )
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in {400, 403, 404, 422}:
            raise HTTPException(422, "OpenCode could not register this provider key") from exc
        raise HTTPException(502, "OpenCode provider connection is unavailable") from exc
    except httpx.RequestError as exc:
        raise HTTPException(502, "OpenCode provider connection is unavailable") from exc


@router.post("/model/test", status_code=204, response_class=Response)
async def test_model(body: ModelSelection, request: Request):
    """Menguji akses model dengan satu pesan sederhana tanpa memakai sumber pengetahuan."""
    agent = require_opencode(request.app.state)
    await validate_model(agent, body)
    try:
        async with asyncio.timeout(30):
            decision = await agent.with_model(body.selector()).classify("Halo!", [])
            if decision != "GREETING":
                raise AgentError("Unexpected test response")
    except AgentError as exc:
        if exc.code == "model_rate_limited":
            raise HTTPException(429, "The provider rate limited the test") from exc
        raise HTTPException(422, "The model could not answer the test. Check the provider connection and quota") from exc
    except (httpx.HTTPError, TimeoutError) as exc:
        raise HTTPException(502, "OpenCode could not run the model test") from exc
