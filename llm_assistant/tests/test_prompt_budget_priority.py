"""Token budget keeps the turn-specific context (2026-11-12, lead finding).

In the full AI install the user's memory block was silently dropped: the
fragments of a fresh user with 20 memories sum to ≈ 32.7k chars, above the
old default cap (8000 tokens × 4 = 32,000 chars), and ``_apply_token_budget``
dropped the droppable fragment with the HIGHEST sequence first — memory (70),
the record anchor (80) and the conversation summary (90) went before the
generic hints (skill discovery, domain knowledge, partner domain). Now
(a) the default cap is 12000 tokens (48k chars) and (b) the generic droppable
fragments go first; the turn-specific ones (``summary``, ``anchor``,
``memory``) are dropped only when the generic ones are not enough.
"""

from odoo.tests import TransactionCase, tagged

from odoo.addons.llm_assistant.models.llm_thread import SystemPromptFragment

# Measured on test_aiall (fresh user, 20 memories), chars per fragment.
MEASURED = [
    (10, "guardrails", 2661, False),
    (20, "brief", 4534, False),
    (25, "skill_discovery", 2628, True),
    (30, "persona", 9596, False),
    (35, "response_style", 338, False),
    (40, "domain_knowledge", 5664, True),
    (55, "partner_domain", 2173, True),
    (60, "partner_tools", 1260, True),
    (70, "memory", 3859, True),
]


def _fragments(spec):
    return [
        SystemPromptFragment(
            sequence=seq, role="system", content="x" * size, droppable=drop, source=src
        )
        for seq, src, size, drop in spec
    ]


@tagged("post_install", "-at_install")
class TestPromptBudgetPriority(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        provider = (
            cls.env["llm.provider"]
            .sudo()
            .create(
                {
                    "name": "Budget Priority Provider",
                    "service": "openai",
                    "api_base": "https://test.example.com/v1",
                    "api_key": "sk-test-key",
                }
            )
        )
        model = (
            cls.env["llm.model"]
            .sudo()
            .create(
                {
                    "name": "budget-priority-model",
                    "provider_id": provider.id,
                    "model_use": "chat",
                }
            )
        )
        cls.thread = (
            cls.env["llm.thread"]
            .sudo()
            .create(
                {
                    "name": "Budget priority thread",
                    "provider_id": provider.id,
                    "model_id": model.id,
                }
            )
        )
        cls.ICP = cls.env["ir.config_parameter"].sudo()

    def _sources(self, fragments):
        return [f.source for f in self.thread._apply_token_budget(fragments)]

    def test_default_cap_keeps_the_measured_prompt_whole(self):
        self.ICP.set_param("llm_assistant.prompt_token_budget", False)
        self.assertEqual(
            self._sources(_fragments(MEASURED)), [s for _q, s, _n, _d in MEASURED]
        )

    def test_generic_fragments_go_before_memory(self):
        # Old cap (32,000 chars): 713 chars over → the highest-sequence generic
        # fragment (partner tools, 1260) goes, the user's memory stays.
        self.ICP.set_param("llm_assistant.prompt_token_budget", "8000")
        kept = self._sources(_fragments(MEASURED))
        self.assertIn("memory", kept)
        self.assertNotIn(
            "partner_tools", kept, "highest-sequence GENERIC fragment goes first"
        )
        self.assertIn("partner_domain", kept)
        self.assertIn("domain_knowledge", kept)
        self.assertIn("skill_discovery", kept)

    def test_turn_context_order_when_generics_are_not_enough(self):
        spec = MEASURED + [(80, "anchor", 1500, True), (90, "summary", 2000, True)]
        # Total 36,213 chars, non-droppable 17,129; cap 5300 tokens = 21,200
        # chars → all generic hints go (24,488), then the summary (22,488),
        # then the anchor (20,988 ≤ cap); memory stays.
        self.ICP.set_param("llm_assistant.prompt_token_budget", "5300")
        kept = self._sources(_fragments(spec))
        for generic in (
            "skill_discovery",
            "domain_knowledge",
            "partner_domain",
            "partner_tools",
        ):
            self.assertNotIn(generic, kept)
        self.assertNotIn("summary", kept)
        self.assertNotIn("anchor", kept)
        self.assertIn("memory", kept)
        for fixed in ("guardrails", "brief", "persona", "response_style"):
            self.assertIn(fixed, kept, "non-droppable fragments are never dropped")

    def test_prompt_order_is_preserved(self):
        self.ICP.set_param("llm_assistant.prompt_token_budget", "8000")
        kept = self.thread._apply_token_budget(_fragments(MEASURED))
        self.assertEqual([f.sequence for f in kept], sorted(f.sequence for f in kept))
