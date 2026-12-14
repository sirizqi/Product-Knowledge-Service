import unittest
from unittest.mock import Mock

from app.agent_policy import AgentPolicy, policy_system
from app.knowledge_documents import chunk_text
from app.opencode import SCOPE_OUTPUT, OpenCode, PromptAnswer, supplemental_key
from app.reply_languages import LANGUAGE_NAMES, reply_text


SOURCE = "https://docs.example.com/operations/onboarding"


class AgentPolicyTests(unittest.TestCase):
    def setUp(self):
        self.agent = OpenCode(Mock(), "", "example/model")

    def test_hiding_citations_keeps_evidence_required(self):
        policy = AgentPolicy(cite_sources=False, escalation_team="Ops")
        reply = PromptAnswer(f"ANSWER\nRead the [onboarding guide]({SOURCE}) before requesting access.", "example/model")
        grounded = self.agent.knowledge_reply(reply, policy=policy, locale="en", local_sources={SOURCE})
        self.assertEqual((grounded.kind, grounded.text, grounded.sources),
                         ("answer", "Read the onboarding guide before requesting access.", ()))
        unverified = self.agent.knowledge_reply(reply, policy=policy, local_sources={"https://docs.example.com/other"})
        self.assertEqual(unverified.kind, "clarification")

    def test_live_answer_requires_matching_connector(self):
        reply = PromptAnswer(
            f"ANSWER\nThe service is available. [System status]({SOURCE})",
            "example/model", frozenset({("live", "status-system", *supplemental_key(SOURCE))}),
        )
        policy = AgentPolicy()
        self.assertEqual(self.agent.knowledge_reply(reply, policy=policy, live_connector="status-system").kind, "answer")
        self.assertNotEqual(self.agent.knowledge_reply(reply, policy=policy, live_connector="other").kind, "answer")

    def test_sensitive_answer_is_refused_even_with_verified_source(self):
        policy = AgentPolicy(refusal_message="Data tersebut bersifat pribadi.")
        answer = self.agent.knowledge_reply(
            PromptAnswer(f"ANSWER\nThe email is employee@example.com. [Source]({SOURCE})", "example/model"),
            policy=policy, local_sources={SOURCE},
        )
        self.assertEqual(answer.text, policy.refusal("id"))
        self.assertEqual(answer.sources, ())

    def test_empty_knowledge_escalates_in_selected_language(self):
        answer = self.agent.knowledge_reply(
            PromptAnswer("UNVERIFIED", "example/model"),
            policy=AgentPolicy(escalation_team="Operations"), locale="en",
        )
        self.assertIn("Please contact Operations.", answer.text)

    def test_reply_languages_are_accepted_by_policy_and_classifier(self):
        for code, name in LANGUAGE_NAMES.items():
            with self.subTest(language=code):
                self.assertIn(f"Write in {name}", policy_system("product-knowledge", AgentPolicy(language=code), ""))
                self.assertEqual(SCOPE_OUTPUT.fullmatch(f"CLARIFY {code}")[2], code)
                result = self.agent.knowledge_reply(PromptAnswer("UNVERIFIED", "example/model"), locale=code)
                self.assertEqual(result.text, reply_text(code, "unknown"))

    def test_clarification_accepts_a_full_width_question_mark(self):
        question = "你指的是哪项服务？"
        output = self.agent.knowledge_reply(PromptAnswer(f"CLARIFY\n{question}", "example/model"), locale="zh-CN")
        self.assertEqual((output.kind, output.text, output.model), ("clarification", question, "example/model"))

    def test_policy_applies_scope_and_keeps_privacy_priority(self):
        policy = AgentPolicy(scope="Billing policy", prohibited_topics="Compensation")
        prompt = policy_system("scope-classifier", policy, "")
        self.assertIn("Billing policy", prompt)
        self.assertIn("Compensation", prompt)
        self.assertLess(prompt.index("privacy and security"), prompt.index("Billing policy"))

    def test_chunking_preserves_section_overlap(self):
        chunks = chunk_text(" ".join(f"word{i}" for i in range(85)))
        self.assertGreater(len(chunks), 1)
        self.assertIn("word52", chunks[0])
        self.assertTrue(chunks[1].startswith("word52"))
