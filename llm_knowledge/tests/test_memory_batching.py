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

import importlib.util
import os
import re
from unittest.mock import patch

from odoo.exceptions import AccessError
from odoo.sql_db import Cursor
from odoo.tests import TransactionCase, tagged
from odoo.tools import SQL, mute_logger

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

    # ------------------------------------------------------------------
    # 9-pass review 2026-11-30, wave 2 (LLM-P5–P9)
    # ------------------------------------------------------------------

    def test_embed_resources_embeds_every_collection(self):
        """LLM-P5: a call on two collections embeds both (the ``return``
        inside the loop stopped after the first) and sums the results."""
        second = self.env["llm.knowledge.collection"].create(
            {
                "name": "Mem Coll 2",
                "embedding_model_id": self.embed_model.id,
                "store_id": self.store.id,
            }
        )
        first_res = self._resource(self.partners[0], chunks=2)
        second_res = self._resource(self.partners[1], chunks=3, collection=False)
        second_res.collection_ids = [(4, second.id)]
        result = (self.collection | second).embed_resources()
        self.assertEqual(
            sorted(self.inserted),
            sorted(first_res.chunk_ids.ids + second_res.chunk_ids.ids),
        )
        self.assertEqual(first_res.state, "ready")
        self.assertEqual(second_res.state, "ready")
        self.assertEqual(
            result, {"success": True, "processed_chunks": 5, "processed_resources": 2}
        )

    def test_removed_resources_batched_store_call_and_one_message(self):
        """LLM-P6: removing three resources → one ``delete_vectors`` call with
        all their chunk ids and one collection message (was two messages and
        one store call per resource)."""
        resources = self.Resource.browse()
        for partner in self.partners[:3]:
            resources |= self._resource(partner, state="ready", chunks=2)
        deleted = []
        before = self.collection.message_ids
        with (
            patch.object(
                type(self.env["llm.store"]),
                "collection_exists",
                lambda store, cid: True,
            ),
            patch.object(
                type(self.collection),
                "delete_vectors",
                lambda coll, ids=None, **kw: deleted.append(sorted(ids)),
            ),
        ):
            self.collection.write({"resource_ids": [(3, rid) for rid in resources.ids]})
        self.assertEqual(deleted, [sorted(resources.chunk_ids.ids)])
        self.assertEqual(len(self.collection.message_ids - before), 1)
        self.assertEqual(set(resources.mapped("state")), {"chunked"})
        self.assertFalse(
            resources.mapped("message_ids").filtered(
                lambda m: "Vectors removed" in (m.body or "")
            )
        )

    def test_embedding_domain_does_not_change_env_context(self):
        """LLM-P7: ``search_count`` with an ``embedding`` clause neither
        writes the search term into the environment's context nor counts
        every chunk."""
        self._resource(self.partners[0], chunks=3)
        Chunk = self.Chunk
        with patch.object(
            type(Chunk), "search", lambda model, domain, *a, **kw: model.browse()
        ):
            count = Chunk.search_count([("embedding", "=", "roller")])
        self.assertEqual(count, 0)
        self.assertNotIn("_embedding_search_term", Chunk.env.context)
        self.assertNotIn("_embedding_search_term", self.env.context)
        self.assertGreater(Chunk.search_count([]), 0, "plain counts still work")

    def test_domain_filter_with_uid_syncs(self):
        """LLM-P8: a domain-widget domain using ``uid`` evaluates."""
        partner = self.env["res.partner"].create({"name": "Mem Uid Partner"})
        self.env["llm.knowledge.domain"].create(
            {
                "collection_id": self.collection.id,
                "model_id": self.partner_model.id,
                "domain": f"[('create_uid', '=', uid), ('id', '=', {partner.id})]",
            }
        )
        self.collection.sync_resources()
        self.assertEqual(self.collection.resource_ids.mapped("res_id"), [partner.id])

    def test_resource_create_applies_settings_in_one_write_per_collection(self):
        """LLM-P9: creating many resources in a collection writes the
        collection's chunk settings once, not once per resource."""
        self.collection.write({"default_chunk_size": 321, "default_chunk_overlap": 12})
        writes, spy = self._spy(self.Resource, "write")
        with spy:
            resources = self.Resource.create(
                [
                    {
                        "name": partner.name,
                        "model_id": self.partner_model.id,
                        "res_id": partner.id,
                        "collection_ids": [(4, self.collection.id)],
                    }
                    for partner in self.partners
                ]
            )
        settings_writes = [size for size, _kw in writes if size == len(self.partners)]
        self.assertEqual(settings_writes, [len(self.partners)])
        self.assertFalse([size for size, _kw in writes if size == 1], writes)
        self.assertEqual(set(resources.mapped("target_chunk_size")), {321})
        self.assertEqual(set(resources.mapped("target_chunk_overlap")), {12})

    def test_collection_list_and_kanban_do_not_count_chunks(self):
        """J1-7 (2026-11-30): the chunk count is one SQL count over every
        chunk of the collection (19.8 s cold on intranettest for the list);
        it is shown on the form only, never per list/kanban row."""
        Collection = self.env["llm.knowledge.collection"]
        for view_type in ("list", "kanban"):
            with self.subTest(view_type=view_type):
                arch = Collection.get_view(view_type=view_type)["arch"]
                self.assertNotIn('name="chunk_count"', arch)
        form = Collection.get_view(view_type="form")["arch"]
        self.assertIn('name="chunk_count"', form)

    def test_chunk_drill_down_is_ordered_by_the_resource_index(self):
        """U38 (2026-12-01): the collection's Chunks button opened a list sorted
        "sequence, id" (the handle widget's default) — no index, so PostgreSQL
        sorted every chunk of the collection (13-15 s in the browser for 80 of
        the 6.17M chunks of "Koenig Attachments" on intranettest).

        The first fix ("resource_id, sequence, id") was wrong and this test
        only checked the arch text: the ORM orders a many2one by the comodel's
        ``_order`` (llm.resource: "id desc"), so it still joined llm_resource
        and sorted without the index (14.8 s, same probe). The test now runs
        the client's own call — ``web_search_read`` with the view's
        default_order — and asserts the SQL it generates: ordered by the
        chunk's ``resource_id`` column (index), no join on llm_resource."""
        action = self.collection.action_view_chunks()
        self.assertEqual(
            action["domain"], [("collection_ids", "=", self.collection.id)]
        )
        arch = self.Chunk.get_view(view_type="list")["arch"]
        orders = re.findall(r'default_order="([^"]*)"', arch)
        self.assertEqual(len(orders), 1, "the chunk list sets a default_order")
        spec = {
            "name": {},
            "resource_id": {"fields": {"display_name": {}}},
            "sequence": {},
            "collection_ids": {"fields": {"display_name": {}}},
        }
        queries = []
        original = Cursor.execute

        def spy(cr, query, params=None, log_exceptions=True):
            queries.append(query.code if isinstance(query, SQL) else str(query))
            return original(cr, query, params, log_exceptions)

        with patch.object(Cursor, "execute", spy):
            self.Chunk.web_search_read(
                action["domain"], spec, limit=80, order=orders[0], count_limit=10001
            )
        page = [
            q
            for q in queries
            if q.startswith('SELECT "llm_knowledge_chunk"."id"') and "ORDER BY" in q
        ]
        self.assertEqual(len(page), 1, queries)
        self.assertNotIn('JOIN "llm_resource"', page[0])
        order_by = page[0].split("ORDER BY", 1)[1]
        self.assertRegex(order_by, r'^\s*"llm_knowledge_chunk"\."resource_id"\s+DESC')
        # The order's first key must be an indexed column.
        self.assertTrue(self.Chunk._fields["resource_id"].index)

    def test_resource_side_removal_is_grouped_by_collection(self):
        """J1-8 (2026-11-30): taking three resources out of a collection from
        the resource side hands them to the collection in ONE call (was one
        store delete and one message per resource)."""
        resources = self.Resource.browse()
        for partner in self.partners[:3]:
            resources |= self._resource(partner, chunks=0)
        calls = []
        with patch.object(
            type(self.collection),
            "_handle_removed_resources",
            lambda coll, ids: calls.append((coll.id, sorted(ids))),
        ):
            resources.write({"collection_ids": [(3, self.collection.id)]})
        self.assertEqual(calls, [(self.collection.id, sorted(resources.ids))])

    def test_vector_list_page_and_count_embed_once(self):
        """J1-9 (2026-11-30): a list view fetches (``search_fetch``) and counts
        (``search_count``) with the same embedding clause; the query vector is
        computed once per model and request."""
        self._resource(self.partners[0], state="ready", chunks=2)
        calls = []

        def embedding(model, texts):
            calls.append(texts)
            return [[0.1, 0.2]]

        domain = [("embedding", "=", "roller")]
        with (
            patch.object(type(self.embed_model), "embedding", embedding),
            patch.object(
                type(self.collection), "search_vectors", lambda coll, **kw: []
            ),
        ):
            self.Chunk.search_fetch(domain, ["content"], limit=80)
            self.Chunk.search_count(domain)
        self.assertEqual(calls, ["roller"], "one embedding call for page + count")

    # ------------------------------------------------------------------
    # U4 (2026-11-30): stored chunk count — the form counted every chunk of
    # the collection on each open (6,174,878 for collection 3: 19.2 s cold)
    # ------------------------------------------------------------------

    def _real(self, collection=None):
        collection = collection or self.collection
        self.env.flush_all()
        self.env.cr.execute(
            """
            SELECT count(*) FROM llm_knowledge_resource_collection_rel rel
              JOIN llm_knowledge_chunk c ON c.resource_id = rel.resource_id
             WHERE rel.collection_id = %s
            """,
            [collection.id],
        )
        return self.env.cr.fetchone()[0]

    def _stored(self, collection=None):
        collection = collection or self.collection
        collection.invalidate_recordset(["chunk_count"])
        return collection.chunk_count

    def test_form_read_counts_no_chunks(self):
        """Opening the form reads the stored count: no query touches
        llm_knowledge_chunk."""
        for partner in self.partners[:3]:
            self._resource(partner, chunks=2)
        form_fields = list(
            self.collection.get_views([(False, "form")])["models"][
                "llm.knowledge.collection"
            ]["fields"]
        )
        self.env.flush_all()
        self.env.invalidate_all()
        queries = []
        original = Cursor.execute

        def spy(cr, query, params=None, log_exceptions=True):
            queries.append(str(query))
            return original(cr, query, params, log_exceptions)

        with patch.object(Cursor, "execute", spy):
            values = self.collection.read(form_fields)[0]
        self.assertEqual(values["chunk_count"], 6)
        self.assertFalse(
            [q for q in queries if "llm_knowledge_chunk" in q],
            "the form read counts chunks",
        )

    def test_count_follows_chunks_membership_and_unlink(self):
        """Every path that changes the collection's chunks keeps the stored
        count equal to the real count."""
        resources = self.Resource.browse()
        for partner in self.partners[:4]:
            resources |= self._resource(partner, chunks=3)
        outsider = self._resource(self.partners[4], chunks=2, collection=False)
        self.assertEqual(self._stored(), 12)
        self.assertEqual(self._stored(), self._real())

        # an embed batch: chunks unchanged, count unchanged
        self.collection.embed_resources(batch_size=2)
        self.assertEqual(self._stored(), self._real())

        # chunk unlink (re-chunking deletes the old chunks)
        resources[0].chunk_ids[:2].unlink()
        self.assertEqual(self._stored(), 10)
        self.assertEqual(self._stored(), self._real())

        # removal from the collection side and from the resource side
        with patch.object(
            type(self.collection), "_handle_removed_resources", lambda coll, ids: None
        ):
            self.collection.write({"resource_ids": [(3, resources[1].id)]})
            self.assertEqual(self._stored(), 7)
            resources[2].write({"collection_ids": [(3, self.collection.id)]})
            self.assertEqual(self._stored(), 4)
        self.assertEqual(self._stored(), self._real())

        # joining from both sides
        outsider.write({"collection_ids": [(4, self.collection.id)]})
        self.assertEqual(self._stored(), 6)
        self.collection.write({"resource_ids": [(4, resources[1].id)]})
        self.assertEqual(self._stored(), 9)

        # resource unlink (chunks and membership go by SQL cascade)
        resources[3].unlink()
        self.assertEqual(self._stored(), 6)
        self.assertEqual(self._stored(), self._real())

        # a collection created with resources
        second = self.env["llm.knowledge.collection"].create(
            {
                "name": "Mem Coll 2",
                "embedding_model_id": self.embed_model.id,
                "store_id": self.store.id,
                "resource_ids": [(6, 0, outsider.ids)],
            }
        )
        self.assertEqual(self._stored(second), 2)
        self.assertEqual(self._stored(second), self._real(second))
        self.assertEqual(
            self.collection._recount_chunk_counts() | second._recount_chunk_counts(), {}
        )

    def test_recount_repairs_drift(self):
        """The recount (button and weekly cron) fixes a drifted count and
        reports it."""
        for partner in self.partners[:2]:
            self._resource(partner, chunks=3)
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE llm_knowledge_collection SET chunk_count = 99 WHERE id = %s",
            [self.collection.id],
        )
        with mute_logger("odoo.addons.llm_knowledge.models.llm_knowledge_collection"):
            drift = self.collection._recount_chunk_counts()
        self.assertEqual(drift, {self.collection.id: (99, 6)})
        self.assertEqual(self._stored(), 6)
        self.env.cr.execute(
            "UPDATE llm_knowledge_collection SET chunk_count = 1 WHERE id = %s",
            [self.collection.id],
        )
        self.collection.invalidate_recordset(["chunk_count"])
        with mute_logger("odoo.addons.llm_knowledge.models.llm_knowledge_collection"):
            self.env["llm.knowledge.collection"]._cron_recount_chunk_counts()
        self.assertEqual(self._stored(), 6)
        self.assertTrue(
            self.env.ref("llm_knowledge.cron_recount_collection_chunk_counts").active
        )

    def test_refused_resource_unlink_keeps_the_count(self):
        """9-pass LK-06 (2026-11-30): the count is taken off only after
        ``super().unlink()`` succeeded — a refused unlink (access check,
        ``@api.ondelete``) caught by the caller leaves stored == real."""
        resource = self._resource(self.partners[0], chunks=3)
        self.assertEqual(self._stored(), 3)
        with patch.object(
            type(self.env["llm.resource"]),
            "check_access",
            side_effect=AccessError("refused"),
        ):
            # No assertRaises: it wraps the call in a savepoint that rolls the
            # counter UPDATE back; the defect is a caller that catches the
            # error WITHOUT a savepoint (try/except + flag pattern).
            refused = False
            try:
                resource.unlink()
            except AccessError:
                refused = True
        self.assertTrue(refused)
        self.assertTrue(resource.exists())
        self.assertEqual(self._stored(), self._real())
        self.assertEqual(self._stored(), 3)
        resource.unlink()
        self.assertEqual(self._stored(), 0)

    def test_query_vector_cache_is_bounded(self):
        """9-pass LK-03 (2026-11-30): the per-cursor query-vector cache is an
        LRU like OCB's (``ir_actions_report.py:727``) — a cron cursor survives
        its commits, so distinct searches must not grow it without bound."""
        self._resource(self.partners[0], state="ready", chunks=1)
        with (
            patch.object(
                type(self.embed_model), "embedding", lambda model, texts: [[0.1, 0.2]]
            ),
            patch.object(
                type(self.collection), "search_vectors", lambda coll, **kw: []
            ),
        ):
            for i in range(80):
                self.Chunk.search_count([("embedding", "=", f"term {i}")])
        self.assertLessEqual(len(self.env.cr.cache["llm_knowledge_query_vectors"]), 64)

    def test_migration_initialises_the_count(self):
        """18.0.1.5.9 post-migrate fills the column with one GROUP BY."""
        for partner in self.partners[:2]:
            self._resource(partner, chunks=2)
        self.env.flush_all()
        self.env.cr.execute("UPDATE llm_knowledge_collection SET chunk_count = NULL")
        path = os.path.join(
            os.path.dirname(__file__),
            "..",
            "migrations",
            "18.0.1.5.9",
            "post-migrate.py",
        )
        spec = importlib.util.spec_from_file_location("llm_knowledge_mig_1859", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.migrate(self.env.cr, "18.0.1.5.8")
        self.assertEqual(self._stored(), 4)
        self.assertEqual(self._stored(), self._real())
