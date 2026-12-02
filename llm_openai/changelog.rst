18.0.1.12.0 (2026-12-02)
~~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][ADD] Context key ``llm_max_retries`` lowers the SDK retries of
  ``openai_get_client`` (never raises them; combined with the request
  deadline rule the lower value wins). Used by ``koenig_ai_core``'s provider
  failover: a primary model with a failover target runs with 0 SDK retries —
  the failover is the retry. Test ``tests/test_max_retries_context.py``.
  A boolean or non-numeric value is ignored with a warning; a test asserts
  that the client the dispatcher builds carries the lowered retries.
* Quality review (9-pass): 2026-12-02 10b22ca0 PASS ses_dc9d6f4a1ffecoq9a15zdsNYoP
  (adjudication: koenig_ai_core ``docs_dev/plans/PLAN_2026-12-02_provider-failover.md`` §8).

18.0.1.11.1 (2026-11-13)
~~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][ADD] German translation: ``i18n/de.po`` + POT (10 entries), König
  translation pipeline (termbase, placeholder guards, oca-checks-po /
  msgfmt -c / 0 untranslated), reviewed by hand; terms as in the
  ``llm_thread`` / ``llm_knowledge`` German translation (Tool, Thread, Einbettung).

18.0.1.11.0 (2026-11-12)
~~~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][PERF] **One pooled HTTP client per credentials** — ``openai_get_client``
  built a new ``OpenAI`` client (SSL context + TLS handshake) on every call:
  median 160-166 ms vs 93 ms with a reused client for one embedding call
  (probe 2026-11-12, 10 calls each). Clients now come from
  ``_openai_shared_client`` (per process, API key and base URL; bounded
  cache) and get their timeout/retries through ``with_options``; the
  deadline path wraps the shared transport (``DeadlineTransport(...,
  close_inner=False)`` so closing a per-call client keeps the pool open).
  Tests in ``tests/test_request_deadline.py``.

18.0.1.10.0 (2026-11-12)
~~~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][FIX] **Wall-clock bound for a trickling stream** — httpx
  timeouts are per operation, so a provider that keeps sending keep-alive
  bytes (SSE comments) without events reset the read timeout forever
  (intranettest run 3179 held its worker 47 min). With
  ``llm_request_deadline`` the client's transport is wrapped in
  ``DeadlineTransport`` (``models/deadline_transport.py``): checked before
  the request and on every body chunk, past the deadline it raises
  ``LLMDeadlineStreamTimeout`` (an ``httpx.ReadTimeout`` and an
  ``LLMDeadlineExceeded``). Test ``TestOpenAIStreamWallClock`` on a real
  local socket: the gap (0.5 s read timeout, 2 s trickle completes) and the
  bound (ends < 1.2 s at a 0.6 s deadline).
  Limitation: proxies from the environment (``HTTP(S)_PROXY``) mount
  httpx's own proxy transports, which are not wrapped — with a proxy env
  the wall-clock bound does not apply (odoo18 on intranettest has none,
  checked 2026-11-12).

18.0.1.9.0 (2026-11-12)
~~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][IMP] ``openai_get_client`` is deadline-aware: with
  ``llm_request_deadline`` in the context the request timeout is
  ``min(llm_openai.timeout, remaining)`` and the SDK retries are lowered
  to ``floor(remaining / timeout) - 1`` (never above
  ``llm_openai.max_retries``); an expired deadline raises
  ``LLMDeadlineExceeded`` before any request. Test
  ``test_request_deadline`` (incl. a stalled ``httpx.MockTransport``:
  exactly ``max_retries + 1`` attempts).

18.0.1.8.0 (2026-11-12)
~~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][IMP] ``_openai_extract_usage`` keeps prompt-cache usage:
  ``prompt_tokens_details.cached_tokens`` → ``cached_tokens`` and a
  non-zero ``created_cache_tokens`` (Scaleway DeepSeek) →
  ``cache_write_tokens``; null details keep the previous dict.
  Consumed by koenig_ai_core (trace ``usage_cached_input``).
  Test ``test_usage_cached_tokens``.

