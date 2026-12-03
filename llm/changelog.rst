18.0.1.10.2 (2026-12-03)
~~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][FIX] Installing ``llm`` on a database with existing mail no longer
  recomputes ``mail.message.llm_role`` for every message: ``_auto_init``
  creates the ``llm_role`` and ``is_error`` columns in SQL before the ORM
  (OCB ``hr_expense`` pattern). Existing messages cannot carry an LLM role
  (the LLM subtypes are created by this module), so NULL is correct. Origin:
  the install ran out of memory on a production clone (6.58 M messages,
  ``flush_all`` → ``_compute_llm_role`` → MemoryError, 2026-12-03); with the
  fix ``llm`` installs there in about 11 s.

18.0.1.10.1 (2026-11-13)
~~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][ADD] German translation: ``i18n/de.po`` + POT (123 entries), König
  translation pipeline (termbase, placeholder guards, oca-checks-po /
  msgfmt -c / 0 untranslated), reviewed by hand; terms as in the
  ``llm_thread`` / ``llm_knowledge`` German translation (Tool, Thread, Einbettung).

18.0.1.10.0 (2026-11-12)
~~~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][ADD] ``llm.tools.deadline``: caller-supplied request deadline —
  context key ``llm_request_deadline`` (absolute ``time.monotonic()``
  seconds), ``LLMDeadlineExceeded``, ``deadline_remaining`` /
  ``check_deadline``. Without the key nothing changes. Origin:
  intranettest run #3026 stayed "running" 15 min past its master timeout
  on a stalled stream (bound was timeout × SDK retries × assistant
  retries ≈ 18 min).

18.0.1.9.0 (2026-07-31)
~~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][ADD] Telemetry seam for ``simple_completion``: per-thread
  ``_completion_usage`` stash + ``_stash_completion_usage`` /
  ``_pop_completion_usage`` on ``llm.provider`` (byte-parallel to the
  ``_embedding_usage`` precedent). Providers that report token usage in
  their response can stash it at the text-only return boundary so opt-in
  callers (e.g. koenig_ai_translation) account exact tokens/cost instead
  of estimating. No signature changes; ``simple_completion`` clears the
  stash on entry so stale values can't leak across calls.

18.0.1.8.3 (2026-07-21)
~~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][IMP] EFF-01 P1-2: ``simple_completion`` on both
  ``llm.provider`` and ``llm.model`` now forwards ``**kwargs`` (e.g.
  ``reasoning_effort``, ``max_tokens``) through ``_dispatch`` to the
  provider's implementation. ``_dispatch`` already forwards ``**kwargs``
  via ``getattr(record, service_method)(*args, **kwargs)``.

18.0.1.8.2 (2026-07-20)
~~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][IMP] App drawer order: root menu sequence 100 -> 5 so
  'Koenig Intelligence' is the second app, right after Discuss
  (sequence 5 tie broken by lower menu id) and ahead of Messages (6).

18.0.1.8.1 (2026-07-16)
~~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][IMP] Menu restructure: menus consolidated under 'König Intelligence'
  (was 'LLM'). Items re-parented and re-sequenced for clarity.

18.0.1.8.0 (2026-07-09)
~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][ADD] ``simple_completion()`` method on ``llm.provider`` —
  dispatches to the provider's implementation via the standard
  ``_dispatch`` pattern. Used for lightweight one-shot LLM calls
  (title generation, etc.) without mail.message overhead.
* [KOENIG][ADD] ``simple_completion()`` proxy on ``llm.model`` —
  delegates to the provider with ``model=self``.

18.0.1.7.3 (2026-06-26)
~~~~~~~~~~~~~~~~~~~~~~~

* [KOENIG][ADD] Per-thread embedding token-usage stash on ``llm.provider``
  (``_stash_embedding_usage`` / ``_pop_embedding_usage``; ``embedding()`` clears
  it before dispatch). Lets provider impls report the API's real token count so
  the koenig cost gate accounts embeddings exactly instead of estimating.

18.0.1.7.0 (2026-01-17)
~~~~~~~~~~~~~~~~~~~~~~~

* [ADD] Multimodal file support for images, PDFs, and text files
* [ADD] New is_error field for excluding error messages from LLM context
* [ADD] New _get_attachments_by_mimetype() base method for DRY attachment handling
* [ADD] New _get_unsupported_attachments() for file compatibility validation
* [ADD] AUDIO/VIDEO/OFFICE_MIMETYPES constants for file type detection
* [IMP] Refactored _get_image/pdf/text/audio_attachments() to use base method

18.0.1.6.0 (2026-01-07)
~~~~~~~~~~~~~~~~~~~~~~~

* [IMP] LLM Manager role now auto-implied for admin users (base.group_system)
* [IMP] Removed manual user assignment in favor of group implication

18.0.1.5.0 (2025-11-28)
~~~~~~~~~~~~~~~~~~~~~~~

* [ADD] Added _extract_content_text() helper for extracting text from message content (handles both string and OpenAI list formats)
* [ADD] Added _dispatch("normalize_prepend_messages") call in chat() for provider-specific message normalization
* [IMP] Improved dispatch pattern consistency for prepend_messages handling

18.0.1.4.1 (2025-11-17)
~~~~~~~~~~~~~~~~~~~~~~~

* [FIX] Fixed wizard_id not being set on llm.fetch.models.line records
* [IMP] Refactored model fetching: moved logic from wizard default_get() to provider action_fetch_models()
* [IMP] Moved _determine_model_use() from wizard to provider for better extensibility
* [REM] Removed wizard write() override workaround
* [ADD] Comprehensive docstrings with extension pattern examples
* [ADD] Documented standard capability names and priority order

18.0.1.4.0 (2025-10-23)
~~~~~~~~~~~~~~~~~~~~~~~

* [MIGRATION] Migrated to Odoo 18.0
* [IMP] Updated views and manifest for compatibility

16.0.1.3.0
~~~~~~~~~~

* [BREAKING] Moved message subtypes to base module
* [ADD] Added required `llm_role` field computation with automatic migration
* [IMP] Enhanced provider dispatch mechanism
* [MIGRATION] Automatic computation of `llm_role` for existing messages
* [MIGRATION] Database migration creates indexes for performance

16.0.1.1.0 (2025-03-06)
~~~~~~~~~~~~~~~~~~~~~~~

* [ADD] Tool support framework in base LLM models
* [IMP] Enhanced provider interface to support tool execution
* [IMP] Updated model handling for function calling capabilities

16.0.1.0.0 (2025-01-02)
~~~~~~~~~~~~~~~~~~~~~~~

* [INIT] Initial release
