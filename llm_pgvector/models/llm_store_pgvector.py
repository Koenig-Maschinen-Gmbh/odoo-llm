import logging

from pgvector import Vector
from pgvector.psycopg2 import register_vector

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import SQL, split_every

from odoo.addons.llm_knowledge.models.llm_knowledge_chunk import content_hash

_logger = logging.getLogger(__name__)

# ANN dimensionality for embeddings beyond pgvector's 4000-dim halfvec index
# cap (e.g. Qwen3-Embedding-8B = 4096): index only the LEADING dims via a
# subvector expression index and re-rank candidates on the full-precision
# vector. Valid for MRL (Matryoshka) trained models, which pack the dominant
# semantics into the leading dimensions by design (Qwen3 trains 512/1024/
# 2048/4096 checkpoints). 2048 matches a trained checkpoint and stays well
# inside the halfvec cap. The STORED vector remains full-precision and
# full-dimension — changing this constant only requires an index rebuild
# (force=True), never re-embedding.
SUBVECTOR_INDEX_DIMS = 2048

# ANN oversampling for the subvector two-stage search: fetch N× the requested
# rows from the truncated-dims index, then re-rank exactly on the full vector.
SUBVECTOR_OVERSAMPLE = 4

# pgvector's maximum ``hnsw.ef_search`` (KOENIG fork, C2): a larger value fails
# the query with "... is outside the valid range for parameter hnsw.ef_search".
HNSW_EF_SEARCH_MAX = 1000
#: ef_search of the ANN candidate stage. The iterative scan (relaxed_order)
#: returns more candidates than ef_search when the LIMIT asks for them, so a
#: small list keeps latency low; measured on intranettest 2026-12-02 (recall
#: of the reranked top 32 against an exact scan: see llm_pgvector changelog).
HNSW_EF_SEARCH_ANN = 200

# Collections up to this many chunks are ranked exactly from their own chunks
# (KOENIG fork, C2) instead of through the ANN index of the whole embedding
# model, whose vectors they share with the large collections: on intranettest
# wiki 9,748, chatter 21,085 and code 51,543 chunks vs 6.17 M attachment chunks.
EXACT_SEARCH_MAX_CHUNKS = 200000


