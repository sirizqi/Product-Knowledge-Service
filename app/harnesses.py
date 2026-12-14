import asyncio
import os
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from app.admin import require_admin
from app.agent_defaults import DEFAULT_MODEL
from app.harness import AIHarness
from app.opencode import OpenCode

router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])


@asynccontextmanager
async def open_opencode():
    async with httpx.AsyncClient(
        base_url=os.environ["OPENCODE_URL"],
        auth=("opencode", os.environ["OPENCODE_PASSWORD"]),
        timeout=httpx.Timeout(15, read=180),
    ) as client:
        yield OpenCode(client, "", DEFAULT_MODEL)


HARNESS_ADAPTERS = {"opencode": open_opencode}


def open_harness(harness_id: str = "opencode") -> AbstractAsyncContextManager[AIHarness]:
    return HARNESS_ADAPTERS[harness_id]()


def require_opencode(state) -> OpenCode:
    if not isinstance(state.harness, OpenCode):
        raise HTTPException(409, "This operation requires an OpenCode harness")
    return state.harness


class HarnessServer(BaseModel):
    name: str
    status: str


class HarnessStatus(BaseModel):
    id: str
    name: str
    version: str | None
    status: Literal["connected", "unavailable"]
    mcp_servers: list[HarnessServer] | None


async def read_mcp_status(harness: AIHarness) -> dict[str, str] | None:
    try:
        return await harness.mcp_status()
    except (httpx.HTTPError, TimeoutError, KeyError, TypeError, ValueError):
        return None


async def read_version(harness: AIHarness) -> tuple[bool, str | None]:
    try:
        return True, await harness.version()
    except (httpx.HTTPError, TimeoutError, ValueError):
        return False, None


@router.get("/harness", response_model=HarnessStatus)
async def harness_status(request: Request):
    """Menampilkan harness aktif dan status server MCP di runtime tanpa kredensial."""
    harness = request.app.state.harness
    (connected, version), servers = await asyncio.gather(read_version(harness), read_mcp_status(harness))
    return HarnessStatus(
        id=harness.id, name=harness.name, version=version,
        status="connected" if connected else "unavailable",
        mcp_servers=[HarnessServer(name=name, status=status) for name, status in sorted(servers.items())]
        if servers is not None else None,
    )
