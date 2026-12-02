"""KOENIG fork (rag-copy-dedup C2, 2026-12-02): one vector per distinct text.

Chunks with the same text share one vector per embedding model, the store
search returns one row per distinct text, the embedding run sends a text
once, and vectors no chunk uses are collected. Measured reason: on
intranettest 1,613,972 attachment vectors held 699,713 distinct texts, and
identical copies filled the candidate list (12 probe questions: 41 of 96
results were distinct passages).
"""

import importlib.util
import math
import os
import random
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from odoo.addons.llm_knowledge.models.llm_knowledge_chunk import content_hash

from ..models import llm_store_pgvector

DIMS = 4096


def _unit_vector(seed):
    rnd = random.Random(seed)
    vec = [rnd.uniform(-1.0, 1.0) for _ in range(DIMS)]
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


@tagged("post_install", "-at_install")
class TestSharedTextVectors(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.store = cls.env["llm.store"].create(
            {"name": "C2 Store", "service": "pgvector", "pgvector_index_method": "hnsw"}
        )
        provider = cls.env["llm.provider"].create(
            {
                "name": "C2 Provider",
                "service": "openai",
                "api_base": "https://test.example.com/v1",
                "api_key": "sk-test",
            }
        )
        cls.model = cls.env["llm.model"].create(
            {
                "name": "c2-embedding",
                "provider_id": provider.id,
                "model_use": "embedding",
            }
        )
        cls.Collection = cls.env["llm.knowledge.collection"]
        cls.collection = cls._collection("C2 A")
        cls.other = cls._collection("C2 B")
        cls.Chunk = cls.env["llm.knowledge.chunk"]
        cls.Embedding = cls.env["llm.knowledge.chunk.embedding"]

    @classmethod
    def _collection(cls, name):
        return cls.Collection.create(
            {"name": name, "embedding_model_id": cls.model.id, "store_id": cls.store.id}
        )

    def _resource(self, collection, name="doc"):
        # one source record per resource: (model_id, res_id) is unique on llm.resource
        partner = self.env["res.partner"].create({"name": name})
        return self.env["llm.resource"].create(
            {
                "name": name,
                "model_id": self.env["ir.model"]._get_id("res.partner"),
                "res_id": partner.id,
                "collection_ids": [(4, collection.id)],
            }
        )

    def _chunks(self, resource, texts):
        return self.Chunk.create(
            [
                {"resource_id": resource.id, "content": text, "sequence": i}
                for i, text in enumerate(texts)
            ]
        )

    def _vectors_of(self, text):
        return self.Embedding.search(
            [
                ("content_hash", "=", content_hash(text)),
                ("embedding_model_id", "=", self.model.id),
            ]
        )

    # -- key ------------------------------------------------------------------
    def test_python_key_equals_postgres_md5(self):
        """The Python key and the SQL expression of the chunk index agree, also
        for non-ASCII text (the vector lookup joins on md5(content))."""
        text = "Größe Ä x — 3 µm\nSicherheitsrelais"
        self.env.cr.execute("SELECT md5(%s)", (text,))
        self.assertEqual(content_hash(text), self.env.cr.fetchone()[0])

    def test_chunk_text_index_exists(self):
        self.env.cr.execute(
            "SELECT indexdef FROM pg_indexes WHERE indexname = 'llm_knowledge_chunk_content_md5_idx'"
        )
        row = self.env.cr.fetchone()
        self.assertTrue(row)
        self.assertIn("md5(content)", row[0])

    # -- insert ---------------------------------------------------------------
    def test_same_text_on_two_resources_stores_one_vector(self):
        first = self._chunks(self._resource(self.collection, "a"), ["shared text"])
        second = self._chunks(self._resource(self.collection, "b"), ["shared text"])
        self.store.pgvector_insert_vectors(
            self.collection.id,
            [_unit_vector(1), _unit_vector(1)],
            ids=(first | second).ids,
        )
        self.assertEqual(len(self._vectors_of("shared text")), 1)

    def test_insert_replaces_the_vector_of_a_text(self):
        chunk = self._chunks(self._resource(self.collection), ["replace me"])
        self.store.pgvector_insert_vectors(
            self.collection.id, [_unit_vector(1)], ids=chunk.ids
        )
        self.store.pgvector_insert_vectors(
            self.collection.id, [_unit_vector(2)], ids=chunk.ids
        )
        vector = self._vectors_of("replace me")
        self.assertEqual(len(vector), 1)
        self.assertAlmostEqual(float(vector.embedding[0]), _unit_vector(2)[0], places=5)

    def test_known_content_hashes(self):
        chunk = self._chunks(self._resource(self.collection), ["known", "unknown"])
        self.store.pgvector_insert_vectors(
            self.collection.id, [_unit_vector(1)], ids=chunk[:1].ids
        )
        known = self.store.pgvector_known_content_hashes(
            self.collection.id, {content_hash("known"), content_hash("unknown")}
        )
        self.assertEqual(known, {content_hash("known")})

    # -- embedding run --------------------------------------------------------
    def test_embedding_run_sends_each_text_once(self):
        """Two chunks with one text and a text that already has a vector: the
        model gets only the one new text, and every chunk counts as embedded."""
        old = self._chunks(self._resource(self.collection, "old"), ["already embedded"])
        self.store.pgvector_insert_vectors(
            self.collection.id, [_unit_vector(1)], ids=old.ids
        )
        chunks = self._chunks(
            self._resource(self.collection, "new"),
            ["new text", "new text", "already embedded"],
        )
        sent = []

        def fake_embedding(model, texts):
            sent.append(list(texts))
            return [_unit_vector(7) for _ in texts]

        with patch.object(
            type(self.model), "embedding", autospec=True, side_effect=fake_embedding
        ):
            self.collection._embed_chunk_batch(chunks)
        self.assertEqual(sent, [["new text"]])
        self.assertEqual(len(self._vectors_of("new text")), 1)

    def test_embedding_run_without_new_text_makes_no_call(self):
        old = self._chunks(self._resource(self.collection, "old"), ["only copy"])
        self.store.pgvector_insert_vectors(
            self.collection.id, [_unit_vector(1)], ids=old.ids
        )
        copy = self._chunks(self._resource(self.collection, "copy"), ["only copy"])
        with patch.object(type(self.model), "embedding", autospec=True) as embedding:
            self.collection._embed_chunk_batch(copy)
        embedding.assert_not_called()

    # -- search ---------------------------------------------------------------
    def _seed_search(self):
        """Text "near" on three resources of the collection, two other texts,
        and a nearer text that only another collection holds."""
        base = _unit_vector(42)
        near = list(base)
        near[0] += 0.01
        copies = self.Chunk
        for name in ("m1", "m2", "m3"):
            copies |= self._chunks(self._resource(self.collection, name), ["near"])
        rest = self._chunks(self._resource(self.collection, "rest"), ["far 1", "far 2"])
        self.store.pgvector_insert_vectors(
            self.collection.id,
            [near, near, near, _unit_vector(5), _unit_vector(6)],
            ids=(copies | rest).ids,
        )
        stranger = self._chunks(self._resource(self.other, "stranger"), ["stranger"])
        self.store.pgvector_insert_vectors(self.other.id, [base], ids=stranger.ids)
        return base, copies, rest, stranger

    def _assert_distinct_results(self, results, base, copies, rest, stranger):
        hashes = [r["metadata"]["content_hash"] for r in results]
        self.assertEqual(len(hashes), len(set(hashes)), "one row per distinct text")
        self.assertEqual(
            results[0]["id"], min(copies.ids), "smallest chunk id of the text"
        )
        self.assertEqual(results[0]["metadata"]["content_hash"], content_hash("near"))
        self.assertEqual(
            sorted(r["id"] for r in results), sorted([min(copies.ids)] + rest.ids)
        )
        self.assertNotIn(stranger.id, [r["id"] for r in results])

    def test_exact_search_returns_distinct_texts_of_the_collection(self):
        base, copies, rest, stranger = self._seed_search()
        results = self.store.pgvector_search_vectors(
            self.collection.id, base, limit=10, min_similarity=-1.0
        )
        self._assert_distinct_results(results, base, copies, rest, stranger)

    def test_ann_search_returns_distinct_texts_of_the_collection(self):
        base, copies, rest, stranger = self._seed_search()
        with patch.object(llm_store_pgvector, "EXACT_SEARCH_MAX_CHUNKS", -1):
            results = self.store.pgvector_search_vectors(
                self.collection.id, base, limit=10, min_similarity=-1.0
            )
        self._assert_distinct_results(results, base, copies, rest, stranger)

    def test_ann_search_above_250_candidates_does_not_fail(self):
        """4 × 300 candidates used to set hnsw.ef_search = 1200, above
        pgvector's maximum 1000: the query failed and the search returned
        nothing ("4000 is outside the valid range", probe 2026-12-02)."""
        base, copies, rest, stranger = self._seed_search()
        with patch.object(llm_store_pgvector, "EXACT_SEARCH_MAX_CHUNKS", -1):
            results = self.store.pgvector_search_vectors(
                self.collection.id, base, limit=300, min_similarity=-1.0
            )
        self.assertEqual(len(results), 3)

    # -- deletion -------------------------------------------------------------
    def test_vector_survives_while_another_collection_uses_the_text(self):
        mine = self._chunks(self._resource(self.collection, "mine"), ["both"])
        theirs = self._chunks(self._resource(self.other, "theirs"), ["both"])
        self.store.pgvector_insert_vectors(
            self.collection.id, [_unit_vector(1)], ids=mine.ids
        )
        self.store.pgvector_delete_vectors(self.collection.id, mine.ids)
        self.assertEqual(
            len(self._vectors_of("both")), 1, "still used by the other collection"
        )
        self.store.pgvector_delete_vectors(self.other.id, theirs.ids)
        self.assertEqual(
            len(self._vectors_of("both")), 1, "chunk 'mine' still in collection A"
        )
        mine.resource_id.write({"collection_ids": [(3, self.collection.id)]})
        theirs.resource_id.write({"collection_ids": [(3, self.other.id)]})
        self.store._pgvector_gc_vectors(self.model.id)
        self.assertFalse(self._vectors_of("both"))

    def test_gc_removes_vectors_left_by_database_cascades(self):
        """Deleting a resource removes its chunks by ON DELETE CASCADE, which no
        Python hook sees; the collector removes the orphan vector, and keeps a
        vector a remaining chunk still uses."""
        gone = self._chunks(self._resource(self.collection, "gone"), ["orphan", "kept"])
        stays = self._chunks(self._resource(self.collection, "stays"), ["kept"])
        self.store.pgvector_insert_vectors(
            self.collection.id, [_unit_vector(1), _unit_vector(2)], ids=gone.ids
        )
        gone.resource_id.unlink()
        self.assertEqual(self.store._pgvector_gc_vectors(), 1)
        self.assertFalse(self._vectors_of("orphan"))
        self.assertEqual(len(self._vectors_of("kept")), 1)
        self.assertTrue(stays.exists())

    def test_rechunk_keeps_vectors_of_unchanged_texts(self):
        """A re-chunk deletes the old chunks before it creates the new ones; the
        vectors of texts the new chunks repeat stay, so the embedding run sends
        nothing again (9-pass A-F-I6: they used to be collected and re-embedded).
        A text that really disappeared goes at commit (precommit), and the
        search never returns it in between (it has no chunk in the collection)."""
        resource = self._resource(self.collection, "rechunk")
        resource.write({"content": "Unchanged first sentence.", "chunker": "default"})
        resource._chunk_default()
        old = resource.chunk_ids
        self.assertEqual(old.mapped("content"), ["Unchanged first sentence."])
        self.store.pgvector_insert_vectors(
            self.collection.id, [_unit_vector(1)], ids=old.ids
        )
        vector = self._vectors_of("Unchanged first sentence.")

        resource._chunk_default()  # same content: new chunk rows, same text
        self.env.cr.precommit.run()  # what the commit runs
        self.assertFalse(old.exists())
        self.assertEqual(self._vectors_of("Unchanged first sentence."), vector)
        with patch.object(type(self.model), "embedding", autospec=True) as embedding:
            self.collection._embed_chunk_batch(resource.chunk_ids)
        embedding.assert_not_called()

        resource.write({"content": "A different sentence."})
        resource._chunk_default()
        self.assertEqual(
            self._vectors_of("Unchanged first sentence."), vector, "until the commit"
        )
        results = self.store.pgvector_search_vectors(
            self.collection.id, _unit_vector(1), limit=10, min_similarity=-1.0
        )
        self.assertNotIn(
            content_hash("Unchanged first sentence."),
            [r["metadata"]["content_hash"] for r in results],
            "an orphan vector is never a search result",
        )
        self.env.cr.precommit.run()
        self.assertFalse(self._vectors_of("Unchanged first sentence."))

    def test_delete_collection_keeps_the_index_of_a_shared_model(self):
        """Another collection of the store uses the model: the model's ANN
        index stays (it used to be dropped on every collection delete)."""
        chunk = self._chunks(self._resource(self.collection), ["indexed"])
        self.store.pgvector_insert_vectors(
            self.collection.id, [_unit_vector(1)], ids=chunk.ids
        )
        index = self.store._get_index_name(
            "llm_knowledge_chunk_embedding", self.model.id
        )
        self.store.pgvector_delete_collection(self.collection.id)
        self.env.cr.execute("SELECT 1 FROM pg_indexes WHERE indexname = %s", (index,))
        self.assertTrue(self.env.cr.fetchone())

    # -- llm.knowledge.chunk.search (the ORM entry point) ---------------------
    def _chunk_search(self, base, **context):
        return self.Chunk.with_context(**context).search(
            args=[("embedding", "=", "near")],
            limit=10,
            collection_id=self.collection.id,
            query_vector=base,
            query_min_similarity=-1.0,
        )

    def test_chunk_search_expands_copies_by_default(self):
        """Callers that do not know about shared vectors get every copy, as when
        each copy had its own identical vector (best text first, chunk id order)."""
        base, copies, rest, _stranger = self._seed_search()
        found = self._chunk_search(base)
        self.assertEqual(found[:3].ids, copies.ids)
        self.assertEqual(sorted(found[3:].ids), sorted(rest.ids))

    def test_chunk_search_distinct_on_request(self):
        base, copies, rest, _stranger = self._seed_search()
        found = self._chunk_search(base, llm_vector_distinct_texts=True)
        self.assertEqual(found[:1].ids, [min(copies.ids)])
        self.assertEqual(sorted(found.ids), sorted([min(copies.ids)] + rest.ids))

    def test_cron_resets_ready_resources_missing_a_vector(self):
        """A ready resource whose chunk text lost its vector (collector and
        embedding run raced) goes back to chunked; a complete one stays ready."""
        complete = self._resource(self.collection, "complete")
        broken = self._resource(self.collection, "broken")
        good = self._chunks(complete, ["has vector"])
        self._chunks(broken, ["lost vector"])
        self.store.pgvector_insert_vectors(
            self.collection.id, [_unit_vector(1)], ids=good.ids
        )
        (complete | broken).write({"state": "ready"})
        self.env["llm.store"]._cron_gc_orphan_vectors()
        self.assertEqual(complete.state, "ready")
        self.assertEqual(broken.state, "chunked")

    # -- 9-pass fixes (2026-12-02) --------------------------------------------

    def test_operator_other_than_cosine_is_refused(self):
        """The operator is written into SQL: anything but ``<=>`` raises before any
        SQL runs (F-C1)."""
        with self.assertRaises(UserError):
            self.store.pgvector_search_vectors(
                self.collection.id, _unit_vector(1), query_operator="<=> NULL) --"
            )

    def test_injected_context_operator_never_reaches_sql(self):
        """A client context ``search_vector_operator`` through a sudo caller: no
        rows, the failure is reported to degradation-aware callers."""
        base, _copies, _rest, _stranger = self._seed_search()
        self.Chunk._pop_embedding_search_errors()
        found = self._chunk_search(base, search_vector_operator="<-> NULL) --")
        self.assertFalse(found)
        errors = self.Chunk._pop_embedding_search_errors()
        self.assertEqual(
            [f["collection"] for f in errors["store_failed"]], [self.collection.name]
        )

    def test_second_page_of_a_vector_search(self):
        """offset + limit: page 2 holds the 3rd and 4th result (LK-C2-3)."""
        base, _copies, _rest, _stranger = self._seed_search()
        full = self._chunk_search(base)
        page = self.Chunk.search(
            args=[("embedding", "=", "near")],
            limit=2,
            offset=2,
            collection_id=self.collection.id,
            query_vector=base,
            query_min_similarity=-1.0,
        )
        self.assertEqual(page.ids, full[2:4].ids)

    def test_expansion_reads_at_most_limit_copies(self):
        """A text on 3 chunks, limit 2: two rows, the first two copies (LK-C2-1)."""
        base, copies, _rest, _stranger = self._seed_search()
        found = self.Chunk.search(
            args=[("embedding", "=", "near")],
            limit=2,
            collection_id=self.collection.id,
            query_vector=base,
            query_min_similarity=-1.0,
        )
        self.assertEqual(found.ids, copies[:2].ids)

    def test_unlimited_search_on_a_large_collection(self):
        """limit None on a collection above the exact threshold ranks exactly
        instead of failing (F-I7)."""
        base, _copies, rest, _stranger = self._seed_search()
        with patch.object(llm_store_pgvector, "EXACT_SEARCH_MAX_CHUNKS", -1):
            rows = self.store.pgvector_search_vectors(
                self.collection.id, base, limit=None, min_similarity=-1.0
            )
        self.assertEqual(len(rows), 1 + len(rest))

    def test_reset_skips_resources_not_written_recently(self):
        """Only recently embedded resources are checked (F-W3): an old ready
        resource without a vector is left alone."""
        old = self._resource(self.collection, "old")
        self._chunks(old, ["old text without vector"])
        old.write({"state": "ready"})
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE llm_resource SET write_date = now() at time zone 'UTC' - interval '10 days' WHERE id = %s",
            (old.id,),
        )
        old.invalidate_recordset()
        self.store._pgvector_reset_resources_missing_vectors()
        self.assertEqual(old.state, "ready")

    def test_pre_migration_keeps_one_vector_per_text(self):
        """The 18.0.1.5.0 pre-migration on an old-shape table (one row per chunk)
        in a scratch schema: the lowest id per (text, model) survives, rows
        without a vector go, the text key and the unique constraint exist
        (F-W7/F3). The schema and search_path roll back with the test."""
        res = self._resource(self.collection, "mig")
        c1, c2, c3 = self._chunks(res, ["mig shared", "mig shared", "mig single"])
        self.env.flush_all()
        cr = self.env.cr
        cr.execute("CREATE SCHEMA c2mig")
        cr.execute("SET LOCAL search_path = c2mig, public")
        cr.execute(
            """
            CREATE TABLE llm_knowledge_chunk_embedding (
                id serial PRIMARY KEY, chunk_id integer, resource_id integer,
                embedding_model_id integer, embedding vector,
                create_uid integer, create_date timestamp, write_uid integer, write_date timestamp
            )
            """
        )
        vec = str(_unit_vector(5)[:3])
        rows = [(c2.id, vec), (c1.id, vec), (c3.id, vec), (c3.id, None)]
        for chunk_id, embedding in rows:
            cr.execute(
                "INSERT INTO llm_knowledge_chunk_embedding (chunk_id, resource_id, embedding_model_id, embedding)"
                " VALUES (%s, %s, %s, %s::vector)",
                (chunk_id, res.id, self.model.id, embedding),
            )
        spec = importlib.util.spec_from_file_location(
            "c2_pre_migrate",
            os.path.join(
                os.path.dirname(__file__),
                "..",
                "migrations",
                "18.0.1.5.0",
                "pre-migrate.py",
            ),
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.migrate(cr, "18.0.1.4.1")
        cr.execute(
            "SELECT id, content_hash FROM llm_knowledge_chunk_embedding ORDER BY id"
        )
        # ids 1 (c2, "mig shared") and 3 (c3) survive; id 2 duplicates id 1's text, id 4 has no vector
        self.assertEqual(
            cr.fetchall(),
            [(1, content_hash("mig shared")), (3, content_hash("mig single"))],
        )
        cr.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = 'c2mig' AND table_name = 'llm_knowledge_chunk_embedding'"
        )
        columns = {row[0] for row in cr.fetchall()}
        self.assertNotIn("chunk_id", columns)
        self.assertIn("content_hash", columns)
        cr.execute(
            "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace"
            " WHERE n.nspname = 'c2mig' AND c.conname = 'llm_knowledge_chunk_embedding_unique_text_embedding_model'"
        )
        self.assertEqual(cr.fetchone()[0], "UNIQUE (content_hash, embedding_model_id)")

    # -- post-deploy fix (2026-12-02): forced HNSW order ---------------------

    def test_ann_settings_force_the_hnsw_order_with_a_small_ef_search(self):
        """HNSW store: ef_search stays at ``HNSW_EF_SEARCH_ANN`` for large
        candidate counts (the iterative scan delivers the rest) and sorting is
        off, so only the HNSW index can produce the candidate order. An IVFFlat
        store keeps the planner's choice (its scan can return fewer rows)."""
        settings = self.store._pgvector_ann_settings(4000)
        self.assertEqual(
            settings["hnsw.ef_search"], str(llm_store_pgvector.HNSW_EF_SEARCH_ANN)
        )
        self.assertEqual(settings["hnsw.iterative_scan"], "relaxed_order")
        self.assertEqual(settings["enable_sort"], "off")
        self.assertEqual(self.store._pgvector_ann_settings(40)["hnsw.ef_search"], "40")
        ivf = self.env["llm.store"].create(
            {
                "name": "C2 IVF",
                "service": "pgvector",
                "pgvector_index_method": "ivfflat",
            }
        )
        self.assertEqual(ivf._pgvector_ann_settings(4000)["enable_sort"], "on")

    def test_ann_search_uses_the_hnsw_index_under_its_own_settings(self):
        """The plan of the candidate stage under ONLY the search's own settings
        reads the HNSW index for a large candidate count (intranettest: the
        planner chose a parallel scan + sort of all 776k vectors from LIMIT 640
        before ``enable_sort = off``), and the ANN path still returns the
        collection's texts."""
        base, _copies, rest, _stranger = self._seed_search()
        captured = []
        real_execute = type(self.env.cr).execute

        def spy(cr, query, params=None, *args, **kwargs):
            if isinstance(query, str) and "WITH candidates AS MATERIALIZED" in query:
                captured.append((query, params))
            return real_execute(cr, query, params, *args, **kwargs)

        with (
            patch.object(llm_store_pgvector, "EXACT_SEARCH_MAX_CHUNKS", -1),
            patch.object(type(self.env.cr), "execute", spy),
        ):
            rows = self.store.pgvector_search_vectors(
                self.collection.id, base, limit=200, min_similarity=-1.0
            )
        self.assertEqual(len(rows), 1 + len(rest))
        self.env.cr.execute("SHOW enable_sort")
        self.assertEqual(self.env.cr.fetchone()[0], "on")
        (query, params) = captured[0]
        for name, value in self.store._pgvector_ann_settings(800).items():
            self.env.cr.execute("SELECT set_config(%s, %s, true)", (name, value))
        self.env.cr.execute(f"EXPLAIN {query}", params)
        plan = "\n".join(row[0] for row in self.env.cr.fetchall())
        index_name = self.store._get_index_name(
            "llm_knowledge_chunk_embedding", self.model.id
        )
        self.assertIn(index_name, plan)
        self.assertNotIn(
            "Seq Scan on llm_knowledge_chunk_embedding", plan.replace('"', "")
        )
