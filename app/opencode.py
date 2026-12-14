import asyncio
import json
import logging
import re
from copy import copy
from urllib.parse import unquote, urlsplit

import httpx

from app.agent_policy import AgentPolicy, SENSITIVE
from app.harness import AgentError, KnowledgeReply, PromptAnswer

from app.reply_languages import LANGUAGE_NAMES, reply_text

WORKSPACE = {"directory": "/workspace"}
LINK = re.compile(r"https?://[^\s<>\"\])]+")
AZURE_ITEM_PATH = re.compile(r"^/(?:[^/]+/)?_workitems/edit/(\d+)/?$", re.IGNORECASE)
AZURE_ITEM_API_PATH = re.compile(r"^/(?:[^/]+/)?_apis/wit/workitems/(\d+)/?$", re.IGNORECASE)
AZURE_WIKI_PATH = re.compile(r"^/[^/]+/_wiki/wikis/[^/]+", re.IGNORECASE)
UNVERIFIED_REPLY = reply_text("id", "unknown")
CLARIFICATION_REPLY = reply_text("id", "clarify_evidence")
LANGUAGE_CODES = "|".join(LANGUAGE_NAMES)
SCOPE_OUTPUT = re.compile(rf"(IN_SCOPE|OUT_OF_SCOPE|RESTRICTED|GREETING|CLARIFY|LIVE)(?: ({LANGUAGE_CODES}))?")
MARKDOWN_LINK = re.compile(r"\[([^\]\n]+)\]\(https?://[^\s<>]+\)")
logger = logging.getLogger(__name__)