18.0.1.7.1 (2026-07-31)
~~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][IMP] ``openai_simple_completion`` now stashes the response's
  token usage via ``_stash_completion_usage(result.get("usage"))`` before
  returning the plain content (llm 18.0.1.9.0 seam). None-safe: the key
  is absent when the provider omits usage → callers fall back to
  estimation. No behavior change for existing callers (the stash is only
  read via the opt-in ``_pop_completion_usage``).

18.0.1.7.0 (2026-07-23)
~~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][ADD] EFF-03a effort-rejection hardening: when the provider
  answers HTTP 400 complaining about the reasoning/effort parameter
  (e.g. gpt-oss-120b on Scaleway rejects ``reasoning_effort="none"``),
  ``openai_chat`` and ``openai_simple_completion`` retry the call
  EXACTLY ONCE with the effort params stripped (native
  ``reasoning_effort`` and OpenRouter's ``extra_body.reasoning`` alike),
  logging a warning. A second rejection propagates — no param-strip
  loop.

18.0.1.6.3 (2026-07-22)
~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][ADD] TEL-04 degenerate-stream harness (test-only):
  ``TestOpenAIDegenerateStreamMatrix`` — provider-boundary fakes for
  healthy, reasoning-only, empty, usage, mid-stream-error, and
  tool-chunks-with-bad-finish stream shapes. A degenerate provider stream
  can never go silently green at this layer again.

18.0.1.6.2 (2026-07-22)
~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][FIX] ``openai_format_message`` silently dropped
  ``llm_role="system"`` messages (``return None`` fallthrough). The koenig
  capability-gap bridge posts media_describe results as system messages —
  the master model never received the injected context and answered as if
  no image was attached. New ``_openai_format_llm_system_message`` helper
  serializes them as attributed user messages (mid-conversation "system"
  roles are not portable across providers). Found during the 2026-07-21/22
  hardening run.

18.0.1.6.1 (2026-07-21)
~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][IMP] EFF-01 P1-1: native ``reasoning_effort`` parameter for
  Scaleway/IONOS (top-level) vs OpenRouter unified ``reasoning`` dict
  (``extra_body``). Verified live: the OpenRouter format is silently
  IGNORED by Scaleway (RESEARCH_2026-07-20 §1.1 — false-confidence trap).
  New helper ``_apply_reasoning_effort(params, model, effort)`` branches
  by ``api_base``.
* [KOENIG][IMP] EFF-01 P1-1: per-call ``reasoning_effort`` kwarg in
  ``openai_chat`` (D2 precedence: per-call > model field > no param).
  Empty effort = provider default (byte-for-byte current behavior).
* [KOENIG][IMP] EFF-01 P1-1: ``openai_simple_completion`` now accepts
  ``reasoning_effort`` and ``max_tokens`` kwargs, forwarded to the API
  call. Title call at ``effort=none`` + ``max_tokens=50`` cuts generation
  from 8–55 s to ~0.4 s.

18.0.1.6.0 (2026-07-20)
~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][ADD] TEL-01: gated ``stream_options.include_usage`` in
  ``openai_chat`` — only when the model's ``koenig_supports_stream_usage``
  flag is True (default False; enable per model after a live probe).
  Providers that support it emit a terminal usage-only chunk (choices
  empty, ``chunk.usage`` present) with real token counts.
* [KOENIG][ADD] TEL-01: terminal metadata chunks in
  ``_openai_process_streaming_response`` — yields ``{'usage': {...}}`` on
  the terminal usage-only chunk and ``{'finish_reason': str}`` at both
  normal stream end AND after a terminal error yield. Existing yield
  shapes (content, reasoning, tool_calls, error) are unchanged. The
  consumer (``_handle_streaming_response``) reads these to record real
  token counts + finish reason on the LLM trace.

