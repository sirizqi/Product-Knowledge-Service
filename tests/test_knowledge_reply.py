import unittest
from unittest.mock import AsyncMock, Mock

from app.opencode import CLARIFICATION_REPLY, UNVERIFIED_REPLY, OpenCode, PromptAnswer

OUTLINE = "https://outline.example.com/doc/onboarding-guide"
AZURE = "https://dev.azure.com/example/chat/_workitems/edit/42"
SUPPLEMENTAL = "https://wiki.example.com/onboarding"
MODEL = "provider/model"


class KnowledgeReplyTests(unittest.TestCase):
    def setUp(self):
        self.agent = OpenCode(Mock(), "https://outline.example.com/mcp", MODEL, "example")
        self.sources = frozenset({self.agent.source_key(OUTLINE), self.agent.source_key(AZURE)})
        self.answer = f"ANSWER\nSee the [guide]({OUTLINE}) and [work item]({AZURE})."

    def test_answer_requires_matched_evidence_from_both_sources(self):
        result = self.agent.knowledge_reply(PromptAnswer(self.answer, MODEL, self.sources))
        self.assertEqual(result.kind, "answer")
        self.assertEqual(result.sources, (OUTLINE, AZURE))
        self.assertNotIn("ANSWER", result.text)
        for evidence in (frozenset(), frozenset({self.agent.source_key(OUTLINE)})):
            result = self.agent.knowledge_reply(PromptAnswer(self.answer, MODEL, evidence))
            self.assertEqual(result.text, CLARIFICATION_REPLY)
            self.assertFalse(result.sources)

    def test_single_platform_is_enough_when_it_is_the_only_one_configured(self):
        agent = self.agent.with_knowledge_sources(["https://outline.example.com/mcp"], [], [])
        reply = PromptAnswer(f"ANSWER\nSee the [guide]({OUTLINE}).", MODEL, frozenset({agent.source_key(OUTLINE)}))
        self.assertEqual(agent.knowledge_reply(reply).sources, (OUTLINE,))

    def test_enabled_supplemental_source_can_ground_a_workspace_answer(self):
        agent = self.agent.with_knowledge_sources([], [], ["team-wiki"])
        body = f"ANSWER\nSee the [guide]({SUPPLEMENTAL})."
        part = {
            "name": "supplemental_search",
            "state": {"status": "completed", "input": {"provider": "team-wiki"},
                      "content": [{"type": "text", "text": f'{{"results":[{{"url":"{SUPPLEMENTAL}"}}]}}'}]},
        }
        evidence = frozenset(agent.tool_evidence(part))
        grounded = PromptAnswer(body, MODEL, evidence)
        self.assertEqual(agent.knowledge_reply(grounded).sources, (SUPPLEMENTAL,))
        self.assertEqual(self.agent.knowledge_reply(grounded).kind, "clarification")
        other = agent.with_knowledge_sources([], [], ["other-wiki"])
        self.assertEqual(other.knowledge_reply(grounded).kind, "clarification")

    def test_valid_clarification_is_presented_with_no_citations(self):
        question = "Kamu memakai antarmuka web atau API?"
        result = self.agent.knowledge_reply(PromptAnswer(f"CLARIFY\n{question}", MODEL, self.sources))
        self.assertEqual((result.kind, result.text, result.model), ("clarification", question, MODEL))
        self.assertFalse(result.sources)

    def test_clarification_cannot_include_an_answer_or_multiple_questions(self):
        for body in ("Aksesnya sudah aktif. Kamu memakai API?", "Aplikasi? Atau API?", f"Bisa cek {OUTLINE}?"):
            with self.subTest(body=body):
                result = self.agent.knowledge_reply(PromptAnswer(f"CLARIFY\n{body}", MODEL, self.sources))
                self.assertEqual(result.text, CLARIFICATION_REPLY)

    def test_missing_mode_and_repeated_questions_are_handled_safely(self):
        question = "Kamu memakai antarmuka web atau API?"
        repeated = self.agent.knowledge_reply(PromptAnswer(f"CLARIFY\n{question}", MODEL), question)
        self.assertEqual(repeated.kind, "unverified")
        self.assertEqual(self.agent.knowledge_reply(PromptAnswer("UNVERIFIED", MODEL)).text, UNVERIFIED_REPLY)
        self.assertEqual(
            self.agent.knowledge_reply(PromptAnswer(self.answer.removeprefix("ANSWER\n"), MODEL, self.sources)).text,
            CLARIFICATION_REPLY,
        )

    def test_search_result_is_not_a_read_work_item(self):
        state = {"status": "completed", "content": [{"type": "text", "text": f'{{"url":"{AZURE}"}}'}]}
        self.assertFalse(self.agent.tool_evidence({"name": "azure_devops_example_search_workitem", "state": state}))
        self.assertEqual(
            self.agent.tool_evidence({"name": "azure_devops_example_wit_work_item", "state": state}),
            {self.agent.source_key(AZURE)},
        )


class ReadAnswerTests(unittest.IsolatedAsyncioTestCase):
    async def test_final_reply_excludes_narration_before_search(self):
        agent = OpenCode(Mock(), "https://outline.example.com/mcp", MODEL, "example")
        messages = [
            {"id": "final", "type": "assistant", "content": [{"type": "text", "text": "CLARIFY\nWhat service?"}]},
            {"id": "lead", "type": "assistant", "content": [{"type": "text", "text": "Looking up the sources."}]},
            {"id": "prompt", "type": "user"},
        ]
        agent.request = AsyncMock(return_value=Mock(**{"json.return_value": {"data": messages, "cursor": {}}}))
        reply = await agent.read_answer("/api/session/fixture", "prompt")
        self.assertEqual(reply.text, "CLARIFY\nWhat service?")


if __name__ == "__main__":
    unittest.main()
