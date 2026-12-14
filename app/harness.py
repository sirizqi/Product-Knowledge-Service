from dataclasses import dataclass
from typing import Literal, Protocol

from app.agent_policy import AgentPolicy


@dataclass(frozen=True)
class PromptAnswer:
    text: str
    model: str | None
    evidence: frozenset[tuple[str, ...]] = frozenset()


@dataclass(frozen=True)
class KnowledgeReply:
    text: str
    kind: Literal["answer", "clarification", "unverified"]
    model: str | None = None
    sources: tuple[str, ...] = ()


class AgentError(Exception):
    def __init__(
        self, message: str, *, code: str = "agent_error", retry_after_ms: int | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.retry_after_ms = retry_after_ms


class AIHarness(Protocol):
    id: str
    name: str
    supplemental_connections: frozenset[str]

    @property
    def required_platforms(self) -> set[str]: ...

    def with_model(self, model: str) -> "AIHarness": ...

    def with_knowledge_sources(
        self, outline_urls: list[str], azure_orgs: list[str], supplemental_connections: list[str],
    ) -> "AIHarness": ...

    async def version(self) -> str | None: ...
    async def mcp_status(self) -> dict[str, str]: ...
    async def refresh_mcp(self, name: str) -> None: ...
    async def create_session(self, title: str, *, agent: str = "product-knowledge") -> str: ...
    async def configure_session_model(self, session_id: str) -> bool: ...
    async def delete_session(self, session_id: str) -> None: ...
    async def interrupt(self, session_id: str) -> None: ...
    async def classify(self, question: str, previous_turns: list[dict], *, include_locale: bool = False) -> str: ...
    async def answer(self, session_id: str, prompt: str, *, use_core_sources: bool = True) -> PromptAnswer: ...

    def knowledge_reply(
        self, reply: PromptAnswer, previous_clarification: str | None = None, *,
        policy: AgentPolicy | None = None, locale: str = "id",
        local_sources: set[str] | None = None, live_connector: str = "",
    ) -> KnowledgeReply: ...