18.0.1.5.0 (2026-07-09)
~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][ADD] ``openai_simple_completion()`` — simple text completion
  using raw OpenAI client (no mail.message formatting). Bypasses the
  mail.message pipeline entirely for lightweight one-shot calls like
  title generation.

18.0.1.4.10 (2026-07-07)
~~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][FIX] Sanitize harmony-format channel tokens leaked into tool-call
  names by gpt-oss models (e.g. ``odoo_model_inspector<|channel|>commentary``).
  The mangled name failed the downstream tool lookup ("Tool '...' not found
  in thread") and the conversation silently stalled without a user-visible
  error. Applied in both the non-streaming and streaming tool-call assembly
  paths (``_sanitize_tool_name``).

18.0.1.4.9 (2026-07-03)
~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][ADD] ``_openai_process_non_streaming_response`` now surfaces the
  ``reasoning`` field from the API response. Both IONOS and Scaleway return
  reasoning content in a JSON field called ``reasoning`` (NOT
  ``reasoning_content`` as the Scaleway docs claim — documentation error
  verified via raw curl 2026-07-03). The ``openai`` Python library parses it
  as a dynamic attribute (``getattr(message, "reasoning", None)``). The
  provider now exposes it as ``result["reasoning_content"]`` for downstream
  consumers. Previously, reasoning tokens were generated and billed but
  dropped before reaching Odoo.
* [KOENIG][ADD] ``_openai_process_streaming_response`` now yields
  ``{"reasoning": delta.reasoning}`` chunks. Both providers send reasoning
  as ``delta.reasoning`` (separate from ``delta.content``) in streaming mode.
* [KOENIG][FIX] Non-streaming response validity check now accepts
  reasoning-only responses (``"reasoning_content" in result``) — some models
  (e.g. gpt-oss-120b without explicit ``reasoning_effort``) return
  ``content=None`` with reasoning in the ``reasoning`` field.

18.0.1.4.8 (2026-06-26)
~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][ADD] ``openai_embedding`` stashes the API's real token ``usage`` via
  ``_stash_embedding_usage`` so the koenig cost gate can account embeddings
  exactly (= the count IONOS/OpenAI bills) instead of estimating chars/4.

18.0.1.4.7 (2026-06-26)
~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][FIX] ``openai_embedding`` replaces empty/whitespace-only inputs with a
  single space. IONOS rejects an empty string in the ``input`` array with HTTP 400
  "input cannot be empty" (OpenAI/OpenRouter tolerated it), failing the WHOLE batch
  and blocking embedding of any document with a blank chunk (empty wiki pages,
  whitespace-only chatter). The substitution keeps results aligned 1:1 with inputs.

18.0.1.4.6 (2026-06-26)
~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][FIX] ``openai_embedding`` now forces ``encoding_format="float"``. The
  OpenAI Python SDK defaults to requesting ``base64``-encoded embeddings; the IONOS
  AI Model Hub gateway cannot serve that and returns HTTP 500 "cannot unmarshal
  string into Go struct field Embedding.data.embedding of type []float32" (verified
  live 2026-06-26 for ``BAAI/bge-m3`` and ``Qwen/Qwen3-VL-Embedding-8B``). Asking
  for plain floats is correct for OpenAI too. Required for the IONOS embedding
  cutover.

18.0.1.4.5 (2026-06-11)
~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][ADD] ``reasoning_effort`` field on ``llm.model``, wired into
  ``openai_chat`` via OpenRouter's unified ``reasoning`` parameter. Set ``none`` to
  disable a reasoning model's internal thinking for ~2x lower latency on RAG /
  tool-using chat (measured: deepseek-v4-pro 4.8s -> 2.5s for a definition answer)
  where extended reasoning does not reliably improve quality. Empty = provider
  default; harmless for non-reasoning models.

