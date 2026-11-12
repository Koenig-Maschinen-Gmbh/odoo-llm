"""Caller-supplied request deadline for LLM calls (KOENIG fork, 2026-11-12).

A caller that must finish by a fixed time (e.g. an orchestrator's master
deadline) puts an ABSOLUTE deadline in ``time.monotonic()`` seconds into the
context key :data:`LLM_REQUEST_DEADLINE_KEY`. Transports cap their
per-request timeout and retries at the remaining time
(``llm_openai.openai_get_client``) and the assistant retry loop
(``llm_assistant._generate_assistant_response``) never starts an attempt,
backoff sleep or fallback hop the deadline no longer allows; both raise
:class:`LLMDeadlineExceeded`. Without the key nothing changes.

Monotonic seconds are process-local: set the deadline in the same worker
process that runs the request (``time.monotonic() + budget``).
"""

import logging
import time

_logger = logging.getLogger(__name__)

LLM_REQUEST_DEADLINE_KEY = "llm_request_deadline"


class LLMDeadlineExceeded(Exception):
    """The caller's request deadline (``llm_request_deadline``) has passed.

    Terminal: never retried, never hops to a fallback model; classified as a
    timeout for telemetry and the user-facing message. The provider error
    that consumed the time, if any, is chained as ``__cause__``."""


def _now():
    """Monotonic clock (separate function so tests can patch it alone)."""
    return time.monotonic()


def deadline_remaining(env):
    """Seconds left before the context deadline, or ``None`` without one.

    A non-numeric context value is logged and ignored (``None``) rather than
    breaking the call: the key is an optional bound, never a requirement."""
    deadline = env.context.get(LLM_REQUEST_DEADLINE_KEY)
    if deadline is None or isinstance(deadline, bool):
        return None
    try:
        return float(deadline) - _now()
    except (TypeError, ValueError):
        _logger.warning(
            "Ignoring non-numeric %s=%r", LLM_REQUEST_DEADLINE_KEY, deadline
        )
        return None


def check_deadline(env, what="LLM request", cause=None):
    """Raise :class:`LLMDeadlineExceeded` when the deadline has passed;
    return the remaining seconds (``None`` without a deadline)."""
    remaining = deadline_remaining(env)
    if remaining is not None and remaining <= 0:
        raise LLMDeadlineExceeded(
            f"{what} not started: the request deadline passed {-remaining:.1f} s ago"
        ) from cause
    return remaining
