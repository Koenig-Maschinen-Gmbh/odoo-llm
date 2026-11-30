"""KOENIG fork: knowledge models are LLM-manager-only at the ACL level.

The vector store's tables hold derived copies of potentially sensitive source
records (wiki pages, attachments, chatter, code). The apexive base granted
``base.group_user`` read on all of them, which let ANY internal user dump full
chunk content via RPC/UI — bypassing the per-source-record ``check_access``
gate enforced at the retrieval choke-point (``koenig_ai_core`` source mixin).
The fork now scopes all five models to ``llm.group_llm_manager``; regular users
reach content only through the sudo'd choke-point, which applies the live
per-record check. These tests lock that posture.
"""

from unittest.mock import patch

from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestKnowledgeAclHardening(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # A plain internal user: member of base.group_user, NOT llm manager.
        cls.staff = cls.env["res.users"].create(
            {
                "name": "ACL Probe Staff",
                "login": "acl_probe_staff",
                "email": "acl_probe_staff@example.com",
                "groups_id": [(4, cls.env.ref("base.group_user").id)],
            }
        )
        cls.manager_group = cls.env.ref("llm.group_llm_manager")
        cls.knowledge_models = [
            "llm.knowledge.chunk",
            "llm.knowledge.collection",
            "llm.knowledge.domain",
            "llm.resource",
        ]

    def test_regular_user_cannot_read_knowledge_models(self):
        """Every internal user had read before; now they must get AccessError."""
        for model_name in self.knowledge_models:
            with self.subTest(model=model_name):
                model = self.env[model_name].with_user(self.staff)
                with self.assertRaises(AccessError):
                    model.search([], limit=1).read()

    def test_regular_user_cannot_create_or_write_chunk(self):
        """Write/create/unlink were never granted to base.group_user; keep it so."""
        chunk_model = self.env["llm.knowledge.chunk"].with_user(self.staff)
        with self.assertRaises(AccessError):
            chunk_model.create({"resource_id": False, "sequence": 1, "content": "x"})
        # LLM-P11 (9-pass review 2026-11-30): the write case, on a real chunk.
        resource = self.env["llm.resource"].create(
            {
                "name": "ACL Probe Resource",
                "model_id": self.env["ir.model"]._get("res.partner").id,
                "res_id": self.staff.partner_id.id,
            }
        )
        chunk = self.env["llm.knowledge.chunk"].create(
            {"resource_id": resource.id, "sequence": 1, "content": "secret"}
        )
        with self.assertRaises(AccessError):
            chunk.with_user(self.staff).write({"content": "changed"})
        self.assertEqual(chunk.content, "secret")

    def test_manager_can_search_knowledge_models(self):
        """LLM managers retain read access: one record per model is created
        and the manager's search finds exactly it (judge J2-7, 2026-11-30 —
        the previous asserts held for an empty result too)."""
        manager = self.env["res.users"].create(
            {
                "name": "ACL Probe Manager",
                "login": "acl_probe_manager",
                "email": "acl_probe_manager@example.com",
                "groups_id": [
                    (4, self.env.ref("base.group_user").id),
                    (4, self.manager_group.id),
                ],
            }
        )
        partner_model = self.env["ir.model"]._get("res.partner")
        # A collection needs a store; no store addon is a dependency of
        # llm_knowledge, so a fake service is registered (as in
        # test_memory_batching).
        Store = type(self.env["llm.store"])
        Collection = type(self.env["llm.knowledge.collection"])
        self.startPatcher(patch.object(Store, "_get_available_services", lambda s: [("fake", "Fake")]))
        self.startPatcher(
            patch.object(type(self.env["llm.provider"]), "_get_available_services", lambda s: [("fake", "Fake")])
        )
        provider = self.env["llm.provider"].create({"name": "ACL Probe Provider", "service": "fake"})
        embed_model = self.env["llm.model"].create(
            {"name": "acl-probe-embed", "provider_id": provider.id, "model_use": "embedding"}
        )
        self.startPatcher(patch.object(Store, "collection_exists", lambda s, cid: False))
        self.startPatcher(patch.object(Collection, "_initialize_store", lambda s: True))
        store = self.env["llm.store"].create({"name": "ACL Probe Store", "service": "fake"})
        collection = self.env["llm.knowledge.collection"].create(
            {"name": "ACL Probe Collection", "store_id": store.id, "embedding_model_id": embed_model.id}
        )
        resource = self.env["llm.resource"].create(
            {"name": "ACL Probe Resource", "model_id": partner_model.id, "res_id": self.staff.partner_id.id}
        )
        records = {
            "llm.knowledge.collection": collection,
            "llm.resource": resource,
            "llm.knowledge.chunk": self.env["llm.knowledge.chunk"].create(
                {"resource_id": resource.id, "sequence": 1, "content": "probe"}
            ),
            "llm.knowledge.domain": self.env["llm.knowledge.domain"].create(
                {"collection_id": collection.id, "model_id": partner_model.id, "domain": "[]"}
            ),
        }
        self.assertEqual(sorted(records), sorted(self.knowledge_models))
        for model_name, record in records.items():
            with self.subTest(model=model_name):
                found = self.env[model_name].with_user(manager).search([("id", "=", record.id)])
                self.assertEqual(found.ids, record.ids)
                self.assertEqual(found.env.uid, manager.id)

    def test_embedding_table_is_manager_only(self):
        """The pgvector embedding table (raw vectors) must not be user-readable."""
        if "llm.knowledge.chunk.embedding" not in self.env:
            self.skipTest(
                "requires llm_pgvector (defines llm.knowledge.chunk.embedding)"
            )
        embedding = self.env["llm.knowledge.chunk.embedding"].with_user(self.staff)
        with self.assertRaises(AccessError):
            embedding.search([], limit=1).read()
