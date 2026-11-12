"""Wall-clock deadline for OpenAI HTTP requests (KOENIG fork, E3 2026-11-12).

httpx timeouts are per operation: a provider that trickles keep-alive bytes
(SSE comment lines) without events resets the READ timeout on every byte, so
``timeout=min(llm_openai.timeout, remaining)`` alone does not bound a request
(intranettest run 3179 held its worker 47 min). :class:`DeadlineTransport`
wraps the real transport and checks the caller's absolute deadline
(``llm_request_deadline``, monotonic seconds) before the request and on every
body chunk; past it the body iteration raises
:class:`LLMDeadlineStreamTimeout` — an ``httpx.ReadTimeout`` (so httpx and the
OpenAI SDK treat it as a timeout) that is also an ``LLMDeadlineExceeded`` (so
the assistant retry loop and callers treat it as terminal).

A fully silent stall is still ended by the (capped) read timeout; this adds
the bound for streams that keep sending bytes.
"""

import httpx

from odoo.addons.llm.tools import deadline as deadline_tools
from odoo.addons.llm.tools.deadline import LLMDeadlineExceeded


class LLMDeadlineStreamTimeout(httpx.ReadTimeout, LLMDeadlineExceeded):
    """The request deadline passed while the response was still arriving."""


class _DeadlineByteStream(httpx.SyncByteStream):
    def __init__(self, stream, deadline, request):
        self._stream = stream
        self._deadline = deadline
        self._request = request

    def __iter__(self):
        for chunk in self._stream:
            if deadline_tools._now() >= self._deadline:
                raise LLMDeadlineStreamTimeout(
                    "LLM response still arriving at the request deadline",
                    request=self._request,
                )
            yield chunk

    def close(self):
        self._stream.close()


class DeadlineTransport(httpx.BaseTransport):
    """Wraps ``inner`` and enforces the absolute monotonic ``deadline``."""

    def __init__(self, inner, deadline, close_inner=True):
        self._inner = inner
        self._deadline = deadline
        # False when ``inner`` is the provider's shared pooled transport:
        # closing one per-call client must not close the shared pool.
        self._close_inner = close_inner

    def handle_request(self, request):
        if deadline_tools._now() >= self._deadline:
            raise LLMDeadlineStreamTimeout(
                "LLM request not sent: the request deadline passed", request=request
            )
        response = self._inner.handle_request(request)
        response.stream = _DeadlineByteStream(response.stream, self._deadline, request)
        return response

    def close(self):
        if self._close_inner:
            self._inner.close()
