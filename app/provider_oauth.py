from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints

from app.admin import require_admin
from app.harnesses import require_opencode
from app.ai_settings import LOCATION, IntegrationPath, catalog_request

router = APIRouter(prefix="/admin/ai/providers", dependencies=[Depends(require_admin)])
AttemptID = Annotated[str, Path(pattern=r"^[a-zA-Z0-9_.-]{1,200}$")]
AnswerText = Annotated[str, StringConstraints(max_length=4096)]
OAuthAnswer = AnswerText | bool | int | float | Annotated[list[AnswerText], Field(max_length=32)]


class OAuthStart(BaseModel):
    model_config = ConfigDict(extra="forbid")

    method_id: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    answers: dict[str, OAuthAnswer] = Field(default_factory=dict, max_length=32)


class OAuthAttempt(BaseModel):
    attempt_id: str
    url: str
    instructions: str
    mode: Literal["auto", "code"]
    paste: bool = False


class OAuthStatus(BaseModel):
    status: Literal["pending", "complete", "failed", "expired"]


class OAuthComplete(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: Annotated[SecretStr, Field(min_length=1, max_length=16384)]


def read_attempt(result: httpx.Response) -> OAuthAttempt:
    try:
        data = result.json()["data"]
        url = urlsplit(data["url"])
        if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password:
            raise ValueError("Invalid authorization URL")
        return OAuthAttempt(
            attempt_id=data["attemptID"], url=data["url"], instructions=data["instructions"],
            mode=data["mode"], paste=data.get("paste", False),
        )
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(502, "OpenCode did not return a valid sign-in attempt") from exc


def oauth_path(integration_id: str, attempt_id: str = "") -> str:
    path = f"/api/integration/{integration_id}/connect/oauth"
    return f"{path}/{attempt_id}" if attempt_id else path


async def oauth_request(request: Request, method: str, path: str, **kwargs):
    try:
        return await require_opencode(request.app.state).request(method, path, params=LOCATION, timeout=25, **kwargs)
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status == 404:
            raise HTTPException(404, "Provider sign-in attempt or method is unavailable") from exc
        if status in {400, 403, 422}:
            raise HTTPException(422, "OpenCode could not complete this sign-in step") from exc
        if status == 429:
            raise HTTPException(429, "Provider sign-in is rate limited") from exc
        raise HTTPException(502, "OpenCode sign-in is unavailable") from exc
    except httpx.RequestError as exc:
        raise HTTPException(502, "OpenCode sign-in is unavailable") from exc


def form_answers(method: dict, supplied: dict) -> dict:
    fields = method.get("form", [])
    allowed = {field["key"] for field in fields if not field.get("hidden") and field["type"] != "external"}
    if not supplied.keys() <= allowed:
        raise HTTPException(422, "Use the fields provided for this sign-in method")
    answers = {field["key"]: field["default"] for field in fields if "default" in field}
    answers.update(supplied)
    return {
        field["key"]: answers[field["key"]]
        for field in fields if field["key"] in answers and all(
            (answers.get(condition["key"]) == condition["value"]) == (condition["op"] == "eq")
            for condition in field.get("when", [])
        )
    }


@router.post("/{integration_id}/oauth", response_model=OAuthAttempt)
async def begin_oauth(integration_id: IntegrationPath, body: OAuthStart, request: Request, response: Response):
    """Memulai sign-in dengan metode OAuth yang ditawarkan OpenCode."""
    state = request.app.state
    if await state.db.fetchval("SELECT true FROM ai_router_profiles WHERE provider_id = $1", integration_id):
        raise HTTPException(422, "This router uses its own credential settings")
    integration = await catalog_request(require_opencode(state), f"/api/integration/{integration_id}")
    method = next((m for m in integration["methods"] if m["type"] == "oauth" and m["id"] == body.method_id), None)
    if method is None:
        raise HTTPException(422, "This provider does not offer that OAuth method")
    result = await oauth_request(
        request, "POST", oauth_path(integration_id),
        json={"methodID": body.method_id, "answer": form_answers(method, body.answers)},
    )
    response.headers["Cache-Control"] = "no-store"
    return read_attempt(result)


@router.get("/{integration_id}/oauth/{attempt_id}", response_model=OAuthStatus)
async def oauth_status(integration_id: IntegrationPath, attempt_id: AttemptID, request: Request, response: Response):
    """Melihat status sign-in tanpa mengakses token provider."""
    response.headers["Cache-Control"] = "no-store"
    try:
        result = await oauth_request(request, "GET", oauth_path(integration_id, attempt_id))
    except HTTPException as exc:
        if exc.status_code == 404:
            return OAuthStatus(status="expired")
        raise
    try:
        return OAuthStatus(status=result.json()["data"]["status"])
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(502, "OpenCode did not return a valid sign-in status") from exc


@router.post("/{integration_id}/oauth/{attempt_id}/complete", status_code=204, response_class=Response)
async def complete_oauth(integration_id: IntegrationPath, attempt_id: AttemptID, body: OAuthComplete, request: Request):
    """Menyerahkan kode atau URL callback ke OpenCode untuk menyelesaikan sign-in."""
    code = body.code.get_secret_value().strip()
    if not code:
        raise HTTPException(422, "Enter the authorization code or callback URL")
    await oauth_request(request, "POST", oauth_path(integration_id, attempt_id) + "/complete", json={"code": code})


@router.delete("/{integration_id}/oauth/{attempt_id}", status_code=204, response_class=Response)
async def cancel_oauth(integration_id: IntegrationPath, attempt_id: AttemptID, request: Request):
    """Membatalkan percobaan sign-in yang belum selesai."""
    try:
        await oauth_request(request, "DELETE", oauth_path(integration_id, attempt_id))
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
