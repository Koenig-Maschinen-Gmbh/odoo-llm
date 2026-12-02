18.0.1.5.15 (2026-12-02)
------------------------

* [IMP] **Re-chunk keeps vectors** (KOENIG, rag-copy-dedup). The default and
  structured chunkers delete the old chunks through
  ``_unlink_chunks_keeping_vectors`` (context ``llm_vector_gc_deferred``); stores
  that key vectors by text (pgvector) keep the vectors the new chunks reuse and
  drop the rest at commit; stores keyed by chunk id ignore the flag.

18.0.1.5.14 (2026-12-02)
------------------------

* [IMP] **Embedding run sends each text once** (KOENIG, rag-copy-dedup C2).
  ``_embed_chunk_batch`` asks the store which texts already have a vector
  (hook ``<service>_known_content_hashes``) and sends only the others, each
  once; chunks whose text has a vector count as embedded. New helper
  ``content_hash`` (md5 hex, equal to PostgreSQL ``md5(content)``).
* [IMP] ``_vector_search_aggregate``: a store that returns one hit per
  distinct text (``metadata.content_hash``) is expanded back to every chunk of
  the collection with that text, so existing callers get the same result as
  before; context ``llm_vector_distinct_texts`` returns the distinct hits.
* Quality review (9-pass): 2026-12-02 324b0877 CHANGES REQUIRED → fixed 1fac37fe ses_dc9279678ffeIb4W3hgvdDQUlV
  (adjudication: koenig_ai_attachments ``docs_dev/runs/ADJUDICATION_2026-12-02_c2-9pass.md``).
* [FIX] (9-pass 2026-12-02) The expansion reads at most ``limit`` chunks per
  text from the chunk text index (one attachment text sits on 10,456 chunks on
  intranettest). Stores and expansion are asked for ``offset + limit`` rows
  (page 2 of a vector search was always empty). Each collection searches in a
  savepoint; a store failure is reported in the degradation stash
  (``store_failed``) instead of aborting the transaction for the other
  collections. The expression index ``llm_knowledge_chunk_content_md5_idx``
  (``md5(content), resource_id``) is created here (``init``). Chunks of
  resources not embedded yet appear when their text already has a vector (same
  text). A reindex keeps vectors of texts another collection of the same model
  still uses.

18.0.1.5.13 (2026-12-01)
------------------------