class OpenCode:
    id = "opencode"
    name = "OpenCode"

    def __init__(
        self, client: httpx.AsyncClient, outline_url: str, model: str, azure_orgs: str = "",
    ):
        self.client = client
        self.outline_hosts = self.outline_origins([outline_url])
        self.azure_orgs = {org.strip().casefold() for org in azure_orgs.split(",") if org.strip()}
        self.supplemental_connections: frozenset[str] = frozenset()
        self.model = self.parse_model(model)

    @staticmethod
    def parse_model(model: str) -> dict[str, str]:
        provider, _, name = model.partition("/")
        model_id, _, variant = name.partition("#")
        if not provider or not model_id:
            raise ValueError("Configure a model in provider/model format")
        selection = {"providerID": provider, "id": model_id}
        if variant:
            selection["variant"] = variant
        return selection

    def with_model(self, model: str) -> "OpenCode":
        agent = copy(self)
        agent.model = self.parse_model(model)
        return agent

    @staticmethod
    def outline_origins(urls: list[str]) -> set[tuple[str, str]]:
        return {(parts.scheme, parts.netloc) for url in urls if (parts := urlsplit(url)).netloc}

    def with_knowledge_sources(
        self, outline_urls: list[str], azure_orgs: list[str], supplemental_connections: list[str],
    ) -> "OpenCode":
        agent = copy(self)
        agent.outline_hosts = self.outline_origins(outline_urls)
        agent.azure_orgs = {org.strip().casefold() for org in azure_orgs if org.strip()}
        agent.supplemental_connections = frozenset(supplemental_connections)
        return agent

    @property
    def required_platforms(self) -> set[str]:
        return {
            platform for platform, connections in (("outline", self.outline_hosts), ("azure_devops", self.azure_orgs))
            if connections
        }

    async def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        response = await self.client.request(method, path, **kwargs)
        response.raise_for_status()
        return response

    async def version(self) -> str | None:
        result = (await self.request("GET", "/api/info", timeout=4)).json()
        return result.get("version")

    async def mcp_status(self) -> dict[str, str]:
        async with asyncio.timeout(4):
            data = (await self.request("GET", "/api/mcp", params={"location[directory]": WORKSPACE["directory"]})).json()["data"]
        return {item["name"]: item["status"]["status"] for item in data}

    async def refresh_mcp(self, name: str) -> None:
        await self.request(
            "POST", f"/api/experimental/mcp/{name}/connect",
            params={"location[directory]": WORKSPACE["directory"]}, timeout=8,
        )

    async def create_session(self, title: str, *, agent: str = "product-knowledge") -> str:
        response = await self.request(
            "POST", "/api/session",
            json={
                "location": WORKSPACE,
                "title": title,
                "agent": agent,
                "model": self.model,
            },
        )
        return response.json()["data"]["id"]

    async def configure_session_model(self, session_id: str) -> bool:
        session = f"/api/session/{session_id}"
        response = await self.client.get(session)
        if response.status_code == 404:
            return False
        response.raise_for_status()
        current = response.json()["data"].get("model") or {}
        if (
            current.get("providerID") != self.model["providerID"]
            or current.get("id") != self.model["id"]
            or (current.get("variant") or "default") != self.model.get("variant", "default")
        ):
            await self.request("POST", f"{session}/model", json={"model": self.model})
        return True

    async def answer(self, session_id: str, prompt: str, *, use_core_sources: bool = True) -> PromptAnswer:
        if use_core_sources:
            await self.wait_for_knowledge_source()
        return await self.run_prompt(session_id, prompt)

    async def classify(self, question: str, previous_turns: list[dict], *, include_locale: bool = False) -> str:
        session_id = await self.create_session("Scope check", agent="scope-classifier")
        try:
            payload = {"previous_turns": previous_turns, "current_message": question}
            if include_locale:
                payload["classify_language"] = True
            prompt = json.dumps(payload, ensure_ascii=False)
            decision = (await self.run_prompt(session_id, prompt)).text
        finally:
            try:
                async with asyncio.timeout(4):
                    await self.delete_session(session_id)
            except (httpx.HTTPError, TimeoutError):
                logger.warning("Could not delete OpenCode scope-check session %s", session_id)
        if not (valid := SCOPE_OUTPUT.fullmatch(decision)):
            raise AgentError("OpenCode returned an invalid scope decision")
        return decision if include_locale else valid[1]

    async def run_prompt(self, session_id: str, prompt: str) -> PromptAnswer:
        session = f"/api/session/{session_id}"
        async with self.client.stream("GET", "/api/event") as stream:
            stream.raise_for_status()
            events = read_events(stream)
            async for event in events:
                if event["type"] == "server.connected":
                    break
            else:
                raise AgentError("OpenCode event stream closed before prompt")

            queued = await self.request("POST", f"{session}/prompt", json={"text": prompt})
            prompt_id = queued.json()["data"]["id"]

            async for event in events:
                data = event.get("data", {})
                if data.get("sessionID") != session_id:
                    continue
                kind = event["type"]
                if kind == "session.execution.failed":
                    error = data.get("error", {})
                    if error.get("type") == "provider.free-limit" or error.get("status") == 429:
                        retry = error.get("retryAfterMs")
                        raise AgentError(
                            "OpenCode model rate limited", code="model_rate_limited",
                            retry_after_ms=retry if isinstance(retry, int) and retry > 0 else None,
                        )
                    raise AgentError("OpenCode execution failed")
                elif kind == "session.execution.interrupted":
                    raise AgentError("OpenCode execution interrupted")
                elif kind == "session.execution.succeeded":
                    break
            else:
                raise AgentError("OpenCode event stream closed before completion")

        answer = await self.read_answer(session, prompt_id)
        if not answer.text:
            raise AgentError("OpenCode returned no answer")
        return answer

    async def wait_for_knowledge_source(self) -> None:
        # OpenCode initializes MCP lazily on first access to the workspace.
        for attempt in range(10):
            if attempt:
                await asyncio.sleep(0.5)
            servers = (await self.request("GET", "/api/mcp")).json()["data"]
            statuses = {
                server["status"]["status"] for server in servers
                if server["name"] == "outline" or server["name"].startswith(("outline_", "azure_devops_"))
                or (server["name"] == "supplemental" and self.supplemental_connections)
            }
            if "connected" in statuses:
                return
        raise AgentError("No knowledge source MCP is connected", code="knowledge_unavailable")

    async def read_answer(self, session: str, prompt_id: str) -> PromptAnswer:
        params = {"limit": 50, "order": "desc"}
        parts = []
        model = None
        evidence = set()
        while True:
            result = (await self.request("GET", f"{session}/message", params=params)).json()
            for message in result["data"]:
                if message["id"] == prompt_id:
                    return PromptAnswer("\n\n".join(reversed(parts)).strip(), model, frozenset(evidence))
                if message["type"] == "user":
                    return PromptAnswer("", None)
                if message["type"] == "assistant" and not message.get("error"):
                    for part in message["content"]:
                        if part["type"] == "tool":
                            evidence.update(self.tool_evidence(part))
                    text_parts = [
                        part["text"] for part in reversed(message["content"])
                        if part["type"] == "text" and part["text"].strip()
                    ]
                    if not parts and text_parts:
                        ref = message.get("model") or {}
                        if ref.get("providerID") and ref.get("id"):
                            model = f"{ref['providerID']}/{ref['id']}"
                            if ref.get("variant") not in {None, "", "default"}:
                                model += f"#{ref['variant']}"
                        parts.extend(text_parts)
            cursor = result["cursor"].get("next")
            if not cursor:
                return PromptAnswer("", None)
            params = {"limit": 50, "cursor": cursor}

    async def interrupt(self, session_id: str) -> None:
        await self.request("POST", f"/api/session/{session_id}/interrupt")

    async def delete_session(self, session_id: str) -> None:
        response = await self.client.delete(f"/api/session/{session_id}")
        if response.status_code != 404:
            response.raise_for_status()

    def source_key(self, url: str, *, allow_api_link: bool = False) -> tuple[str, ...] | None:
        try:
            parts = urlsplit(url)
        except ValueError:
            return None
        path = unquote(parts.path)
        if (parts.scheme, parts.netloc) in self.outline_hosts:
            if path.startswith(("/doc/", "/s/")):
                return ("outline", path.rstrip("/"))
        if parts.scheme != "https":
            return None
        host = parts.netloc.casefold()
        if host == "dev.azure.com":
            org, _, path = path[1:].partition("/")
            org = org.casefold()
            path = "/" + path
        elif host.endswith(".visualstudio.com"):
            org = host.removesuffix(".visualstudio.com")
        else:
            return None
        if org not in self.azure_orgs:
            return None
        item = AZURE_ITEM_PATH.match(path)
        if item is None and allow_api_link:
            item = AZURE_ITEM_API_PATH.match(path)
        if item:
            return ("azure_devops", org, "workitem", item[1])
        if AZURE_WIKI_PATH.match(path):
            return ("azure_devops", org, path.rstrip("/").casefold(), unquote(parts.query))
        return None

    def tool_evidence(self, part: dict) -> set[tuple[str, ...]]:
        state = part.get("state", {})
        if state.get("status") != "completed" or (state.get("metadata") or {}).get("isError"):
            return set()
        name = part.get("name", "")
        texts = [block["text"] for block in state.get("content", []) if block.get("type") == "text"]
        if not texts:
            return set()
        if name == "supplemental_search":
            provider = (state.get("input") or {}).get("provider")
            if not isinstance(provider, str):
                return set()
            keys = {
                key for text in texts for url in metadata_urls(tool_json(text))
                if (key := supplemental_key(url))
            }
            return {("supplemental", provider, *key[1:]) for key in keys} | {("live", provider, *key) for key in keys}
        if name.startswith("outline_") and name.endswith("_fetch"):
            if len(texts) < 2 or not any(text.strip() for text in texts[1:]):
                return set()
            metadata = tool_json(texts[0])
            document = metadata.get("document") if isinstance(metadata, dict) else None
            urls = [document.get("url")] if isinstance(document, dict) else []
            family = "outline"
        elif name.startswith("azure_devops_"):
            family = "azure_devops"
            args = state.get("input") or {}
            if name.endswith("_wiki") and not name.endswith("_search_wiki"):
                action = args.get("action")
                if action == "get_page_content":
                    lines = texts[0].splitlines()
                    urls = [args.get("url")] if (
                        len(lines) >= 3 and "[UNTRUSTED WIKI PAGE CONTENT" in lines[0]
                        and any(line.strip() for line in lines[1:-1])
                    ) else []
                else:
                    urls = []
            elif name.endswith("_wit_work_item"):
                urls = [url for text in texts for url in metadata_urls(tool_json(text))]
            else:
                urls = []
        else:
            return set()
        return {
            key for url in urls if isinstance(url, str)
            if (key := self.source_key(url, allow_api_link=True)) and key[0] == family
        }

    def verified_sources(self, reply: PromptAnswer) -> list[str]:
        sources = {}
        families = set()
        for match in LINK.findall(reply.text):
            url = match.rstrip(".,;!?")
            key = self.source_key(url)
            if key and key in reply.evidence:
                sources[url] = None
                families.add(key[0])
            elif (supplemental := supplemental_key(url)) and any(
                ("supplemental", provider, *supplemental[1:]) in reply.evidence
                for provider in self.supplemental_connections
            ):
                sources[url] = None
        return list(sources) if self.required_platforms <= families else []

    def knowledge_reply(self, reply: PromptAnswer, previous_clarification: str | None = None, *,
                        policy: AgentPolicy | None = None, locale: str = "id",
                        local_sources: set[str] | None = None, live_connector: str = "") -> KnowledgeReply:
        unverified = policy.unknown(locale) if policy else reply_text(locale, "unknown")
        clarification = reply_text(locale, "clarify_evidence")
        kind, _, body = reply.text.partition("\n")
        body = body.strip()
        if SENSITIVE.search(body):
            safe = policy.refusal(locale) if policy else reply_text(locale, "unknown")
            return KnowledgeReply(safe, "unverified", reply.model)
        if kind.strip() == "ANSWER" and body:
            links = dict.fromkeys(link.rstrip(".,;!?") for link in LINK.findall(body))
            if live_connector:
                sources = [link for link in links
                           if (key := supplemental_key(link)) and ("live", live_connector, *key) in reply.evidence]
            elif local_sources is not None:
                sources = [link for link in links if link in local_sources]
            else:
                sources = self.verified_sources(PromptAnswer(body, reply.model, reply.evidence))
            if sources:
                if policy and not policy.cite_sources:
                    text = MARKDOWN_LINK.sub(r"\1", body)
                    text = LINK.sub("", text).strip()
                    return KnowledgeReply(text, "answer", reply.model) if text else KnowledgeReply(unverified, "unverified")
                return KnowledgeReply(body, "answer", reply.model, tuple(sources))
        if kind.strip() == "CLARIFY" and is_single_question(body):
            if question_key(body) != question_key(previous_clarification or ""):
                return KnowledgeReply(body, "clarification", reply.model)
            return KnowledgeReply(unverified, "unverified", reply.model if policy else None)
        if kind.strip() == "UNVERIFIED":
            return KnowledgeReply(unverified, "unverified", reply.model if policy else None)
        if question_key(previous_clarification or "") == question_key(clarification):
            return KnowledgeReply(unverified, "unverified", reply.model if policy else None)
        return KnowledgeReply(clarification, "clarification")


