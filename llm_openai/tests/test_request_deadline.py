"""Deadline-aware OpenAI client (E2, never-silent work 2026-11-12).

With the context key ``llm_request_deadline`` (absolute ``time.monotonic()``
seconds) ``openai_get_client`` caps the per-request timeout at the remaining
time and lowers the SDK retries so that all attempts fit; an expired deadline
raises ``LLMDeadlineExceeded`` before any request. Without the key the client
keeps the ``llm_openai.timeout`` / ``llm_openai.max_retries`` settings.
"""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import httpx
from openai import APITimeoutError

from odoo.tests import TransactionCase, tagged

from odoo.addons.llm.tools.deadline import (
    LLM_REQUEST_DEADLINE_KEY,
    LLMDeadlineExceeded,
)
from odoo.addons.llm_openai.models.deadline_transport import DeadlineTransport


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

    # -- client reuse (perf ticket 2026-11-12) ------------------------------
    def test_calls_share_one_http_connection_pool(self):
        """A new OpenAI client per call cost ≈ 70 ms (client build + TLS
        handshake; probe 2026-11-12: median 160-166 ms fresh vs 93 ms
        reused). Calls of one provider now share the HTTP client, with the
        per-call timeout/retries still applied."""
        first, second = self._client(), self._client(deadline=1030.0)
        self.assertIs(first._client, self._client()._client)
        self.assertEqual((second.timeout, second.max_retries), (30.0, 0))
        self.assertIsInstance(second._client._transport, DeadlineTransport)
        self.assertIs(
            second._client._transport._inner,
            first._client._transport,
            "the deadline wrapper reuses the provider's pooled transport",
        )

    def test_closing_a_deadline_client_keeps_the_shared_pool_open(self):
        shared = self._client()._client
        self._client(deadline=1030.0)._client.close()
        self.assertFalse(shared.is_closed)
        self.assertIs(self._client()._client, shared)

    def test_other_credentials_get_their_own_client(self):
        """The cache key holds the credentials: a changed API key or base URL
        never reuses a client built with the old one."""
        before = self._client()
        self.provider.api_key = "sk-rotated-key"
        rotated = self._client()
        self.assertEqual(rotated.api_key, "sk-rotated-key")
        self.assertIsNot(rotated._client, before._client)
        self.provider.api_base = "https://other.example.invalid/v1"
        self.assertEqual(
            str(self._client().base_url), "https://other.example.invalid/v1/"
        )


class _TrickleHandler(BaseHTTPRequestHandler):
    """Chat-completions endpoint that keeps the connection alive with SSE
    comment lines (no events) for ``TRICKLE_S`` seconds, then answers."""

    TRICKLE_S = 2.0
    STEP_S = 0.1

    def do_POST(self):  # noqa: N802 — http.server API
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        end = time.monotonic() + self.TRICKLE_S
        try:
            while time.monotonic() < end:
                self.wfile.write(b": keep-alive\n\n")
                self.wfile.flush()
                time.sleep(self.STEP_S)
            chunk = {
                "id": "c1",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": "m",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "late answer"},
                        "finish_reason": "stop",
                    }
                ],
            }
            self.wfile.write(
                b"data: " + json.dumps(chunk).encode() + b"\n\ndata: [DONE]\n\n"
            )
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass  # the client closed the stream at its deadline

    def log_message(self, *args):
        pass


@tagged("post_install", "-at_install")
class TestOpenAIStreamWallClock(TransactionCase):
    """E3 (2026-11-12, lead finding on run 3228): a provider that trickles
    keep-alive bytes without SSE events resets the httpx READ timeout on every
    byte, so ``timeout=min(ICP, remaining)`` does not bound the request — the
    stalled run 3179 held its worker 47 min. With ``llm_request_deadline`` the
    client now enforces a wall-clock bound on the response body. Real socket
    (local ``http.server``), real ``httpx.HTTPTransport``."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _TrickleHandler)
        cls.server.daemon_threads = True
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.server.shutdown)
        cls.provider = (
            cls.env["llm.provider"]
            .sudo()
            .create(
                {
                    "name": "Trickle Provider",
                    "service": "openai",
                    "api_base": f"http://127.0.0.1:{cls.server.server_address[1]}/v1",
                    "api_key": "sk-test-key",
                }
            )
        )
        icp = cls.env["ir.config_parameter"].sudo()
        icp.set_param("llm_openai.timeout", 0.5)
        icp.set_param("llm_openai.max_retries", 0)

    def _stream(self, provider):
        stream = provider.openai_get_client().chat.completions.create(
            model="m", messages=[{"role": "user", "content": "hi"}], stream=True
        )
        return "".join(c.choices[0].delta.content or "" for c in stream if c.choices)

    def test_gap_read_timeout_does_not_bound_a_trickling_stream(self):
        """Characterization of the gap (no deadline): read timeout 0.5 s, the
        body takes 2 s and still completes."""
        started = time.monotonic()
        self.assertEqual(self._stream(self.provider), "late answer")
        self.assertGreaterEqual(time.monotonic() - started, _TrickleHandler.TRICKLE_S)

    def test_deadline_bounds_a_trickling_stream(self):
        started = time.monotonic()
        provider = self.provider.with_context(
            **{LLM_REQUEST_DEADLINE_KEY: started + 0.6}
        )
        with self.assertRaises(LLMDeadlineExceeded) as caught:
            self._stream(provider)
        elapsed = time.monotonic() - started
        self.assertLess(
            elapsed, 1.2, "ends at the deadline, not when the provider finally answers"
        )
        self.assertIsInstance(
            caught.exception, httpx.TimeoutException, "httpx/SDK treat it as a timeout"
        )