class LLMStorePgVector(models.Model):
    _inherit = "llm.store"
    _description = "PgVector Store Implementation"

    @api.model
    def _get_available_services(self):
        services = super()._get_available_services()
        return services + [("pgvector", "PGVector")]

    # PgVector specific configuration options
    pgvector_index_method = fields.Selection(
        [
            ("ivfflat", "IVFFlat (faster search)"),
            ("hnsw", "HNSW (balanced)"),
        ],
        string="Index Method",
        default="ivfflat",
        help="The index method to use for vector search",
    )

    # -------------------------------------------------------------------------
    # Store Interface Implementation
    # -------------------------------------------------------------------------

    # Add the specific sanitization method for pgvector compatibility
    def pgvector_sanitize_collection_name(self, name):
        """Sanitize a collection name for pgvector (uses default)."""
        # Although pgvector doesn't use collection names directly,
        # no-op for now
        return name

    def pgvector_collection_exists(self, collection_id):
        """Check if a collection exists - for pgvector, collections always 'exist'"""
        self.ensure_one()

        # For pgvector, we always return True as we're using the existing Odoo tables
        # and not creating separate collections
        return True

    def pgvector_create_collection(
        self, collection_id, dimension=None, metadata=None, **kwargs
    ):
        """Create a collection - for pgvector, this is a no-op"""
        self.ensure_one()

        # For pgvector, creating a collection is essentially a no-op
        # since we're using the existing Odoo tables
        collection = self.env["llm.knowledge.collection"].browse(collection_id)
        if not collection.exists():
            _logger.warning(f"Collection {collection_id} does not exist")
            return False

        # But we might want to create the index for the embedding model
        if collection.embedding_model_id:
            self._create_vector_index(collection.embedding_model_id.id)

        return True

    def pgvector_delete_collection(self, collection_id):
        """Delete a collection — for pgvector: drop the vectors only this
        collection used (KOENIG fork, C2).

        Vectors are shared by text across collections of one embedding model,
        so the model's ANN index is dropped only when no other collection of
        this store uses the model (it used to be dropped on every collection
        delete, leaving the other collections on exact scans until the next
        insert), and a vector goes only when no chunk outside this collection
        still carries its text."""
        self.ensure_one()
        collection = self.env["llm.knowledge.collection"].browse(collection_id)
        if not collection.exists() or not collection.embedding_model_id:
            return True
        embedding_model_id = collection.embedding_model_id.id
        others = self.env["llm.knowledge.collection"].search_count(
            [
                ("id", "!=", collection_id),
                ("embedding_model_id", "=", embedding_model_id),
                ("store_id", "=", self.id),
            ]
        )
        if not others:
            self._drop_vector_index(embedding_model_id)
        self.env["llm.knowledge.chunk"].flush_model(["content", "resource_id"])
        self.env.cr.execute(
            """
            SELECT DISTINCT md5(c.content)
              FROM llm_knowledge_chunk c
              JOIN llm_knowledge_resource_collection_rel rel
                ON rel.resource_id = c.resource_id
             WHERE rel.collection_id = %s
            """,
            (collection_id,),
        )
        hashes = [row[0] for row in self.env.cr.fetchall()]
        if hashes:
            self._pgvector_gc_vectors(
                embedding_model_id, hashes=hashes, leaving_collection_id=collection_id
            )
        return True

    def pgvector_insert_vectors(
        self, collection_id, vectors, metadata=None, ids=None, **kwargs
    ):
        """Store one vector per distinct chunk text (KOENIG fork, C2).

        ``ids`` are chunk ids; each vector is stored under its chunk's text key
        and replaces an existing vector of that text and model (re-embedding
        replaces, as before). Chunks with the same text in one call store one
        row."""
        self.ensure_one()
        if not ids or len(ids) != len(vectors):
            raise UserError(_("Must provide chunk IDs matching the vectors"))
        collection = self.env["llm.knowledge.collection"].browse(collection_id)
        if not collection.exists() or not collection.embedding_model_id:
            return False
        embedding_model_id = collection.embedding_model_id.id
        by_hash = {}
        chunks = self.env["llm.knowledge.chunk"].browse(ids)
        for chunk, vector in zip(chunks, vectors):  # noqa: B905 — lengths checked above
            by_hash[content_hash(chunk.content)] = vector
        # Upsert (judge 2026-12-02): two embedding runs that meet the same new
        # text would both INSERT; the second hit the unique key and rolled back
        # its whole batch. ON CONFLICT replaces the vector instead.
        self.env["llm.knowledge.chunk.embedding"].flush_model()
        register_vector(self.env.cr._cnx)
        # sorted: two runs upserting overlapping texts lock rows in one order (no deadlock)
        for text_hash, vector in sorted(by_hash.items()):
            self.env.cr.execute(
                """
                INSERT INTO llm_knowledge_chunk_embedding
                       (content_hash, embedding_model_id, embedding,
                        create_uid, create_date, write_uid, write_date)
                VALUES (%s, %s, %s::vector, %s, now() at time zone 'UTC',
                        %s, now() at time zone 'UTC')
                ON CONFLICT (content_hash, embedding_model_id)
                DO UPDATE SET embedding = EXCLUDED.embedding,
                              write_uid = EXCLUDED.write_uid,
                              write_date = EXCLUDED.write_date
                """,
                (
                    text_hash,
                    embedding_model_id,
                    Vector._to_db(vector),
                    self.env.uid,
                    self.env.uid,
                ),
            )
        self.env["llm.knowledge.chunk.embedding"].invalidate_model()
        self._create_vector_index(embedding_model_id)
        return True

    def pgvector_known_content_hashes(self, collection_id, hashes):
        """The subset of ``hashes`` that already has a vector for the
        collection's embedding model (KOENIG fork, C2) — the embedding run
        sends only the others to the model."""
        self.ensure_one()
        collection = self.env["llm.knowledge.collection"].browse(collection_id)
        if not hashes or not collection.exists() or not collection.embedding_model_id:
            return set()
        self.env["llm.knowledge.chunk.embedding"].flush_model()
        self.env.cr.execute(
            """
            SELECT content_hash FROM llm_knowledge_chunk_embedding
             WHERE embedding_model_id = %s AND content_hash = ANY(%s)
               AND embedding IS NOT NULL
            """,
            (collection.embedding_model_id.id, list(hashes)),
        )
        return {row[0] for row in self.env.cr.fetchall()}

    def pgvector_delete_vectors(self, collection_id, ids, **kwargs):
        """Remove the vectors of chunks ``ids`` leaving the collection
        (KOENIG fork, C2): a vector goes only when no other chunk — and no
        other collection with the same embedding model — still uses its text.
        Same contract as before (a chunk's vector survived while another
        collection of its model held it), extended to texts shared by chunks."""
        self.ensure_one()
        if ids is None:
            return False
        collection = self.env["llm.knowledge.collection"].browse(collection_id)
        if not collection.exists() or not collection.embedding_model_id:
            return False
        chunks = self.env["llm.knowledge.chunk"].browse(ids).exists()
        hashes = {content_hash(chunk.content) for chunk in chunks}
        if hashes and self.env.context.get("llm_vector_gc_deferred"):
            # Re-chunk (llm.resource._unlink_chunks_keeping_vectors): the new
            # chunks, created later in this transaction, usually repeat most
            # old texts. Collect the old texts at commit, when the new chunks
            # exist: a text they repeat keeps its vector (no new embedding), a
            # text that disappeared goes at once. Same pattern as the mail
            # tracking (mail_thread.py _track_prepare: precommit.add + data).
            pending = self.env.cr.precommit.data.setdefault(self._PRECOMMIT_GC_KEY, {})
            if not pending:
                self.env.cr.precommit.add(self._pgvector_gc_rechunked)
            pending.setdefault(collection.embedding_model_id.id, set()).update(hashes)
            return True
        if hashes:
            self._pgvector_gc_vectors(
                collection.embedding_model_id.id,
                hashes=list(hashes),
                leaving_collection_id=collection_id,
                leaving_chunk_ids=chunks.ids,
            )
        return True

    _PRECOMMIT_GC_KEY = "llm_pgvector.rechunk_gc"

    def _pgvector_gc_rechunked(self):
        """Precommit: drop the vectors of re-chunked texts no chunk carries any
        more (see ``pgvector_delete_vectors``); the daily collector is the
        backstop for cascades no hook sees."""
        pending = self.env.cr.precommit.data.get(self._PRECOMMIT_GC_KEY) or {}
        for embedding_model_id, hashes in pending.items():
            self._pgvector_gc_vectors(embedding_model_id, hashes=list(hashes))

    def _pgvector_gc_vectors(
        self,
        embedding_model_id=None,
        hashes=None,
        leaving_collection_id=None,
        leaving_chunk_ids=None,
    ):
        """Delete vectors no chunk uses any more (KOENIG fork, C2).

        A vector of model M and text T is in use while a chunk with text T
        belongs to a resource of a collection whose embedding model is M.
        ``leaving_collection_id`` ignores that collection's memberships — all
        of them, or only those of ``leaving_chunk_ids`` — because the caller is
        removing them. Chunks leave by database cascades too (resource →
        chunk), which no Python hook sees; the daily cron
        (``_cron_gc_orphan_vectors``) runs this without filters. Returns the
        number of deleted vectors."""
        conditions = [SQL("TRUE")]
        if embedding_model_id:
            conditions.append(SQL("e.embedding_model_id = %s", embedding_model_id))
        if hashes is not None:
            conditions.append(SQL("e.content_hash = ANY(%s)", list(hashes)))
        leaving = SQL("FALSE")
        if leaving_collection_id and leaving_chunk_ids is not None:
            leaving = SQL(
                "(rel.collection_id = %s AND c.id = ANY(%s))",
                leaving_collection_id,
                list(leaving_chunk_ids),
            )
        elif leaving_collection_id:
            leaving = SQL("rel.collection_id = %s", leaving_collection_id)
        for name in ("llm.knowledge.chunk", "llm.knowledge.chunk.embedding"):
            self.env[name].flush_model()
        self.env.cr.execute(
            SQL(
                """
                DELETE FROM llm_knowledge_chunk_embedding e
                 WHERE %s
                   AND NOT EXISTS (
                       SELECT 1
                         FROM llm_knowledge_chunk c
                         JOIN llm_knowledge_resource_collection_rel rel
                           ON rel.resource_id = c.resource_id
                         JOIN llm_knowledge_collection k
                           ON k.id = rel.collection_id
                          AND k.embedding_model_id = e.embedding_model_id
                        WHERE md5(c.content) = e.content_hash
                          AND NOT %s
                   )
                """,
                SQL(" AND ").join(conditions),
                leaving,
            )
        )
        deleted = self.env.cr.rowcount
        if deleted:
            self.env["llm.knowledge.chunk.embedding"].invalidate_model()
        return deleted

    @api.model
    def _cron_gc_orphan_vectors(self):
        """Daily: remove the vectors whose text no chunk of a collection with
        their embedding model carries any more (KOENIG fork, C2)."""
        deleted = reset = 0
        for store in self.search([("service", "=", "pgvector")], limit=1):
            deleted = store._pgvector_gc_vectors()
            reset = store._pgvector_reset_resources_missing_vectors()
        _logger.info(
            "pgvector: removed %s orphan vectors; %s ready resources missing a vector reset to chunked",
            deleted,
            reset,
        )
        return deleted

    #: Ready resources written within this window are checked for missing vectors.
    RESET_WINDOW_DAYS = 2
    RESET_BATCH = 1000

    def _pgvector_reset_resources_missing_vectors(self):
        """Self-healing (judge 2026-12-02): a ``ready`` resource with a chunk
        whose text has no vector for its collection's model goes back to
        ``chunked`` so the next embedding run embeds it. It happens when the
        orphan collector removes a vector in the same moment an embedding run
        skips that text as known (the run's new chunk is not yet visible to the
        collector's snapshot) — so only resources written in the last
        ``RESET_WINDOW_DAYS`` days (the embedding run sets ``ready``) of active
        collections of this store are checked (9-pass F-W3/F6: the full check
        read 1.69 M chunks daily). Skipped chunks (``embedding_skip_reason``)
        do not count. Writes in batches without chatter tracking. Returns the
        number of reset resources."""
        self.ensure_one()
        for name in (
            "llm.knowledge.chunk",
            "llm.knowledge.chunk.embedding",
            "llm.resource",
        ):
            self.env[name].flush_model()
        self.env.cr.execute(
            """
            SELECT DISTINCT r.id
              FROM llm_resource r
              JOIN llm_knowledge_resource_collection_rel rel ON rel.resource_id = r.id
              JOIN llm_knowledge_collection k
                ON k.id = rel.collection_id
               AND k.active
               AND k.store_id = %s
               AND k.embedding_model_id IS NOT NULL
              JOIN llm_knowledge_chunk c ON c.resource_id = r.id
             WHERE r.state = 'ready'
               AND r.write_date >= (now() at time zone 'UTC') - make_interval(days => %s)
               AND c.embedding_skip_reason IS NULL
               AND NOT EXISTS (
                   SELECT 1 FROM llm_knowledge_chunk_embedding e
                    WHERE e.content_hash = md5(c.content)
                      AND e.embedding_model_id = k.embedding_model_id
               )
            """,
            (self.id, self.RESET_WINDOW_DAYS),
        )
        ids = [row[0] for row in self.env.cr.fetchall()]
        Resource = self.env["llm.resource"].with_context(tracking_disable=True)
        for batch in split_every(self.RESET_BATCH, ids):
            Resource.browse(batch).write({"state": "chunked"})
        if ids:
            _logger.warning(
                "pgvector: %s ready resources had chunks without a vector; reset to chunked",
                len(ids),
            )
        return len(ids)

    def pgvector_search_vectors(
        self,
        collection_id,
        query_vector,
        limit=10,
        filter=None,
        offset=0,
        query_operator="<=>",
        min_similarity=0.5,
    ):
        """Search the collection for the nearest DISTINCT texts.

        Returns a list of dicts with ``id`` (the smallest chunk id carrying
        the text inside the collection), ``score`` and ``metadata``
        (``content_hash``). KOENIG fork (C2): one row per distinct text — a
        passage shared by hundreds of records no longer fills the candidate
        list with copies; callers expand a hit to every chunk of its text
        (``content_hash``) for their own per-record access check.

        Small collections (``chunk_count`` ≤ ``EXACT_SEARCH_MAX_CHUNKS``) are
        ranked exactly from their own chunks; large ones by the ANN index with
        an exact re-rank (``_pgvector_search_ann``).
        """
        self.ensure_one()
        # The operator is written into the SQL text: only the cosine distance the
        # score (1 - distance) and the *_cosine_ops indexes are built for. It can
        # arrive from a client context key (llm_knowledge
        # ``search_vector_operator``) through sudo callers (9-pass F-C1).
        if query_operator != "<=>":
            raise UserError(_("Unsupported vector operator: %s", query_operator))
        collection = self.env["llm.knowledge.collection"].browse(collection_id)
        if not collection.exists() or not collection.embedding_model_id:
            return []
        embedding_model_id = collection.embedding_model_id.id
        register_vector(self.env.cr._cnx)
        vector_str = Vector._to_db(query_vector)
        dims = len(query_vector) if query_vector is not None else 0
        for name in ("llm.knowledge.chunk", "llm.knowledge.chunk.embedding"):
            self.env[name].flush_model()
        # limit None (search_count, unlimited searches): the exact path, where
        # LIMIT NULL means no limit; the ANN candidate count needs a number
        # (9-pass F-I7/F14).
        if limit is None or collection.chunk_count <= EXACT_SEARCH_MAX_CHUNKS:
            rows = self._pgvector_search_exact(
                collection_id,
                embedding_model_id,
                vector_str,
                dims,
                limit=limit,
                offset=offset,
                query_operator=query_operator,
                min_similarity=min_similarity,
            )
        else:
            rows = self._pgvector_search_ann(
                collection_id,
                embedding_model_id,
                vector_str,
                dims,
                limit=limit,
                offset=offset,
                query_operator=query_operator,
                min_similarity=min_similarity,
            )
        return [
            {"id": chunk_id, "score": score, "metadata": {"content_hash": text_hash}}
            for chunk_id, text_hash, score in rows
        ]

    def _pgvector_search_exact(
        self,
        collection_id,
        embedding_model_id,
        vector_str,
        dims,
        limit=10,
        offset=0,
        query_operator="<=>",
        min_similarity=0.5,
    ):
        """Exact ranking of the collection's distinct texts (no ANN index): the
        texts come from the collection's chunks, their vectors by the unique
        (text, model) key. Rows ``(chunk_id, content_hash, score)``."""
        query_vec = f"'{vector_str}'::vector({dims})"
        self.env.cr.execute(
            f"""
            WITH texts AS MATERIALIZED (
                SELECT md5(c.content) AS content_hash, min(c.id) AS chunk_id
                  FROM llm_knowledge_chunk c
                  JOIN llm_knowledge_resource_collection_rel rel
                    ON rel.resource_id = c.resource_id
                 WHERE rel.collection_id = %s
                 GROUP BY 1
            )
            SELECT t.chunk_id, t.content_hash,
                   1 - (e.embedding {query_operator} {query_vec}) AS score
              FROM texts t
              JOIN llm_knowledge_chunk_embedding e
                ON e.content_hash = t.content_hash AND e.embedding_model_id = %s
             WHERE e.embedding IS NOT NULL
               AND 1 - (e.embedding {query_operator} {query_vec}) >= %s
             ORDER BY score DESC, t.chunk_id
             LIMIT %s OFFSET %s
            """,
            (collection_id, embedding_model_id, min_similarity, limit, offset),
        )
        return self.env.cr.fetchall()

    def _pgvector_ann_settings(self, ann_limit):
        """Session settings of the ANN candidate stage (set LOCAL inside a
        savepoint by ``_pgvector_search_ann`` and restored afterwards).

        The sort is turned off for HNSW stores only: an IVFFlat index scans
        ``ivfflat.probes`` lists and can return fewer rows than asked (or
        none when it was built on an empty table), so IVFFlat stores keep the
        planner's choice."""
        self.ensure_one()
        settings = {
            "hnsw.ef_search": str(min(ann_limit, HNSW_EF_SEARCH_ANN)),
            "hnsw.iterative_scan": "relaxed_order",
            # Only the HNSW index yields the candidate order; a sequential or
            # btree scan needs a Sort. Without this the planner switched to a
            # parallel scan + sort of every vector of the model once its HNSW
            # cost (it grows with ef_search and the LIMIT) passed the sort
            # (intranettest 2026-12-02: 776k vectors, ~20 s instead of 0.1 s
            # from LIMIT 640). pgvector README "Troubleshooting" forces the
            # index the same way (enable_seqscan); enable_sort also rules out
            # the btree on embedding_model_id. Stage 2 and the final ORDER BY
            # sort at most ann_limit rows and still sort.
            "enable_sort": "off",
        }
        if self.pgvector_index_method != "hnsw":
            settings["enable_sort"] = "on"
        return settings

    def _pgvector_search_ann(
        self,
        collection_id,
        embedding_model_id,
        vector_str,
        dims,
        limit=10,
        offset=0,
        query_operator="<=>",
        min_similarity=0.5,
    ):
        """Two-stage search of a large collection: ANN candidates, exact rerank.

        Stage 1 orders the model's vectors by the index expression of
        ``_create_vector_index`` — the leading ``SUBVECTOR_INDEX_DIMS``
        dimensions (> 4000 dims), the ``halfvec`` cast (2001-4000) or the
        vector — oversampling ``SUBVECTOR_OVERSAMPLE``×, keeping texts some
        chunk of the collection carries (semi-join on the chunk text index).
        Stage 2 re-ranks exactly on the full-precision vector; ``min_similarity``
        applies to the exact score.

        Index use (perf ticket 2026-11-12): the ORDER BY operand is a literal
        and the candidate stage reads no chunk table scan, so the planner can
        serve it from the HNSW index with an iterative scan (``relaxed_order``;
        stage 2 re-sorts). ``hnsw.ef_search`` = the candidate count, capped at
        ``HNSW_EF_SEARCH_ANN`` (below pgvector's maximum ``HNSW_EF_SEARCH_MAX``;
        KOENIG fork, C2: 4× of more
        than 250 candidates failed the whole search with "outside the valid
        range"). The session's settings are restored afterwards."""
        ann_limit = max((limit + offset) * SUBVECTOR_OVERSAMPLE, 40)
        query_vec = f"'{vector_str}'::vector({dims})"
        if dims > 4000:
            sub = SUBVECTOR_INDEX_DIMS
            order_expr = (
                f"subvector(e.embedding, 1, {sub})::halfvec({sub}) {query_operator} "
                f"subvector({query_vec}, 1, {sub})::halfvec({sub})"
            )
        elif dims > 2000:
            order_expr = (
                f"e.embedding::halfvec({dims}) {query_operator} "
                f"{query_vec}::halfvec({dims})"
            )
        else:
            order_expr = f"e.embedding::vector({dims}) {query_operator} {query_vec}"
        in_collection = """
            FROM llm_knowledge_chunk c
            JOIN llm_knowledge_resource_collection_rel rel
              ON rel.resource_id = c.resource_id AND rel.collection_id = %(collection)s
        """
        query = f"""
            WITH candidates AS MATERIALIZED (
                SELECT e.content_hash, e.embedding
                  FROM llm_knowledge_chunk_embedding e
                 WHERE e.embedding_model_id = %(model)s
                   AND e.embedding IS NOT NULL
                   AND EXISTS (SELECT 1 {in_collection}
                                WHERE md5(c.content) = e.content_hash)
                 ORDER BY {order_expr}
                 LIMIT %(ann_limit)s
            ),
            scored AS (
                SELECT cand.content_hash,
                       1 - (cand.embedding {query_operator} {query_vec}) AS score
                  FROM candidates cand
                 WHERE 1 - (cand.embedding {query_operator} {query_vec}) >= %(min_similarity)s
                 ORDER BY score DESC
                 LIMIT %(limit)s OFFSET %(offset)s
            )
            SELECT (SELECT min(c.id) {in_collection}
                     WHERE md5(c.content) = s.content_hash) AS chunk_id,
                   s.content_hash, s.score
              FROM scored s
             ORDER BY s.score DESC, chunk_id
        """
        params = {
            "model": embedding_model_id,
            "collection": collection_id,
            "ann_limit": ann_limit,
            "min_similarity": min_similarity,
            "limit": limit,
            "offset": offset,
        }
        cr = self.env.cr
        settings = self._pgvector_ann_settings(ann_limit)
        # defaults, used when the session never set the parameter
        defaults = {
            "hnsw.ef_search": "40",
            "hnsw.iterative_scan": "off",
            "enable_sort": "on",
        }
        cr.execute(
            "SELECT current_setting('hnsw.ef_search', true), "
            "current_setting('hnsw.iterative_scan', true), "
            "current_setting('enable_sort', true)"
        )
        previous = dict(zip(settings, cr.fetchone()))  # noqa: B905
        # On an error the savepoint rollback also reverts the local settings;
        # on success they are restored explicitly before the release.
        with cr.savepoint(flush=False):
            for name, value in settings.items():
                cr.execute("SELECT set_config(%s, %s, true)", (name, value))
            cr.execute(query, params)
            rows = cr.fetchall()
            for name in settings:
                cr.execute(
                    "SELECT set_config(%s, %s, true)",
                    (name, previous[name] or defaults[name]),
                )
        return rows

    # -------------------------------------------------------------------------
    # Vector Index Management
    # -------------------------------------------------------------------------

    def _get_index_name(self, table_name, embedding_model_id):
        """Generate a consistent index name based on table and embedding model"""
        return f"{table_name}_emb_model_{embedding_model_id}_idx"

    def _create_vector_index(self, embedding_model_id, dimensions=None, force=False):
        """Create a vector index for the specified embedding model"""
        self.ensure_one()

        cr = self.env.cr
        table_name = "llm_knowledge_chunk_embedding"

        # Register vector with this cursor
        register_vector(cr._cnx)

        # Generate index name
        index_name = self._get_index_name(table_name, embedding_model_id)

        # Check if index already exists — BEFORE any dimension probing, so the
        # common path (index present, called from every insert batch) costs one
        # catalog lookup and no embedding API call.
        if force:
            # Drop existing index if force is True
            cr.execute(f"DROP INDEX IF EXISTS {index_name}")
        else:
            # Check if index exists
            cr.execute(
                """
                    SELECT 1 FROM pg_indexes
                    WHERE indexname = %s
                """,
                (index_name,),
            )

            # If index already exists, return early
            if cr.fetchone():
                _logger.info(f"Index {index_name} already exists, skipping creation")
                return True

        # Determine dimensions if not provided: cheapest source is an already
        # stored embedding row; fall back to a live API probe only when the
        # table has no rows for this model yet.
        if not dimensions and embedding_model_id:
            cr.execute(
                f"""
                    SELECT vector_dims(embedding) FROM {table_name}
                    WHERE embedding_model_id = %s AND embedding IS NOT NULL
                    LIMIT 1
                """,
                (embedding_model_id,),
            )
            row = cr.fetchone()
            if row:
                dimensions = row[0]
        if not dimensions and embedding_model_id:
            embedding_model = self.env["llm.model"].browse(embedding_model_id)
            if embedding_model.exists():
                # Generate a sample embedding to determine dimensions
                sample_embedding = embedding_model.embedding("")[0]
                dimensions = len(sample_embedding) if sample_embedding else None

        # Choose the indexable expression. pgvector's ivfflat/hnsw indexes cap
        # the `vector` type at 2000 dimensions and `halfvec` at 4000:
        # - <= 2000 dims: index the vector column directly.
        # - 2001..4000 dims (e.g. text-embedding-3-large = 3072): index the
        #   half-precision `halfvec` cast (pgvector >= 0.7.0).
        # - > 4000 dims (e.g. Qwen3-Embedding-8B = 4096): index only the
        #   leading SUBVECTOR_INDEX_DIMS dimensions via a subvector expression
        #   (valid for MRL-trained models); queries re-rank exactly on the
        #   full vector (_pgvector_search_ann).
        # In ALL cases the stored column stays full-precision, full-dimension
        # `vector` — index strategy changes never require re-embedding.
        if dimensions and dimensions > 4000:
            sub = SUBVECTOR_INDEX_DIMS
            index_expr = f"(subvector(embedding, 1, {sub})::halfvec({sub}))"
            ops = "halfvec_cosine_ops"
            descr = f"subvector({sub})/halfvec"
        elif dimensions and dimensions > 2000:
            index_expr = f"(embedding::halfvec({dimensions}))"
            ops = "halfvec_cosine_ops"
            descr = f"halfvec({dimensions})"
        else:
            cast_type = f"vector({dimensions})" if dimensions else "vector"
            index_expr = f"(embedding::{cast_type})"
            ops = "vector_cosine_ops"
            descr = cast_type

        index_method = self.pgvector_index_method or "ivfflat"
        # Prefer the configured method; fall back hnsw -> ivfflat.
        methods = ["hnsw", "ivfflat"] if index_method == "hnsw" else [index_method]
        for method in methods:
            try:
                # Isolate each attempt in a savepoint so a failure (unsupported
                # method, dimension cap, ...) rolls back ONLY this subtransaction
                # and never poisons the surrounding embedding transaction.
                with cr.savepoint():
                    cr.execute(
                        f"""
                        CREATE INDEX {index_name} ON {table_name}
                        USING {method}({index_expr} {ops})
                        WHERE embedding_model_id = %s AND embedding IS NOT NULL
                        """,
                        (embedding_model_id,),
                    )
                _logger.info(
                    f"Created {method} vector index {index_name} ({descr}) "
                    f"for embedding model {embedding_model_id}"
                )
                return True
            except Exception as e:
                _logger.warning(f"Could not create {method} index {index_name}: {e}")
        _logger.error(
            f"No vector index created for {index_name}; falling back to exact search."
        )
        return False

    def _drop_vector_index(self, embedding_model_id=None):
        """Drop vector index for the specified embedding model"""
        self.ensure_one()
        table_name = "llm_knowledge_chunk_embedding"

        if embedding_model_id:
            # Drop specific index for this model
            index_name = self._get_index_name(table_name, embedding_model_id)
            self.env.cr.execute(f"DROP INDEX IF EXISTS {index_name}")
            _logger.info(f"Dropped vector index {index_name}")
        else:
            # Try to find all indexes for this table
            query = """
                SELECT indexname FROM pg_indexes
                WHERE tablename = %s
            """
            self.env.cr.execute(query, (table_name,))
            indexes = self.env.cr.fetchall()

            # Drop each embedding model index
            for index in indexes:
                if "emb_model_" in index[0]:
                    self.env.cr.execute(f"DROP INDEX IF EXISTS {index[0]}")
                    _logger.info(f"Dropped vector index {index[0]}")

        return True
