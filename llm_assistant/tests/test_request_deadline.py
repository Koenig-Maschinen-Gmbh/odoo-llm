"""Deadline-aware retry loop (E2, never-silent work 2026-11-12).

Origin: intranettest run #3026 — a synthesis request stalled without stream
events and stayed "running" 15 min past the master timeout, because a stalled
request is bounded only by ``llm_openai.timeout`` × (1 + SDK retries) ×
``llm_assistant.max_retries`` (≈ 18 min). A caller may now put an absolute
deadline (``time.monotonic()`` seconds) into the context key
``llm_request_deadline``; ``_generate_assistant_response`` then never starts
an attempt, a backoff sleep or a fallback hop that the deadline does not
allow, and raises ``LLMDeadlineExceeded`` (not transient, category
``timeout``). Without the key nothing changes.
"""

from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

from odoo.addons.llm.tools.deadline import (
    LLM_REQUEST_DEADLINE_KEY,
    LLMDeadlineExceeded,
)
from odoo.addons.llm_assistant.models.llm_thread import LLM_ERR_TIMEOUT


class FakeAPITimeoutError(Exception):
    """Mimics ``openai.APITimeoutError`` (transient, class name has 'Timeout')."""


@tagged("post_install", "-at_install")
class TestRequestDeadline(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.provider = (
            cls.env["llm.provider"]
            .sudo()
            .create(
                {
                    "name": "Deadline Test Provider",
                    "service": "openai",
                    "api_base": "https://test.example.com/v1",
                    "api_key": "sk-test-key",
                }
            )
        )
        Model = cls.env["llm.model"].sudo()
        cls.model = Model.create(
            {
                "name": "deadline-model",
                "provider_id": cls.provider.id,
                "model_use": "chat",
            }
        )
        cls.fallback = Model.create(
            {
                "name": "deadline-fallback",
                "provider_id": cls.provider.id,
                "model_use": "chat",
            }
        )
        cls.thread = (
            cls.env["llm.thread"]
            .sudo()
            .create(
                {
                    "name": "Deadline thread",
                    "provider_id": cls.provider.id,
                    "model_id": cls.model.id,
                }
            )
        )
        cls.thread.with_context(mail_create_nosubscribe=True).message_post(
            body="Hello", llm_role="user", author_id=cls.env.user.partner_id.id
        )
        icp = cls.env["ir.config_parameter"].sudo()
        icp.set_param("llm_assistant.max_retries", 3)
        icp.set_param("llm_assistant.backoff_base", 1.0)

    def _run(self, side_effects, *, deadline=None, clock=None, fallback=False):
        """Drive ``_generate_assistant_response`` with a mocked ``chat``.

        ``clock`` is a one-element list holding the fake monotonic time; each
        ``chat`` call advances it by the entry's ``(advance, effect)`` tuple.
        Returns ``(result, exc, calls, sleep_mock)``."""
        calls = []
        clock = clock if clock is not None else [1000.0]

        def fake_chat(self_model, **kwargs):
            advance, effect = side_effects.pop(0)
            calls.append((self_model.name, clock[0]))
            clock[0] += advance
            if isinstance(effect, BaseException):
                raise effect
            return iter([{"content": effect}])

        LLMModel = type(self.env["llm.model"])
        LLMThread = type(self.env["llm.thread"])
        thread = self.thread
        if deadline is not None:
            thread = thread.with_context(**{LLM_REQUEST_DEADLINE_KEY: deadline})
        with (
            patch.object(LLMModel, "chat", autospec=True, side_effect=fake_chat),
            patch("odoo.addons.llm.tools.deadline._now", side_effect=lambda: clock[0]),
            patch(
                "odoo.addons.llm_assistant.models.llm_thread.time.sleep"
            ) as sleep_mock,
            patch.object(
                LLMThread,
                "_get_fallback_model",
                return_value=self.fallback if fallback else self.env["llm.model"],
            ),
        ):
            gen = thread._generate_assistant_response()
            result = exc = None
            try:
                while True:
                    next(gen)
            except StopIteration as stop:
                result = stop.value
            except Exception as error:  # noqa: BLE001 — the test inspects it
                exc = error
        return result, exc, calls, sleep_mock

    def test_without_deadline_behaviour_is_unchanged(self):
        result, exc, calls, sleep_mock = self._run(
            [(200.0, FakeAPITimeoutError("read timeout")), (1.0, "ok")]
        )
        self.assertIsNone(exc)
        self.assertTrue(result)
        self.assertEqual(len(calls), 2, "the second attempt runs as before")
        sleep_mock.assert_called_once()

    def test_expired_deadline_starts_no_attempt(self):
        result, exc, calls, _sleep = self._run([(1.0, "ok")], deadline=999.0)
        self.assertIsInstance(exc, LLMDeadlineExceeded)
        self.assertEqual(calls, [], "no request may start after the deadline")

    def test_no_retry_after_the_deadline_passed_during_an_attempt(self):
        # Attempt 1 stalls 130 s and times out; the deadline (1100) is gone.
        result, exc, calls, sleep_mock = self._run(
            [(130.0, FakeAPITimeoutError("read timeout")), (1.0, "ok")],
            deadline=1100.0,
            fallback=True,
        )
        self.assertIsInstance(exc, LLMDeadlineExceeded)
        self.assertEqual(
            len(calls), 1, "neither a retry nor a fallback hop after the deadline"
        )
        sleep_mock.assert_not_called()
        self.assertIsInstance(
            exc.__cause__, FakeAPITimeoutError, "keeps the provider error as cause"
        )

    def test_backoff_that_would_cross_the_deadline_is_not_slept(self):
        # 0.5 s left after attempt 1, backoff would be 1 s.
        result, exc, calls, sleep_mock = self._run(
            [(9.5, FakeAPITimeoutError("read timeout")), (1.0, "ok")],
            deadline=1010.0,
        )
        self.assertIsInstance(exc, LLMDeadlineExceeded)
        self.assertEqual(len(calls), 1)
        sleep_mock.assert_not_called()

    def test_retry_inside_the_deadline_still_happens(self):
        result, exc, calls, sleep_mock = self._run(
            [(10.0, FakeAPITimeoutError("read timeout")), (1.0, "ok")],
            deadline=1300.0,
        )
        self.assertIsNone(exc)
        self.assertTrue(result)
        self.assertEqual(len(calls), 2)
        sleep_mock.assert_called_once_with(1.0)

    def test_deadline_error_is_terminal_timeout(self):
        exc = LLMDeadlineExceeded("deadline")
        self.assertFalse(self.thread._is_transient_llm_error(exc))
        self.assertEqual(self.thread._classify_llm_error(exc), LLM_ERR_TIMEOUT)
