"""Tests for high-dimensional (>4000) embedding indexing and search.

pgvector caps ANN indexes at 2000 dims (vector) / 4000 dims (halfvec).
For larger MRL-trained embeddings (e.g. Qwen3-Embedding-8B = 4096) the
store indexes the leading SUBVECTOR_INDEX_DIMS dimensions via an
expression index and re-ranks candidates exactly on the full vector.
"""

import math
import random
from unittest.mock import patch

from odoo.sql_db import Cursor
from odoo.tests import TransactionCase, tagged

from ..models import llm_store_pgvector
from ..models.llm_store_pgvector import SUBVECTOR_INDEX_DIMS

DIMS = 4096


def _unit_vector(seed):
    rnd = random.Random(seed)
    vec = [rnd.uniform(-1.0, 1.0) for _ in range(DIMS)]
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


@tagged("post_install", "-at_install")
class TestSubvectorIndex(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.store = cls.env["llm.store"].create(
            {"name": "Test PgVector Store", "service": "pgvector"}
        )
        cls.provider = cls.env["llm.provider"].create(
            {
                "name": "Subvector Test Provider",
                "service": "openai",
                "api_base": "https://test.example.com/v1",
                "api_key": "sk-test",
            }
        )
        cls.embedding_model = cls.env["llm.model"].create(
            {
                "name": "subvector-test-embedding",
                "provider_id": cls.provider.id,
                "model_use": "embedding",
            }
        )
        cls.collection = cls.env["llm.knowledge.collection"].create(
            {
                "name": "Subvector Test Collection",
                "embedding_model_id": cls.embedding_model.id,
                "store_id": cls.store.id,
            }
        )
        cls.resource = cls.env["llm.resource"].create(
            {
                "name": "Subvector Test Resource",
                "model_id": cls.env["ir.model"]._get_id("llm.knowledge.collection"),
                "res_id": cls.collection.id,
                "collection_ids": [(4, cls.collection.id)],
            }
        )
        cls.chunks = cls.env["llm.knowledge.chunk"].create(
            [
                {
                    "resource_id": cls.resource.id,
                    "content": f"chunk {i}",
                    "sequence": i,
                }
                for i in range(5)
            ]
        )

    def _insert_vectors(self, vectors):
        self.store.pgvector_insert_vectors(
            self.collection.id, vectors, ids=self.chunks.ids
        )

    def test_index_created_with_subvector_expression(self):
        """>4000-dim embeddings get a subvector expression index (the plain
        halfvec cast is above the 4000-dim cap and must NOT be attempted as
        the final result)."""
        self._insert_vectors([_unit_vector(i) for i in range(5)])
        self.env.cr.execute(
            "SELECT indexdef FROM pg_indexes WHERE indexname = %s",
            (
                self.store._get_index_name(
                    "llm_knowledge_chunk_embedding", self.embedding_model.id
                ),
            ),
        )
        row = self.env.cr.fetchone()
        self.assertTrue(row, "no ANN index was created for 4096-dim embeddings")
        indexdef = row[0]
        self.assertIn(f"subvector(embedding, 1, {SUBVECTOR_INDEX_DIMS})", indexdef)
        self.assertIn(f"halfvec({SUBVECTOR_INDEX_DIMS})", indexdef)

    def test_search_returns_exact_ranked_results(self):
        """The two-stage search returns the true nearest neighbour first,
        with the exact full-vector score."""
        base = _unit_vector(42)
        near = list(base)
        near[0] += 0.01  # tiny perturbation → nearest neighbour of base
        vectors = [near] + [_unit_vector(100 + i) for i in range(4)]
        self._insert_vectors(vectors)

        results = self.store.pgvector_search_vectors(
            self.collection.id, base, limit=3, min_similarity=0.0
        )
        self.assertTrue(results)
        self.assertEqual(
            results[0]["id"],
            self.chunks[0].id,
            "nearest neighbour must rank first after exact rerank",
        )
        self.assertGreater(results[0]["score"], 0.99)
        # scores strictly ordered
        scores = [r["score"] for r in results]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_min_similarity_applies_to_exact_score(self):
        self._insert_vectors([_unit_vector(i) for i in range(5)])
        query = _unit_vector(9999)  # unrelated to all stored vectors
        results = self.store.pgvector_search_vectors(
            self.collection.id, query, limit=5, min_similarity=0.95
        )
        self.assertFalse(
            results, "random unit vectors must not pass a 0.95 similarity floor"
        )

    # -- perf ticket 2026-11-12: candidate stage must be able to use the index --
    def _record_search_sql(self, query, limit=3):
        """Run the two-stage search and return the executed candidate SQL."""
        seen = []
        original = Cursor.execute

        def recorder(cursor, sql, params=None, log_exceptions=True):
            text = sql.code if hasattr(sql, "code") else str(sql)
            if "subvector(e.embedding" in text and "ORDER BY" in text:
                seen.append((sql, params))
            return original(cursor, sql, params, log_exceptions)

        # the test collection is small: force the ANN path (C2 ranks small
        # collections exactly from their own chunks)
        with (
            patch.object(Cursor, "execute", autospec=True, side_effect=recorder),
            patch.object(llm_store_pgvector, "EXACT_SEARCH_MAX_CHUNKS", -1),
        ):
            results = self.store.pgvector_search_vectors(
                self.collection.id, query, limit=limit, min_similarity=0.0
            )
        self.assertEqual(len(seen), 1, "one two-stage query per search")
        return seen[0], results

    def test_candidate_stage_can_use_the_hnsw_index(self):
        """On intranettest the old query never used the subvector HNSW index
        (the ORDER BY operand came from a CTE and the stage joined the 13 GB
        chunk table): 372,162 exact distances, 94.7-117 s per attachment
        search (EXPLAIN ANALYZE 2026-11-12). With sequential scans and sorts
        disabled the planner must now be able to serve the candidate stage
        from the index.

        C2 (2026-12-02): the collection test is a semi-join on the chunk text
        index (vectors are keyed by text, not by chunk), so the plan does read
        the chunk table — through an index, never by a sequential scan. The
        old assertion "no llm_knowledge_chunk in the plan" encoded the
        chunk-keyed layout, not the requirement."""
        self._insert_vectors([_unit_vector(i) for i in range(5)])
        (sql, params), results = self._record_search_sql(_unit_vector(7))
        self.assertTrue(results)
        index_name = self.store._get_index_name(
            "llm_knowledge_chunk_embedding", self.embedding_model.id
        )
        # tiny test table: forbid the seq-scan and explicit-sort alternatives so
        # the plan shows whether the ORDER BY CAN be served by the index
        self.env.cr.execute("SET LOCAL enable_seqscan = off")
        self.env.cr.execute("SET LOCAL enable_sort = off")
        self.env.cr.execute(f"EXPLAIN {sql}", params)
        plan = "\n".join(row[0] for row in self.env.cr.fetchall())
        self.assertIn(index_name, plan)
        self.assertNotIn("Seq Scan on llm_knowledge_chunk ", plan.replace('"', ""))
        # the collection test of a candidate probes the chunk text index (9-pass F-W6)
        self.assertIn("llm_knowledge_chunk_content_md5_idx", plan)

    def test_collection_filter_excludes_other_collections(self):
        """A nearer vector of a resource outside the collection never appears
        — exact path and ANN path (C2: the filter is "a chunk with this text
        belongs to the collection")."""
        other = self.env["llm.knowledge.collection"].create(
            {
                "name": "Other Collection",
                "embedding_model_id": self.embedding_model.id,
                "store_id": self.store.id,
            }
        )
        stranger = self.env["llm.resource"].create(
            {
                "name": "Other Resource",
                "model_id": self.env["ir.model"]._get_id("llm.knowledge.collection"),
                "res_id": other.id,
                "collection_ids": [(4, other.id)],
            }
        )
        stranger_chunk = self.env["llm.knowledge.chunk"].create(
            {"resource_id": stranger.id, "content": "stranger", "sequence": 0}
        )
        base = _unit_vector(42)
        self._insert_vectors([_unit_vector(100 + i) for i in range(5)])
        self.store.pgvector_insert_vectors(other.id, [base], ids=stranger_chunk.ids)
        # random 4096-dim unit vectors have cosine ~0 (about half negative):
        # -1.0 keeps every candidate so only the collection filter decides
        for exact_max in (llm_store_pgvector.EXACT_SEARCH_MAX_CHUNKS, -1):
            with patch.object(llm_store_pgvector, "EXACT_SEARCH_MAX_CHUNKS", exact_max):
                results = self.store.pgvector_search_vectors(
                    self.collection.id, base, limit=5, min_similarity=-1.0
                )
            ids = [r["id"] for r in results]
            self.assertEqual(sorted(ids), sorted(self.chunks.ids))
            self.assertNotIn(stranger_chunk.id, ids)

    def test_search_leaves_the_session_hnsw_settings_unchanged(self):
        self._insert_vectors([_unit_vector(i) for i in range(5)])
        self.env.cr.execute("SET LOCAL hnsw.ef_search = 77")
        with patch.object(llm_store_pgvector, "EXACT_SEARCH_MAX_CHUNKS", -1):
            self.store.pgvector_search_vectors(
                self.collection.id, _unit_vector(3), limit=3, min_similarity=0.0
            )
        self.env.cr.execute("SHOW hnsw.ef_search")
        self.assertEqual(self.env.cr.fetchone()[0], "77")
        # the forced index order must not leak into the rest of the transaction
        self.env.cr.execute("SHOW enable_sort")
        self.assertEqual(self.env.cr.fetchone()[0], "on")