* [IMP] **Embedding input limit per embedding model** (KOENIG, U47). The
  token limit of ``_embedding_max_input_bytes`` (U39) comes from the new hook
  ``_embedding_max_input_tokens``: here the system parameter
  ``llm_knowledge.embedding_max_input_tokens``, default 8,192 as before.
  An addon that knows the collection's embedding model's input limit
  overrides the hook (koenig_ai_core: the model registry's context window);
  the margin logic stays in the fork. One global limit could not serve both
  models on intranettest: Qwen/Qwen3-VL-Embedding-8B takes 32,768 tokens,
  openai/text-embedding-3-large 8,191.

  * Test ``test_limit_comes_from_the_tokens_hook``: parameter, default and
    non-number fallback of the hook; an overridden hook sets the byte limit.

18.0.1.5.12 (2026-12-01)
------------------------

* [FIX] **The collection's Chunks list opens fast — rework of the U38 fix
  of 18.0.1.5.11** (KOENIG, U38). The default order ``resource_id, sequence,
  id`` of 18.0.1.5.11 did not reach the index: the ORM orders a many2one by
  the comodel's ``_order`` (llm.resource: ``id desc``), so the query still
  joined ``llm_resource`` and sorted every chunk of the collection (14.8 s
  for "Koenig Attachments" on intranettest, 13-15 s in the browser). The
  18.0.1.5.11 test only checked the arch text, and the EXPLAIN of that
  release measured the raw column order instead of the ORM's query.

  * The list defaults to ``resource_id.id desc, sequence, id``. An
    ``x_id.id`` term orders by the column itself (OCB ``models.py``
    ``_order_field_to_sql``; same pattern in ``sale_service``). The rows show
    the resources in their own order (newest first), each with its chunks in
    sequence.
  * Same ``web_search_read`` call as the browser (probe on intranettest,
    collection 3, 80 rows, count limit 10,001): 13.49 s → 1.04 s in total.
    The page query took 12.73 s and now takes 0.12 s; most of the remaining
    second is the record count.
  * The test runs the client's ``web_search_read`` with the view's
    default_order and checks the generated SQL: the query orders by the chunk's
    ``resource_id`` column and has no join on ``llm_resource``.
  * Clicking the "Resource" column header still sorts by the resource's
    order, which is slow on a large collection.

18.0.1.5.11 (2026-12-01)
------------------------

* [FIX] **Oversized embedding inputs no longer block a collection** (KOENIG,
  U39). On intranettest the "Koenig Attachments" collection (id 3) failed batch
  23 every 2 h since at least 2026-11-22: HTTP 400 "maximum context length is
  32768 tokens". The batch held two 22,058-character chunks of a scanned
  manual made of Private Use Area glyphs (three UTF-8 bytes each). Because
  chunks were batched in ``sequence, id`` order across resources, all 31
  resources of the group stayed ``chunked``, and their 1,518 good chunks were
  embedded again on every run.

  * ``embed_resources`` batches chunks per resource
    (``resource_id, sequence, id``).
  * A chunk above the embedding input limit is replaced by pieces that fit
    before it is sent (``_split_oversized_chunks``). The limit is counted in
    UTF-8 bytes, which bound byte-level BPE tokens. It is set by the system
    parameter ``llm_knowledge.embedding_max_input_tokens`` (default 8,192,
    minus a 64-token margin), and the split is noted on the resource.
  * When the model refuses a batch as input (HTTP 400/413/422), the batch is
    retried chunk by chunk. A refused chunk gets the new field
    ``embedding_skip_reason`` and a note on its resource. It is not sent
    again, and it no longer keeps its resource ``chunked``. A refusal of
    every input (misconfiguration) or a provider outage still leaves the
    resources ``chunked`` for the next run.
  * The default and structured chunkers cut a "sentence" above the chunk size
    (no ``.!?``) into pieces. Before, it became one chunk of any length
    (up to 320,096 bytes on intranettest).

* [FIX] **The collection's Chunks list opens fast** (KOENIG, U38). The chunk
  list view sorted by ``sequence, id``, the default of its handle widget.
  That order has no index, so the 80 rows of "Koenig Attachments" made
  PostgreSQL sort all 6.17M chunks: 7.3 s by EXPLAIN ANALYZE; the evaluator
  measured 13.1 s cold and 6.5 s warm in the browser. The list now defaults
  to ``resource_id, sequence, id``, which the ``resource_id`` index serves
  (13 ms for the same query). Each resource's chunks stay together, and drag
  resequencing is off in that order.

* German strings of the above.

18.0.1.5.10 (2026-11-30)
------------------------

* [FIX] Finishing-step 9-pass review (KOENIG, U14; adjudication
  ``addons_koenig/00_planning/2026-11-30_sap-odata-q-acceptance/runs/ADJUDICATION_2026-11-30_9pass-llm_knowledge.md``):

  * LK-06: a refused resource unlink (access check, ``@api.ondelete``)
    caught without a savepoint no longer lowers the stored chunk count —
    the per-collection counts are applied after ``super().unlink()``.
  * LK-03: the per-cursor query-vector cache is an ``LRU(64)`` (OCB
    ``ir_actions_report.py`` pattern); a cron cursor survives its commits.
  * LK-05: vector clean-up back inside ``unlink`` (pylint W8106/W8164).
  * LK-04: German strings of the 18.0.1.5.9 recount button, help and cron.
  * LK-09: stale list-view comment.
  * Deferred LK-12: named placeholders in the embed messages (msgid change,
    next translation finalization).
  * Quality review (9-pass): 2026-11-30 fe22b404 PASS WITH FINDINGS —
    gate GREEN 28/0 ``20261130T204250Z_test_d2u14f_llm_f_llm_knowledge``
    and 31/0 with llm_pgvector ``20261130T204406Z_test_d2u14f_llm_pgvf_llm_knowledge``
    ses_dd1fb8c6cffeLz1qqz7IekomlA
    addons_koenig/00_planning/2026-11-30_sap-odata-q-acceptance/runs/ADJUDICATION_2026-11-30_9pass-llm_knowledge.md

18.0.1.5.9 (2026-11-30)
-----------------------

* [FIX] **The collection form no longer counts every chunk** (KOENIG, U4):
  ``chunk_count`` is a stored column, kept current by SQL deltas where chunks
  are created, moved or deleted, where resources join or leave a collection
  and where resources are deleted (SQL cascade). The "Koenig Attachments"
  form (6,174,878 chunks) took 19.2 s cold / ~4 s warm on intranettest.
* [ADD] "Recount Chunks" form button and a weekly cron (one exact count per
  collection) repair drift.
* [MIG] ``18.0.1.5.9`` post-migrate fills the column with one GROUP BY
  (4.0 s warm on intranettest).
* [TEST] ``test_form_read_counts_no_chunks``, the count after every changing
  path, drift repair, migration.

18.0.1.5.8 (2026-11-30)
-----------------------

* [I18N] German: POT regenerated, ``de.po`` merged, 4 new strings translated
  (obsolete entries of the removed ``chunk_ids`` field dropped); 0 untranslated.

18.0.1.5.7 (2026-11-30)
-----------------------

* [FIX] **Collection list and kanban no longer count chunks per row**
  (KOENIG, judge J1-7): one SQL count over every chunk per row took 19.8 s
  cold on intranettest; the form shows the chunk count.
* [FIX] **Resource-side removal is grouped by collection** (J1-8): one
  ``_handle_removed_resources`` call per collection.
* [FIX] **One embedding per request** (J1-9): the query vector is cached per
  cursor, so a list page and its count embed the search term once.
* [TEST] ACL hardening creates one record per model and asserts the manager
  finds it (J2-7). LLM-P3 and LLM-P11 of the 9-pass review were test-only
  rows (no code change).

18.0.1.5.6 (2026-11-30)
-----------------------

* [FIX] **Embedding several collections** (KOENIG, 9-pass review 2026-11-30,
  LLM-P5): ``embed_resources`` returns after the loop — a multi-record call
  embedded only the first collection; several collections return the sums.
* [FIX] **Removing resources from a collection** (LLM-P6): one
  ``delete_vectors`` call per page of ``RESOURCE_BATCH`` resources, one state
  reset write and one summary message (was two chatter messages and one store
  call per resource).
* [FIX] **Embedding search no longer writes the environment context**
  (LLM-P7); ``search_count`` with an ``embedding`` clause counts the vector
  search result instead of every chunk.
* [FIX] **Domain filters** evaluate with ``uid``, ``user``, ``time``,
  ``datetime`` and ``context_today`` (LLM-P8).
* [FIX] **Resource create** writes the collection's chunk settings once per
  collection instead of once per resource (LLM-P9).
* [TEST] ACL hardening asserts the write case and the manager search result
  (LLM-P11). Tests ``test_memory_batching``, ``test_knowledge_acl_hardening``.

18.0.1.5.5 (2026-11-30)
-----------------------

* [FIX] **Collection views no longer load every chunk and resource id**
  (KOENIG, 9-pass review 2026-11-30, LLM-P1). ``resource_count`` and
  ``chunk_count`` are counted in SQL (relation table, joined to chunks); the
  computed ``chunk_ids`` field and the form's Resources / Chunks pages are
  removed (collection 3 on intranettest: ~481k resources / 6.17M chunks were
  loaded by the list, kanban and form views). The Resources / Chunks stat
  buttons open both lists. Measured: the chunk count for all five collections
  takes ≈ 7.6 s on intranettest (index-only scan, warm cache).
* [FIX] **Resources action** uses ``("collection_ids", "=", id)`` instead of
  an id list (LLM-P2); removed resources of a ``resource_ids`` write are found
  by set difference instead of an O(n²) list scan (LLM-P3).
* [FIX] **Embedding batch in a savepoint** (LLM-P4): a database error in the
  store insert (pgvector writes on the same cursor) rolls back only its batch;
  the error message and the later batches run (was InFailedSqlTransaction).
* [FIX] **Reindex without store** posts the reset message once (LLM-N1).
  Tests ``test_memory_batching``.

18.0.1.5.4 (2026-11-30)
-----------------------

* [FIX] **Collection operations no longer load a whole collection** (KOENIG,
  memory-safety plan 2026-11-30, M-O1–M-O3; collection 3 on intranettest:
  ~481k resources / 6.17M chunks). ``embed_resources`` walks the target
  resources in id pages of 1,000 and loads chunks per group of ~1,500 (was one
  search over every chunk of the collection); resources are marked ready per
  group. ``sync_resources`` reads the domain records in id pages, looks
  existing resources up once per page (was ``search(limit=1)`` per record) and
  removes unmatched resources page by page. ``process_resources``,
  ``_reset_ready_resources`` and ``_apply_default_settings_to_resources`` work
  in id pages instead of the whole ``resource_ids`` recordset. Same results;
  chunk batch boundaries now restart per group. Test ``test_memory_batching``.

18.0.1.5.3 (2026-11-05)
-----------------------

* [ADD] **German translation** (König, ``i18n/de.po`` with 271 entries, +
  ``llm_knowledge.pot``): collections, resources, chunks, wizards and their
  messages are German for German users. AI pre-translation, reviewed by hand
  (terms: Sammlung, Ressource, Chunk, Einbetten). Test
  ``test_german_translation``.

18.0.1.5.2 (2026-11-05)
-----------------------

* [FIX] **Collection messages are translatable** — ten ``_(f"…")`` calls
  (sync summary, reindex, embedding result, missing model, no records) could
  never be translated (the runtime msgid was the formatted text). They use
  named ``%(…)s`` placeholders now; the reindex templates keep ``{count}``.
  Same English text.

18.0.1.5.1 (2026-10-08)
------------------------

* [FIX] **Tests without llm_pgvector** — ``TestEmbeddingSearchStash`` (pgvector
  store fixture) and ``test_embedding_table_is_manager_only``
  (``llm.knowledge.chunk.embedding``) need llm_pgvector, which is not a
  dependency: they now skip without it. Test-only.

18.0.1.5.0 (2026-08-31)
------------------------

* [KOENIG][SEC] Access-control hardening: removed the ``base.group_user`` read
  ACL from ``llm.knowledge.chunk``, ``llm.knowledge.collection``,
  ``llm.knowledge.domain`` and ``llm.resource`` — these tables hold derived
  copies of potentially sensitive source records (wiki/attachments/chatter/
  code) and were previously dumpable by ANY internal user via RPC/UI,
  bypassing the per-source-record ``check_access('read')`` gate enforced at
  the König retrieval choke-point (``koenig_ai_core`` source mixin). All four
  are now ``llm.group_llm_manager``-only; content reaches regular users
  exclusively through the sudo'd choke-point which applies the live per-record
  check. The three Knowledge Base menus (Collections / Documents / Knowledge
  Chunks) are now manager-restricted too. New test module
  ``tests/test_knowledge_acl_hardening.py`` (regular-user AccessError on
  read/create, manager read, embedding-table manager-only).

18.0.1.4.3 (2026-07-26)
------------------------

* [KOENIG][ADD] Embedding-search failure stash (honest degradation, B1).
  ``_generate_embeddings_for_collections`` previously swallowed provider
  errors (``except Exception: pass``, no log) and ``chunk.search()`` then
  silently fell back to a plain ORM scan — consumers could not distinguish
  "no matches" from "retrieval degraded" and reported confidently wrong
  answers ("keine Handbücher vorhanden" during an embedding outage) or even
  cited arbitrary chunks with similarity 0. Each failed embedding model is
  now logged (warning) and recorded in a per-thread stash; callers pop it
  via the new ``_pop_embedding_search_errors()`` to detect full degradation.
  Mirrors the ``_embedding_usage`` thread-local pattern in
  ``llm/models/llm_provider.py``. New test module
  ``tests/test_embedding_stash.py`` (full/partial failure, stale-stash reset).

18.0.1.4.2 (2026-07-23)
------------------------

* [KOENIG][FIX] ``llm.knowledge.chunk.search()`` override no longer leaks its
  custom kwargs (``collection_id``, ``query_vector``, ``query_min_similarity``,
  ``query_operator``, ``vector_search_term``) into ``super().search()`` on the
  embedding-failure fallback path. When embedding generation fails (e.g. the
  IONOS embeddings endpoint returns 502), the override falls back to a plain
  ORM search; previously the leftover ``collection_id`` kwarg reached
  ``BaseModel.search()`` → ``TypeError: search() got an unexpected keyword
  argument 'collection_id'``, crashing every RAG tool
  (``koenig_spare_part_lookup``, ``koenig_attachment_search``,
  ``koenig_wiki_search``) instead of degrading gracefully. All custom kwargs are
  now popped at the top of the override before any ``super().search()`` call.

18.0.1.4.1 (2026-07-16)
------------------------

* [KOENIG][IMP] Menu restructure: menus consolidated under 'König Intelligence'
  (was 'LLM'). Items re-parented and re-sequenced for clarity.

18.0.1.4.0 (2026-06-10)
------------------------

* [ADD] Opt-in Anthropic-style Contextual Retrieval in the structured chunker
  (default OFF). When ``llm_knowledge.contextual_retrieval`` is enabled and
  ``llm_knowledge.contextual_model_id`` names a chat model, each chunk is prefixed
  with a short LLM-generated context blurb (situating it in the document) before
  embedding, replacing the deterministic breadcrumb. Best-effort per chunk (a
  provider failure leaves the chunk unchanged). One LLM call per chunk at index
  time — validate cost/quality before enabling in production.

18.0.1.3.0 (2026-06-10)
------------------------

* [IMP] Structured chunker now prepends a ``Context: Title > Section`` breadcrumb
  (built from the Markdown heading hierarchy) to each chunk — a cheap,
  deterministic contextual-retrieval signal that situates the chunk in its
  document, with no per-chunk LLM call. (Full LLM-generated Contextual Retrieval
  remains a future opt-in.)

18.0.1.2.0 (2026-06-10)
------------------------

* [ADD] Structured (token-aware, Markdown-aware) chunker option on
  ``llm.resource`` (``chunker = "structured"``). Packs structural blocks
  (headings / paragraphs / lists / fenced code / tables) greedily up to
  ``target_chunk_size`` tokens with ``target_chunk_overlap`` token overlap,
  preferring to break at headings and never splitting a block unless it alone
  exceeds the target. Token count is estimated without tiktoken (word/punct runs
  floored by chars/4). Replaces the naive 200-token char-based sentence splitter
  for structure-rich content (Koenig wiki AI search uses it at 700/100). Added
  via ``_chunk_structured`` + a ``_get_available_chunkers`` entry; the default
  chunker is unchanged.
