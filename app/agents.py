import asyncio
import os
from datetime import datetime
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator

from app.admin import require_admin
from app.agent_defaults import AGENT_DEFAULTS, AGENT_NAMES, managed_agent_systems
from app.agent_policy import AgentPolicy, SENSITIVE, read_policy
from app.ai_routers import publish_change
from app.ai_settings import LOCATION, lock_ai_settings
from app.harnesses import require_opencode

router = APIRouter(prefix="/admin/agents", dependencies=[Depends(require_admin)])
AgentID = Literal["product-knowledge", "scope-classifier"]


class AgentEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instructions: Annotated[str, StringConstraints(strip_whitespace=True, max_length=12000)]
    policy: AgentPolicy | None = None

    @field_validator("instructions")
    @classmethod
    def literal_instructions(cls, value):
        if "{env:" in value or "{file:" in value or SENSITIVE.search(value):
            raise ValueError("Configuration substitutions are unavailable in agent instructions")
        return value


class AgentInfo(BaseModel):
    id: AgentID
    name: str
    instructions: str
    updated_at: datetime | None
    policy: AgentPolicy | None


def profile(agent_id, instructions, updated_at, policy):
    return AgentInfo(
        id=agent_id, name=policy.display_name if policy else AGENT_NAMES[agent_id],
        instructions=instructions if updated_at else AGENT_DEFAULTS[agent_id], updated_at=updated_at,
        policy=(policy or AgentPolicy()) if agent_id == "product-knowledge" else None,
    )


async def wait_for_agents(runtime, expected):
    try:
        async with asyncio.timeout(8):
            while True:
                result = await runtime.request("GET", "/api/agent", params=LOCATION, timeout=2)
                loaded = {row["id"]: row.get("system") for row in result.json()["data"]}
                if all(loaded.get(name) == system for name, system in expected.items()):
                    return
                await asyncio.sleep(0.2)
    except (TimeoutError, httpx.HTTPError, KeyError, ValueError) as exc:
        raise HTTPException(503, "OpenCode did not load the agent change") from exc


@router.get("", response_model=list[AgentInfo])
async def list_agents(request: Request):
    rows = await request.app.state.db.fetch("SELECT agent_id, instructions, policy, updated_at FROM agent_settings ORDER BY agent_id")
    return [
        profile(row["agent_id"], row["instructions"], row["updated_at"], read_policy(row["policy"]))
        for row in rows if row["agent_id"] in AGENT_NAMES
    ]


async def update_agent(request: Request, agent_id: AgentID, instructions: str, edited: bool,
                       policy: AgentPolicy | None = None, replace_policy: bool = False):
    if not os.environ.get("OPENCODE_ROUTER_CONFIG"):
        raise HTTPException(503, "Managed OpenCode config storage is unavailable")
    state = request.app.state
    async with state.db.acquire() as conn, conn.transaction():
        await lock_ai_settings(conn)
        if policy and policy.live_connector and not await conn.fetchval(
            "SELECT enabled FROM knowledge_connectors WHERE name = $1 AND kind = 'mcp'", policy.live_connector,
        ):
            raise HTTPException(422, "Choose an enabled external MCP for live data")
        expected = {}
        async with publish_change(state, conn, lambda: wait_for_agents(require_opencode(state), expected)):
            row = await conn.fetchrow(
                """UPDATE agent_settings SET instructions = $2,
                   updated_at = CASE WHEN $3 THEN statement_timestamp() ELSE NULL END,
                   policy = CASE WHEN $4 THEN $5::jsonb ELSE policy END
                   WHERE agent_id = $1 RETURNING updated_at, policy""",
                agent_id, instructions, edited, replace_policy, policy.model_dump_json() if policy else None,
            )
            expected.update(managed_agent_systems(await conn.fetch(
                "SELECT agent_id, instructions, policy, updated_at FROM agent_settings",
            )))
    return profile(agent_id, instructions, row["updated_at"], read_policy(row["policy"]))


@router.put("/{agent_id}", response_model=AgentInfo)
async def save_agent(agent_id: AgentID, body: AgentEdit, request: Request):
    """Mengubah instruksi agent mulai eksekusi berikutnya."""
    if body.policy and agent_id != "product-knowledge":
        raise HTTPException(422, "Edit the policy on the knowledge agent")
    if not body.instructions and not body.policy:
        raise HTTPException(422, "Enter instructions or configure the agent policy")
    return await update_agent(request, agent_id, body.instructions, edited=True, policy=body.policy,
                              replace_policy=body.policy is not None)


@router.delete("/{agent_id}/override", response_model=AgentInfo)
async def reset_agent(agent_id: AgentID, request: Request):
    """Mengembalikan instruksi agent ke bawaan deployment."""
    return await update_agent(request, agent_id, AGENT_DEFAULTS[agent_id], edited=False, replace_policy=True)
