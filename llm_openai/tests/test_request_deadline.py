"""Deadline-aware OpenAI client (E2, never-silent work 2026-11-12).

With the context key ``llm_request_deadline`` (absolute ``time.monotonic()``
seconds) ``openai_get_client`` caps the per-request timeout at the remaining
time and lowers the SDK retries so that all attempts fit; an expired deadline
raises ``LLMDeadlineExceeded`` before any request. Without the key the client
keeps the ``llm_openai.timeout`` / ``llm_openai.max_retries`` settings.
"""

from unittest.mock import patch

import httpx
from openai import APITimeoutError

from odoo.tests import TransactionCase, tagged

from odoo.addons.llm.tools.deadline import (
    LLM_REQUEST_DEADLINE_KEY,
    LLMDeadlineExceeded,
)


@tagged("post_install", "-at_install")
class TestOpenAIRequestDeadline(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.provider = (
            cls.env["llm.provider"]
            .sudo()
            .create(
                {
                    "name": "Deadline OpenAI Provider",
                    "service": "openai",
                    "api_base": "https://deadline.example.invalid/v1",
                    "api_key": "sk-test-key",
                }
            )
        )
        icp = cls.env["ir.config_parameter"].sudo()
        icp.set_param("llm_openai.timeout", 120)
        icp.set_param("llm_openai.max_retries", 2)

    def _client(self, deadline=None, now=1000.0):
        provider = self.provider
        if deadline is not None:
            provider = provider.with_context(**{LLM_REQUEST_DEADLINE_KEY: deadline})
        with patch("odoo.addons.llm.tools.deadline._now", return_value=now):
            return provider.openai_get_client()

    def test_without_deadline_uses_settings(self):
        client = self._client()
        self.assertEqual(client.timeout, 120.0)
        self.assertEqual(client.max_retries, 2)

    def test_short_remaining_caps_timeout_and_drops_retries(self):
        client = self._client(deadline=1030.0)
        self.assertEqual(client.timeout, 30.0)
        self.assertEqual(client.max_retries, 0)

    def test_retries_only_as_many_as_fit(self):
        client = self._client(deadline=1300.0)  # 300 s left, 120 s per attempt
        self.assertEqual(client.timeout, 120.0)
        self.assertEqual(
            client.max_retries, 1, "two attempts of 120 s fit, three do not"
        )

    def test_expired_deadline_raises_before_any_request(self):
        with self.assertRaises(LLMDeadlineExceeded):
            self._client(deadline=999.0)

    def test_sdk_sends_no_attempt_beyond_the_capped_retries(self):
        """Real SDK path: a transport that always stalls (httpx.ReadTimeout) is
        called exactly ``max_retries + 1`` times — no attempt after that."""
        attempts = []

        def handler(request):
            attempts.append(request.url.path)
            raise httpx.ReadTimeout("stalled", request=request)

        client = self._client(deadline=1030.0)
        client = client.with_options(
            http_client=httpx.Client(transport=httpx.MockTransport(handler))
        )
        with self.assertRaises(APITimeoutError):
            client.chat.completions.create(
                model="m", messages=[{"role": "user", "content": "hi"}]
            )
        self.assertEqual(len(attempts), 1)
