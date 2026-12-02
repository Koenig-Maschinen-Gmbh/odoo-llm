"""Context key ``llm_max_retries`` (König provider failover, P0 2026-12-02).

The König failover layer (``koenig_ai_core``) calls a primary model with
``llm_max_retries=0`` when a failover target exists: the failover is the
retry, so a dead endpoint must not cost (retries + 1) x timeout first.
``openai_get_client`` honours the key; combined with a request deadline the
lower value wins. Without the key the ``llm_openai.max_retries`` setting
applies unchanged.
"""

from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

from odoo.addons.llm.tools.deadline import LLM_REQUEST_DEADLINE_KEY


@tagged("post_install", "-at_install")
class TestOpenAIMaxRetriesContext(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.provider = (
            cls.env["llm.provider"]
            .sudo()
            .create(
                {
                    "name": "Retries OpenAI Provider",
                    "service": "openai",
                    "api_base": "https://retries.example.invalid/v1",
                    "api_key": "sk-test-key",
                }
            )
        )
        icp = cls.env["ir.config_parameter"].sudo()
        icp.set_param("llm_openai.timeout", 120)
        icp.set_param("llm_openai.max_retries", 2)

    def _client(self, now=1000.0, **ctx):
        with patch("odoo.addons.llm.tools.deadline._now", return_value=now):
            return self.provider.with_context(**ctx).openai_get_client()

    def test_without_key_uses_setting(self):
        self.assertEqual(self._client().max_retries, 2)

    def test_key_zero_disables_sdk_retries(self):
        client = self._client(llm_max_retries=0)
        self.assertEqual(client.max_retries, 0)
        self.assertEqual(client.timeout, 120.0, "the per-request timeout is unchanged")

    def test_key_never_raises_above_setting(self):
        self.assertEqual(self._client(llm_max_retries=5).max_retries, 2)

    def test_key_combined_with_deadline_takes_the_lower(self):
        # 1000 s left / 120 s timeout -> the deadline rule alone would allow 2.
        client = self._client(
            now=1000.0, llm_max_retries=0, **{LLM_REQUEST_DEADLINE_KEY: 2000.0}
        )
        self.assertEqual(client.max_retries, 0)
        # 250 s left -> deadline rule allows floor(250/120)-1 = 1; key 1 keeps 1.
        client = self._client(
            now=1000.0, llm_max_retries=1, **{LLM_REQUEST_DEADLINE_KEY: 1250.0}
        )
        self.assertEqual(client.max_retries, 1)

    def test_deadline_lower_than_key_wins(self):
        # 200 s left / 120 s timeout -> the deadline rule allows 0; key 1 must not raise it.
        client = self._client(
            now=1000.0, llm_max_retries=1, **{LLM_REQUEST_DEADLINE_KEY: 1200.0}
        )
        self.assertEqual(client.max_retries, 0)

    def test_key_false_or_garbage_is_ignored(self):
        self.assertEqual(self._client(llm_max_retries=False).max_retries, 2)
        self.assertEqual(self._client(llm_max_retries="x").max_retries, 2)

    def test_key_reaches_the_dispatched_client(self):
        # The real chat/embedding path goes through provider.client -> _dispatch("get_client").
        with patch("odoo.addons.llm.tools.deadline._now", return_value=1000.0):
            self.assertEqual(
                self.provider.with_context(llm_max_retries=0).client.max_retries, 0
            )
