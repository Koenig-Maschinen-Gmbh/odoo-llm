"""KOENIG fork: memory bounds of collection-level resource operations.

Memory-safety plan 2026-11-30 (rows M-O1–M-O3): collection 3 on intranettest
holds ≈ 481k resources / 6.17M chunks. ``embed_resources``, ``sync_resources``,
``process_resources``, ``_reset_ready_resources`` and
``_apply_default_settings_to_resources`` used to load the whole collection (or
every chunk of it, or every record of the domain) as one recordset. They now
walk the collection in id-keyset pages (``RESOURCE_BATCH``), embed in groups of
about ``EMBED_GROUP_CHUNKS`` chunks and look existing resources up once per
page. These tests shrink the constants and assert both the bound (no
recordset larger than one page/group, no per-record lookup) and the unchanged
functional result.
"""

from unittest.mock import patch

from odoo.tests import TransactionCase, tagged
from odoo.tools import mute_logger

from odoo.addons.llm_knowledge.models import llm_knowledge_collection as coll_module


@tagged("post_install", "-at_install")
class TestCollectionMemoryBatching(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # No provider/store addon is a dependency of llm_knowledge: register a
        # fake service so the selection accepts the fixture records.
        fake = [("fake", "Fake")]
        cls.startClassPatcher(
            patch.object(
                type(cls.env["llm.provider"]),
                "_get_available_services",
                lambda self: fake,
            )
        )
        cls.startClassPatcher(
            patch.object(
                type(cls.env["llm.store"]), "_get_available_services", lambda self: fake
            )
        )
        Collection = cls.env["llm.knowledge.collection"]
        cls.startClassPatcher(
            patch.object(type(Collection), "_initialize_store", lambda self: True)
        )
        cls.startClassPatcher(
            patch.object(
                type(cls.env["llm.store"]), "collection_exists", lambda self, cid: False
            )
        )
        cls.inserted = []
        cls.startClassPatcher(
            patch.object(
                type(Collection),
                "insert_vectors",
                lambda self, vectors, metadata=None, ids=None, **kw: (
                    cls.inserted.extend(ids)
                ),
            )
        )
        cls.provider = cls.env["llm.provider"].create(
            {"name": "Mem Provider", "service": "fake"}
        )
        cls.embed_model = cls.env["llm.model"].create(
            {
                "name": "mem-embed",
                "provider_id": cls.provider.id,
                "model_use": "embedding",
            }
        )
        cls.store = cls.env["llm.store"].create(
            {"name": "Mem Store", "service": "fake"}
        )
        cls.collection = Collection.create(
            {
                "name": "Mem Coll",
                "embedding_model_id": cls.embed_model.id,
                "store_id": cls.store.id,
            }
        )
        cls.Resource = cls.env["llm.resource"]
        cls.Chunk = cls.env["llm.knowledge.chunk"]
        cls.partner_model = cls.env["ir.model"]._get("res.partner")
        cls.partners = cls.env["res.partner"].create(
            [{"name": f"Mem Partner {i}"} for i in range(6)]
        )

    def setUp(self):
        super().setUp()
        self.inserted.clear()
        # embed_resources commits after every batch (job contract); a test must not.
        # (BaseCase replaces cr.commit on the cursor instance with a guard.)
        self.startPatcher(patch.object(self.env.cr, "commit", self.env.cr.flush))
        self.startPatcher(
            patch.object(
                type(self.embed_model),
                "embedding",
                lambda model, texts: [[0.1, 0.2] for _t in texts],
            )
        )

    def _resource(self, partner, state="chunked", chunks=3, collection=True):
        resource = self.Resource.create(
            {
                "name": partner.name,
                "model_id": self.partner_model.id,
                "res_id": partner.id,
                "collection_ids": [(4, self.collection.id)] if collection else [],
            }
        )
        if chunks:
            self.Chunk.create(
                [
                    {
                        "resource_id": resource.id,
                        "content": f"{partner.name} part {n}",
                        "sequence": n,
                    }
                    for n in range(chunks)
                ]
            )
        resource.state = state
        return resource

    def _spy(self, model, method):
        """Record ``(len(self), kwargs)`` of each call of ``model.method`` (original still runs)."""
        calls = []
        cls = type(model)
        original = getattr(cls, method)

        def spy(records, *args, **kwargs):
            result = original(records, *args, **kwargs)
            if records._name == model._name:
                size = len(result) if method == "search" else len(records)
                calls.append((size, dict(kwargs)))
            return result

        return calls, patch.object(cls, method, spy)

    # ------------------------------------------------------------------
    # M-O1 embed_resources
    # ------------------------------------------------------------------

    def test_embed_resources_groups_bound_chunk_loads(self):
        """Chunks are loaded per resource group, never the collection's full chunk set."""
        chunked = self.Resource.browse()
        for partner in self.partners[:5]:
            chunked |= self._resource(partner)
        ready = self._resource(self.partners[5], state="ready")
        target_chunks = set(chunked.chunk_ids.ids)

        calls, spy = self._spy(self.Chunk, "search")
        with (
            spy,
            patch.object(coll_module, "RESOURCE_BATCH", 2, create=True),
            patch.object(coll_module, "EMBED_GROUP_CHUNKS", 4, create=True),
        ):
            result = self.collection.embed_resources(batch_size=2)

        self.assertTrue(calls)
        # One group = resources until >= 4 chunks are reached → at most 2 resources x 3 chunks.
        self.assertLessEqual(max(size for size, _kw in calls), 6)
        self.assertEqual(set(self.inserted), target_chunks)
        self.assertEqual(len(self.inserted), 15)
        self.assertEqual(
            result, {"success": True, "processed_chunks": 15, "processed_resources": 5}
        )
        self.assertEqual(set(chunked.mapped("state")), {"ready"})
        self.assertEqual(ready.state, "ready")
        self.assertNotIn(ready.chunk_ids[0].id, self.inserted)

    def test_embed_resources_failed_batch_keeps_resource_chunked(self):
        """A failing embedding batch leaves only its resources chunked (unchanged behaviour)."""
        good = self._resource(self.partners[0], chunks=2)
        bad = self._resource(self.partners[1], chunks=2)
        bad_texts = set(bad.chunk_ids.mapped("content"))

        def embedding(model, texts):
            if bad_texts & set(texts):
                raise ValueError("upstream rejected")
            return [[0.1] for _t in texts]

        with patch.object(type(self.embed_model), "embedding", embedding):
            # batch_size=1: chunks are ordered "sequence, id", so larger batches mix both resources.
            result = self.collection.embed_resources(
                specific_resource_ids=[good.id, bad.id], batch_size=1
            )

        self.assertEqual(good.state, "ready")
        self.assertEqual(bad.state, "chunked")
        self.assertEqual(result["processed_resources"], 1)
        self.assertEqual(result["processed_chunks"], 2)

    # ------------------------------------------------------------------
    # M-O2 sync_resources
    # ------------------------------------------------------------------

    def test_sync_resources_pages_without_per_record_lookup(self):
        """Domain records are read in pages; existing resources are looked up once per page."""
        matching = self.partners[:5]
        in_coll = self._resource(matching[0], state="ready", chunks=0)
        outside = self._resource(matching[1], state="ready", chunks=0, collection=False)
        stale = self._resource(self.partners[5], state="ready", chunks=0)
        self.env["llm.knowledge.domain"].create(
            {
                "collection_id": self.collection.id,
                "model_id": self.partner_model.id,
                "domain": str([("id", "in", matching.ids)]),
            }
        )

        res_calls, res_spy = self._spy(self.Resource, "search")
        partner_calls, partner_spy = self._spy(self.env["res.partner"], "search")
        with (
            res_spy,
            partner_spy,
            patch.object(coll_module, "RESOURCE_BATCH", 2, create=True),
        ):
            self.collection.sync_resources()

        # No per-record limit=1 lookup (the old N+1).
        self.assertFalse([kw for _s, kw in res_calls if kw.get("limit") == 1])
        # Domain records come in pages of 2 (5 records → 3 non-empty pages).
        self.assertEqual(
            [size for size, _kw in partner_calls if _kw.get("limit") == 2][:3],
            [2, 2, 1],
        )
        self.assertLessEqual(max(size for size, _kw in res_calls), 2)
        resources = self.collection.resource_ids
        self.assertEqual(set(resources.mapped("res_id")), set(matching.ids))
        self.assertIn(in_coll, resources)
        self.assertIn(outside, resources)
        self.assertNotIn(stale, resources)
        self.assertTrue(stale.exists())
        self.assertEqual(len(resources), 5)
        self.assertEqual(set(resources.mapped("model_id").ids), {self.partner_model.id})

    # ------------------------------------------------------------------
    # M-O3 whole-collection operations
    # ------------------------------------------------------------------

    def test_reset_apply_and_process_are_batched(self):
        """Reset, settings apply and processing touch at most one page of resources per call."""
        resources = self.Resource.browse()
        for partner in self.partners[:5]:
            resources |= self._resource(partner, state="ready", chunks=1)

        write_calls, write_spy = self._spy(self.Resource, "write")
        with write_spy, patch.object(coll_module, "RESOURCE_BATCH", 2, create=True):
            count = self.collection._reset_ready_resources(
                success_message="Reset {count}"
            )
            self.collection.write({"default_chunk_size": 321})

        self.assertEqual(count, 5)
        self.assertEqual(set(resources.mapped("state")), {"chunked"})
        self.assertEqual(set(resources.mapped("target_chunk_size")), {321})
        self.assertTrue(write_calls)
        self.assertLessEqual(max(size for size, _kw in write_calls), 2)

        processed = []
        with (
            patch.object(
                type(self.Resource),
                "process_resource",
                lambda recs: processed.append(set(recs.ids)) or True,
            ),
            patch.object(coll_module, "RESOURCE_BATCH", 2, create=True),
        ):
            self.collection.process_resources()
        self.assertEqual([len(ids) for ids in processed], [2, 2, 1])
        self.assertEqual(set().union(*processed), set(resources.ids))

    # ------------------------------------------------------------------
    # 9-pass review 2026-11-30 (LLM-P1–P4, LLM-N1)
    # ------------------------------------------------------------------

    def _spy_searches(self):
        """Record every ORM search on resources and chunks (an x2many read of
        ``resource_ids`` / ``chunk_ids`` goes through ``_search``)."""
        calls = []
        patches = []
        for model in (self.Resource, self.Chunk):
            cls = type(model)
            original = cls._search

            def spy(records, *args, _original=original, **kwargs):
                calls.append(records._name)
                return _original(records, *args, **kwargs)

            patches.append(patch.object(cls, "_search", spy))
        return calls, patches

    def test_counts_do_not_load_resources_or_chunks(self):
        """LLM-P1: reading the counts (list, kanban, form stat buttons) runs
        no resource or chunk search — the old computes loaded every chunk id
        of the collection — and the counts equal the SQL counts."""
        for partner in self.partners[:3]:
            self._resource(partner, chunks=2)
        self._resource(self.partners[3], chunks=0)
        self._resource(self.partners[4], chunks=4, collection=False)
        self.env.invalidate_all()
        calls, patches = self._spy_searches()
        with patches[0], patches[1]:
            values = self.collection.read(["resource_count", "chunk_count"])[0]
        self.assertEqual(calls, [], "counts must not search resources or chunks")
        self.assertEqual(values["resource_count"], 4)
        self.assertEqual(values["chunk_count"], 6)
        self.assertNotIn("chunk_ids", self.collection._fields)
        arch = self.collection.get_view(
            self.env.ref("llm_knowledge.view_llm_knowledge_collection_form").id, "form"
        )["arch"]
        self.assertNotIn('name="resource_ids"', arch)
        self.assertNotIn('name="chunk_ids"', arch)

    def test_view_resources_action_uses_relational_domain(self):
        """LLM-P2: the action carries no id list."""
        for partner in self.partners[:2]:
            self._resource(partner, chunks=0)
        action = self.collection.action_view_resources()
        self.assertEqual(
            action["domain"], [("collection_ids", "=", self.collection.id)]
        )
        self.assertEqual(
            self.Resource.search_count(action["domain"]), self.collection.resource_count
        )

    def test_removed_resources_detected_exactly(self):
        """LLM-P3: removing one resource from the collection hands exactly
        that resource to the removal handler."""
        resources = self.Resource.browse()
        for partner in self.partners[:4]:
            resources |= self._resource(partner, chunks=0)
        removed = []
        with patch.object(
            type(self.collection),
            "_handle_removed_resources",
            lambda coll, ids: removed.append(list(ids)),
        ):
            self.collection.write({"resource_ids": [(3, resources[1].id)]})
        self.assertEqual(removed, [[resources[1].id]])

    def test_database_error_in_store_insert_rolls_back_only_its_batch(self):
        """LLM-P4: the first store insert fails with a database error; its
        resource stays chunked with an error message, the later batches embed
        and the other resource becomes ready."""
        good = self._resource(self.partners[0], chunks=2)
        bad = self._resource(self.partners[1], chunks=2)
        bad_first = bad.chunk_ids.sorted("id")[0].id
        inserted = []

        def insert_vectors(coll, vectors, metadata=None, ids=None, **kw):
            if bad_first in ids:
                coll.env.cr.execute("SELECT 1/0")
            inserted.extend(ids)

        with (
            patch.object(type(self.collection), "insert_vectors", insert_vectors),
            mute_logger(
                "odoo.sql_db",
                "odoo.addons.llm_knowledge.models.llm_knowledge_collection",
            ),
        ):
            result = self.collection.embed_resources(
                specific_resource_ids=[good.id, bad.id], batch_size=1
            )
        self.assertEqual(good.state, "ready")
        self.assertEqual(bad.state, "chunked")
        self.assertEqual(
            sorted(inserted), sorted(good.chunk_ids.ids + (bad.chunk_ids.ids[1:]))
        )
        self.assertEqual(result["processed_chunks"], 3)
        errors = self.collection.message_ids.filtered(
            lambda m: "Error processing batch" in (m.body or "")
        )
        self.assertEqual(len(errors), 1)
        self.env.cr.execute("SELECT 1")

    def test_reindex_without_store_posts_one_reset_message(self):
        """LLM-N1: the no-store branch of ``reindex_collection`` posted the
        reset message twice (once in ``_reset_ready_resources``)."""
        for partner in self.partners[:2]:
            self._resource(partner, state="ready", chunks=1)
        before = self.collection.message_ids
        # ``store_id`` is required; hide it for this call to reach the branch.
        with patch.object(type(self.collection), "store_id", False):
            self.collection.reindex_collection()
        new_messages = self.collection.message_ids - before
        resets = new_messages.filtered(lambda m: "Reset 2 resources" in (m.body or ""))
        self.assertEqual(len(resets), 1, new_messages.mapped("body"))
