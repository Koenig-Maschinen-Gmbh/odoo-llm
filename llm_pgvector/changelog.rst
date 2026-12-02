18.0.1.5.2 (2026-12-02)
-----------------------

* [KOENIG][IMP] **A re-chunk keeps the vectors of unchanged texts** (rag-copy-dedup
  scope audit S5, 9-pass A-F-I6). ``pgvector_delete_vectors`` skips the collection
  when the context carries ``llm_vector_gc_deferred`` (set by
  ``llm.resource._unlink_chunks_keeping_vectors``): the new chunks usually repeat
  most old texts, which then need no new embedding call. The old texts are
  collected at commit (``cr.precommit``, ``_pgvector_gc_rechunked``, the mail
  tracking pattern) once the new chunks exist: a repeated text keeps its vector,
  a text that disappeared goes at once; the daily ``_cron_gc_orphan_vectors``
  stays the backstop (its full anti-join took 334 s on intranettest's 777,630
  vectors, 81 orphans). The search never returns an orphan vector (EXISTS on the
  collection's chunks; asserted). Test
  ``test_rechunk_keeps_vectors_of_unchanged_texts``.

18.0.1.5.1 (2026-12-02)
-----------------------

* [KOENIG][FIX] **ANN search always reads the HNSW index** (found right after
  the 18.0.1.5.0 deploy on intranettest). The planner switched the candidate
  stage to a parallel scan + sort of every vector of the model once the HNSW
  cost passed the sort: with ``hnsw.ef_search`` = the candidate count from
  LIMIT 640 (attachment tool ``top_k`` >= 20), about 20 s instead of 0.1 s on
  776,282 vectors (EXPLAIN on intranettest; with ef_search 200 the switch came
  at LIMIT 1000). HNSW stores now search with ``enable_sort = off`` (only the
  index yields the order; pgvector README "Troubleshooting" forces the index
  the same way) and ``hnsw.ef_search`` = min(candidates, 200); the iterative
  scan delivers the rest. Measured: LIMIT 800 98 ms, LIMIT 4000 458 ms.
  Recall of the reranked top 32 against an exact scan, 5 stored vectors as
  queries: 32/32 at ef_search 40, 200 and 1000 (stored vectors are easy
  queries; real queries are checked by the search probe). IVFFlat stores keep
  the planner's choice (a forced IVFFlat scan can return fewer rows). New
  helper ``_pgvector_ann_settings``; tests assert the plan under the search's
  own settings.

18.0.1.5.0 (2026-12-02)
-----------------------

* [KOENIG][IMP] **One vector per distinct text** (rag-copy-dedup C2, user go
  2026-12-02 12:18Z). ``llm.knowledge.chunk.embedding`` is keyed by
  ``(content_hash, embedding_model_id)`` with ``content_hash = md5`` of the
  chunk text; every chunk with that text shares the vector (``chunk_id`` and
  ``resource_id`` are gone). Expression index
  ``llm_knowledge_chunk_content_md5_idx (md5(content), resource_id)`` on the
  chunk table. intranettest: 1,691,965 vectors of model 6 held 776,282
  distinct texts; identical copies filled the candidate list (12 probe
  questions: 41 of 96 results distinct).
* Store search returns one row per distinct text (``id`` = smallest chunk id
  of the text in the collection, ``metadata.content_hash``): exact ranking for
  collections up to ``EXACT_SEARCH_MAX_CHUNKS`` (200,000) chunks, else HNSW
  candidates (semi-join on the chunk text index) with an exact re-rank.
  ``_pgvector_search_subvector_rerank`` became ``_pgvector_search_ann`` and
  serves all dimension classes.
* [FIX] ``hnsw.ef_search`` is capped at pgvector's maximum 1000: a search for
  more than 250 candidates set 4x the count and failed completely ("... is
  outside the valid range").
* Vectors are removed only when no chunk of a collection with their model
  carries the text (``_pgvector_gc_vectors``); daily cron "LLM PgVector:
  Remove Orphan Vectors" collects vectors left by database cascades.
  ``pgvector_delete_collection`` keeps the model's ANN index while another
  collection of the store uses the model.
* Vector insert is an upsert (``ON CONFLICT (content_hash,
  embedding_model_id) DO UPDATE``): two runs meeting the same new text no
  longer roll back a batch on the unique key. The daily cron also resets
  ``ready`` resources whose chunk text has no vector to ``chunked``
  (``_pgvector_reset_resources_missing_vectors``) — self-healing for the race
  of the orphan collector with an embedding run that skipped the text as
  known (independent judge 2026-12-02).
* Quality review (9-pass): 2026-12-02 324b0877 CHANGES REQUIRED → fixed 1fac37fe ses_dc927d1daffeaxjE6JUJD0bMbT
  (adjudication: koenig_ai_attachments ``docs_dev/runs/ADJUDICATION_2026-12-02_c2-9pass.md``).
* Quality review (9-pass): 2026-12-02 324b0877 CHANGES REQUESTED → fixed 1fac37fe ses_dc927b23bffeXs4NPpStWfoU2v
  (adjudication: koenig_ai_attachments ``docs_dev/runs/ADJUDICATION_2026-12-02_c2-9pass.md``).
* 9-pass review fixes (2026-12-02): [SECURITY] the vector operator is
  written into the SQL text and could arrive from a client context key
  (``search_vector_operator``) through sudo callers — only ``<=>`` is
  accepted now (``UserError`` otherwise). ``limit=None`` searches use the
  exact path (the ANN candidate count failed with a TypeError). Upserts run
  in text order (no deadlock between two runs). The missing-vector reset
  only checks resources written in the last 2 days of active collections of
  the store, writes in batches without chatter tracking; the cron's first run
  is the next night. ``content_hash`` has no own index (the unique key leads
  with it). The chunk text index moved to llm_knowledge. Migration: the
  pre-migration adds ``NOT NULL`` and the unique key itself (Odoo adds
  ``_sql_constraints`` only at the end of the whole update and only warns on
  failure); the post-migration fails the update when the rebuilt vector index
  is missing, invalid or of the wrong method, and analyses both tables.
* New ``pgvector_known_content_hashes`` (used by the embedding run to skip
  known texts).
* Migration 18.0.1.5.0: the table is rebuilt with the lowest-id row per
  (text, model) — intranettest: 916,427 duplicate rows removed — and the
  vector index rebuilt (``maintenance_work_mem`` 4 GB for that transaction).
* Tests: ``test_shared_text_vectors`` (23, incl. the pre-migration on an old-shape table in a scratch schema); ``test_subvector_index`` forces the
  ANN path and asserts "no sequential scan of the chunk table" (the old
  "chunk table not in the plan" encoded the chunk-keyed layout).

18.0.1.4.1 (2026-11-13)
-----------------------

* [KOENIG][ADD] German translation: ``i18n/de.po`` + POT (26 entries), König
  translation pipeline (termbase, placeholder guards, oca-checks-po /
  msgfmt -c / 0 untranslated), reviewed by hand; terms as in the
  ``llm_thread`` / ``llm_knowledge`` German translation (Tool, Thread, Einbettung).

18.0.1.4.0 (2026-11-12)
------------------------

* [KOENIG][PERF] **Subvector search uses the HNSW index** — stage 1 of
  ``_pgvector_search_subvector_rerank`` took its query operand from a CTE and
  joined the chunk table, so the planner never used the subvector HNSW index:
  intranettest attachment searches (372,162 embeddings) took 94.7-117 s
  (EXPLAIN ANALYZE). Stage 1 now orders by a literal operand, filters the
  collection via the stored ``e.resource_id`` and runs an iterative HNSW
  scan (``hnsw.iterative_scan = relaxed_order``, ``hnsw.ef_search`` = the
  candidate count; restored afterwards). Benchmark 2026-11-12 vs the exact
  query: attachments 0.26-0.74 s cold / 13-22 ms warm, chatter 6.4-10.4 s ->
  0.32-0.38 s, wiki 0.25-1.5 s -> 0.13 s (small collections keep an exact
  plan); top-40 identical by score (id differences only among duplicate
  chunks with identical scores). Needs pgvector >= 0.8 for the iterative
  scan. Tests in ``tests/test_subvector_index.py``.

18.0.1.3.0 (2026-08-31)
------------------------

* [KOENIG][SEC] Access-control hardening: removed the ``base.group_user`` read
  ACL from ``llm.knowledge.chunk.embedding`` (the raw vector table) — it is now
  ``llm.group_llm_manager``-only. The pgvector search itself is raw SQL below
  the ORM and unaffected; this closes the direct ORM/RPC read of embeddings.
  Covered by ``llm_knowledge`` ``tests/test_knowledge_acl_hardening.py``.

18.0.1.2.0 (2026-07-07)
------------------------

* [KOENIG][ADD] Embeddings beyond pgvector's 4000-dim ``halfvec`` index cap
  (e.g. ``Qwen3-Embedding-8B`` = 4096) are now indexable: the ANN index is a
  ``subvector(embedding, 1, 2048)::halfvec(2048)`` expression index (valid
  for MRL/Matryoshka-trained models, which pack the dominant semantics into
  the leading dimensions), and ``pgvector_search_vectors`` runs a two-stage
  query — ANN on the subvector with 4x oversampling, then exact re-rank on
  the full-precision stored vector (``_pgvector_search_subvector_rerank``).
  ``min_similarity`` applies to the exact score. The stored column remains
  full-precision, full-dimension: index strategy changes (including this
  one) never require re-embedding. Previously 4096-dim models fell back to
  exact scan with an ERROR logged on every insert batch.
* [KOENIG][IMP] ``_create_vector_index`` checks index existence BEFORE
  probing dimensions and reads dimensions from an existing embedding row
  (``vector_dims``) instead of a live embedding API call when possible —
  the per-insert-batch call no longer hits the provider.
* [KOENIG][ADD] Tests: subvector index DDL, exact-ranked two-stage search,
  min-similarity on exact score (``tests/test_subvector_index.py``).

18.0.1.1.0 (2026-06-10)
------------------------

* [FIX] High-dimensional embeddings (> 2000 dims) can now be indexed. pgvector's
  ``ivfflat``/``hnsw`` indexes cap the ``vector`` type at 2000 dims, which made
  index creation fail (and abort the embedding transaction) for models such as
  ``text-embedding-3-large`` (3072) or ``Qwen3-Embedding`` (4096). The ANN index
  is now built on the half-precision ``halfvec`` cast for > 2000-dim models
  (pgvector >= 0.7.0, up to 4000 dims); the stored column stays full-precision
  ``vector``. ``pgvector_search_vectors`` casts the query to ``halfvec`` to match,
  so the index is used.
* [FIX] Index creation is wrapped in a SAVEPOINT and falls back ``hnsw`` ->
  ``ivfflat``: a failed/unsupported index can no longer poison the surrounding
  embedding transaction — it logs and falls back to exact search.