def is_single_question(text: str) -> bool:
    return (
        5 <= len(text) <= 350
        and len(text.splitlines()) == 1
        and text.endswith(("?", "？"))
        and text.count("?") + text.count("？") == 1
        and not re.search(r"[.!](?:\s|$)|[。！<>`]", text)
        and not LINK.search(text)
    )


def question_key(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.casefold()))


def tool_json(text: str):
    lines = text.strip().splitlines()
    if len(lines) >= 3 and lines[0].startswith("<<") and lines[-1].startswith("<</"):
        text = "\n".join(lines[1:-1])
    try:
        return json.loads(text)
    except ValueError:
        return None


def metadata_urls(value):
    if isinstance(value, list):
        for item in value:
            yield from metadata_urls(item)
    elif isinstance(value, dict):
        for field in ("url", "remoteUrl", "pageUrl"):
            if isinstance(value.get(field), str):
                yield value[field]
        for field in ("results", "value"):
            if isinstance(value.get(field), list):
                yield from metadata_urls(value[field])


def supplemental_key(url: str) -> tuple[str, ...] | None:
    try:
        parts = urlsplit(url)
        if parts.scheme == "https" and parts.hostname and not (parts.username or parts.password):
            return (
                "supplemental", parts.netloc.casefold(), unquote(parts.path).rstrip("/"),
                unquote(parts.query),
            )
    except ValueError:
        pass
    return None


async def read_events(response: httpx.Response):
    fields = []
    async for line in response.aiter_lines():
        if line.startswith("data:"):
            fields.append(line[5:].lstrip(" "))
        elif not line and fields:
            event = json.loads("\n".join(fields))
            fields.clear()
            yield event