18.0.1.4.4 (2026-06-11)
~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][ADD] ``openai_chat`` honours an ``append_messages`` kwarg — pre-formatted
  message dicts placed AFTER the conversation history (mirrors ``prepend_messages``,
  which goes before). Used by ``llm_assistant`` to append a transient "answer now,
  don't call more tools" nudge when the agentic loop hits its cap, without
  persisting it to the thread.

18.0.1.4.3 (2026-06-07)
~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][ADD] ``openai_rerank`` — rerank documents against a query via an
  OpenAI-compatible ``/rerank`` endpoint (Cohere/Jina/IONOS-style), POSTed
  through the SDK's HTTP client. Returns ``[{index, relevance_score}]``. Used
  by ``koenig.ai.reranker`` for the production cross-encoder backend.

18.0.1.4.2 (2026-06-07)
~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][ADD] Non-streaming chat responses now include a normalised ``usage``
  block (``prompt_tokens``/``completion_tokens``/``total_tokens``) via the new
  ``_openai_extract_usage`` helper, so callers can persist token/cost telemetry
  (koenig_ai_core). Guarded — providers that omit usage simply yield no block.

18.0.1.4.1 (2026-06-05)
~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][IMP] openai_get_client now sets an explicit request timeout
  (``llm_openai.timeout``, default 60s) and ``max_retries``
  (``llm_openai.max_retries``, default 3) so a hung embedding/chat request
  fails fast and retries instead of stalling bulk jobs.

18.0.1.4.0 (2026-01-17)
~~~~~~~~~~~~~~~~~~~~~~~

* [ADD] Multimodal file support for images, PDFs, and text files
* [IMP] Refactored to use base module's _prepare_multimodal_attachments() method
* [IMP] Removed duplicate attachment handling code

18.0.1.3.0 (2026-01-07)
~~~~~~~~~~~~~~~~~~~~~~~

* [REM] Removed provider and model data files - users now create providers manually
* [IMP] Provider/model data is now user-owned and survives module uninstall

18.0.1.2.0 (2025-11-28)
~~~~~~~~~~~~~~~~~~~~~~~

* [ADD] Added openai_normalize_prepend_messages() for dispatch pattern compliance
* [IMP] Changed openai_chat to use generic format_messages() and format_tools() dispatch methods
* [IMP] Improved consistency with base provider dispatch pattern

18.0.1.1.4 (2025-11-17)
~~~~~~~~~~~~~~~~~~~~~~~

* [FIX] Updated batch job processing to use provider's _determine_model_use() method instead of wizard

18.0.1.1.3 (2025-10-23)
~~~~~~~~~~~~~~~~~~~~~~~

* [MIGRATION] Migrated to Odoo 18.0

16.0.1.1.3 (2025-05-13)
~~~~~~~~~~~~~~~~~~~~~~~

* [FIX] Fine tuning support

16.0.1.1.2 (2025-04-08)
~~~~~~~~~~~~~~~~~~~~~~~

* [IMP] Added workaround for Gemini API compatibility (generates placeholder `tool_call_id` if missing)
* [IMP] Modified message formatting to conditionally include `content` key for Gemini compatibility
* [FIX] Fixed errors when using Gemini API due to missing `tool_call_id`

16.0.1.1.1 (2025-04-03)
~~~~~~~~~~~~~~~~~~~~~~~

* [FIX] Added default model for OpenAI, will work when user adds API key

16.0.1.1.0 (2025-03-06)
~~~~~~~~~~~~~~~~~~~~~~~

* [ADD] Tool support for OpenAI models - Implemented function calling capabilities
* [IMP] Enhanced message handling for tool execution
* [IMP] Added support for processing tool results in chat context

16.0.1.0.0 (2025-01-02)
~~~~~~~~~~~~~~~~~~~~~~~

* [INIT] Initial release of the module
