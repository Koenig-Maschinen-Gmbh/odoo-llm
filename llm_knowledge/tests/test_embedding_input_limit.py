"""KOENIG fork (U39): oversized and rejected embedding inputs.

intranettest, collection "Koenig Attachments" (id 3), every 2 h since at
least 2026-11-22: batch 23 of the attachment reindex failed with HTTP 400
"maximum context length is 32768 tokens ... at least 32769 input tokens". The
batch held two 22,058-character chunks (sequence 38 of resources 334917 and
334959, a scanned manual) made of Private Use Area glyphs (U+F0xx, three UTF-8
bytes each): the default chunker keeps a "sentence" without ``.!?`` whole, and
its ``len // 4`` token estimate misses multi-byte text. Because chunks were
batched in ``sequence, id`` order across resources, the one bad batch kept all
31 resources of the group ``chunked``; the run re-embedded their 1,518 good
chunks every 2 h and never marked one ready.

These tests pin the fix:

* the chunkers never emit a piece above the target size, even without a
  sentence end;
* ``embed_resources`` splits a chunk above the embedding input limit (UTF-8
  bytes, a strict upper bound of byte-level BPE tokens) before sending it;
* a chunk the provider rejects with an input error (HTTP 400/413/422) while
  its batch neighbours embed is skipped with a recorded reason, its resource
  still becomes ready, and later runs do not send it again;
* chunks are batched per resource, so a failed batch blocks few resources.
"""

from unittest.mock import patch

from odoo.tests import TransactionCase, tagged
from odoo.tools import mute_logger

from odoo.addons.llm_knowledge.models import llm_knowledge_collection as coll_module

LIMIT_PARAM = "llm_knowledge.embedding_max_input_tokens"
PUA = "\uf065\uf031\uf030\uf020"  # symbol-font glyphs from the intranettest chunk


class _InputRejected(Exception):
    """Stand-in for ``openai.BadRequestError`` (carries ``status_code``)."""

    status_code = 400


@tagged("post_install", "-at_install")
class TestEmbeddingInputLimit(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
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
        provider = cls.env["llm.provider"].create(
            {"name": "Limit Provider", "service": "fake"}
        )
        cls.embed_model = cls.env["llm.model"].create(
            {
                "name": "limit-embed",
                "provider_id": provider.id,
                "model_use": "embedding",
            }
        )
        store = cls.env["llm.store"].create({"name": "Limit Store", "service": "fake"})
        cls.collection = Collection.create(
            {
                "name": "Limit Coll",
                "embedding_model_id": cls.embed_model.id,
                "store_id": store.id,
            }
        )
        cls.Resource = cls.env["llm.resource"]
        cls.Chunk = cls.env["llm.knowledge.chunk"]
        cls.partner_model = cls.env["ir.model"]._get("res.partner")
        cls.partners = cls.env["res.partner"].create(
            [{"name": f"Limit Partner {i}"} for i in range(3)]
        )

    def setUp(self):
        super().setUp()
        self.inserted.clear()
        self.startPatcher(patch.object(self.env.cr, "commit", self.env.cr.flush))
        self.sent = []

    def _resource(self, partner, contents, state="chunked"):
        resource = self.Resource.create(
            {
                "name": partner.name,
                "model_id": self.partner_model.id,
                "res_id": partner.id,
                "collection_ids": [(4, self.collection.id)],
            }
        )
        self.Chunk.create(
            [
                {"resource_id": resource.id, "content": text, "sequence": n}
                for n, text in enumerate(contents, start=1)
            ]
        )
        resource.state = state
        return resource

    def _provider(self, max_bytes=None, reject=()):
        """Fake embedding endpoint: records every input; refuses the batch
        (like vLLM) when one input is above ``max_bytes`` or in ``reject``."""

        def embedding(model, texts):
            self.sent.append(list(texts))
            for text in texts:
                if max_bytes and len(text.encode()) > max_bytes:
                    raise _InputRejected("maximum context length exceeded")
                if text in reject:
                    raise _InputRejected("input rejected")
            return [[0.1, 0.2] for _t in texts]

        return patch.object(type(self.embed_model), "embedding", embedding)

    # ------------------------------------------------------------------
    # embed_resources: input limit
    # ------------------------------------------------------------------

    def test_chunk_above_the_input_limit_is_split_before_embedding(self):
        """A multi-byte chunk under the limit in characters but above it in
        UTF-8 bytes is split into pieces that each fit, all embedded."""
        self.env["ir.config_parameter"].sudo().set_param(LIMIT_PARAM, "164")
        cap = 164 - coll_module.EMBED_LIMIT_MARGIN_TOKENS  # 100 bytes
        big = (PUA + " ") * 20  # 100 chars, 260 bytes
        resource = self._resource(self.partners[0], ["intro", big, "outro"])
        with self._provider(max_bytes=cap):
            result = self.collection.embed_resources()

        chunks = resource.chunk_ids
        self.assertEqual(resource.state, "ready")
        self.assertGreater(len(chunks), 3)
        self.assertTrue(all(len(c.content.encode()) <= cap for c in chunks))
        # Nothing is lost: the pieces put together give the original text.
        pieces = chunks.filtered(lambda c: c.sequence == 2).sorted("id")
        self.assertEqual("".join(pieces.mapped("content")), big)
        self.assertEqual(set(self.inserted), set(chunks.ids))
        self.assertTrue(result["success"])
        self.collection.invalidate_recordset(["chunk_count"])
        self.assertEqual(self.collection.chunk_count, len(chunks))
        self.assertTrue(
            any("split" in m.body for m in resource.message_ids),
            "the split is recorded on the resource",
        )

    def test_default_limit_applies_without_parameter(self):
        """Without the parameter the limit is ``DEFAULT_EMBED_MAX_INPUT_TOKENS``."""
        cap = (
            coll_module.DEFAULT_EMBED_MAX_INPUT_TOKENS
            - coll_module.EMBED_LIMIT_MARGIN_TOKENS
        )
        resource = self._resource(self.partners[0], [PUA * (cap // 6)])
        with self._provider(max_bytes=cap):
            self.collection.embed_resources()
        self.assertEqual(resource.state, "ready")
        self.assertGreaterEqual(len(resource.chunk_ids), 2)
        self.assertTrue(all(len(c.content.encode()) <= cap for c in resource.chunk_ids))

    def test_limit_comes_from_the_tokens_hook(self):
        """U47: the token limit is the hook ``_embedding_max_input_tokens``
        (parameter, else default); an addon that knows the embedding model's
        input limit overrides the hook, the margin logic stays here."""
        params = self.env["ir.config_parameter"].sudo()
        params.set_param(LIMIT_PARAM, False)
        self.assertEqual(
            self.collection._embedding_max_input_tokens(),
            coll_module.DEFAULT_EMBED_MAX_INPUT_TOKENS,
        )
        params.set_param(LIMIT_PARAM, "1000")
        self.assertEqual(self.collection._embedding_max_input_tokens(), 1000)
        params.set_param(LIMIT_PARAM, "not a number")
        with mute_logger("odoo.addons.llm_knowledge.models.llm_knowledge_collection"):
            self.assertEqual(
                self.collection._embedding_max_input_tokens(),
                coll_module.DEFAULT_EMBED_MAX_INPUT_TOKENS,
            )
        with patch.object(
            type(self.collection), "_embedding_max_input_tokens", lambda self: 32768
        ):
            self.assertEqual(
                self.collection._embedding_max_input_bytes(),
                32768 - coll_module.EMBED_LIMIT_MARGIN_TOKENS,
            )

    # ------------------------------------------------------------------
    # embed_resources: rejected inputs
    # ------------------------------------------------------------------

    @mute_logger("odoo.addons.llm_knowledge.models.llm_knowledge_collection")
    def test_rejected_chunk_is_skipped_with_reason_and_not_resent(self):
        good = self._resource(self.partners[0], ["good one", "good two"])
        bad = self._resource(self.partners[1], ["fine", "poison", "fine too"])
        poison = bad.chunk_ids.filtered(lambda c: c.content == "poison")
        with self._provider(reject={"poison"}):
            result = self.collection.embed_resources()

        self.assertEqual(good.state, "ready")
        self.assertEqual(bad.state, "ready")
        self.assertIn("input rejected", poison.embedding_skip_reason)
        self.assertNotIn(poison.id, self.inserted)
        self.assertEqual(
            set(self.inserted), set((good.chunk_ids | bad.chunk_ids - poison).ids)
        )
        self.assertEqual(result["processed_resources"], 2)
        self.assertTrue(any("skipped" in m.body for m in bad.message_ids))

        # A re-embed of the resource never sends the skipped chunk again.
        bad.state = "chunked"
        self.sent.clear()
        with self._provider(reject={"poison"}):
            self.collection.embed_resources(specific_resource_ids=bad.ids)
        self.assertEqual(bad.state, "ready")
        self.assertNotIn("poison", [t for call in self.sent for t in call])

    @mute_logger("odoo.addons.llm_knowledge.models.llm_knowledge_collection")
    def test_rejection_of_every_input_marks_no_chunk(self):
        """A 400 for every input (wrong model name, misconfiguration) is no
        input fault: no chunk is skipped, the resources stay chunked."""
        resource = self._resource(self.partners[0], ["a", "b", "c"])

        def embedding(model, texts):
            raise _InputRejected("model not found")

        with patch.object(type(self.embed_model), "embedding", embedding):
            result = self.collection.embed_resources()

        self.assertEqual(resource.state, "chunked")
        self.assertFalse(any(resource.chunk_ids.mapped("embedding_skip_reason")))
        self.assertFalse(result["success"])

    @mute_logger("odoo.addons.llm_knowledge.models.llm_knowledge_collection")
    def test_transient_error_keeps_resource_chunked_without_reason(self):
        """A provider outage (no input status) is retried by the next run."""
        resource = self._resource(self.partners[0], ["a", "b"])

        def embedding(model, texts):
            raise ConnectionError("upstream down")

        with patch.object(type(self.embed_model), "embedding", embedding):
            self.collection.embed_resources()
        self.assertEqual(resource.state, "chunked")
        self.assertFalse(any(resource.chunk_ids.mapped("embedding_skip_reason")))

    @mute_logger("odoo.addons.llm_knowledge.models.llm_knowledge_collection")
    def test_batches_follow_resources(self):
        """Chunks are batched per resource: a failing batch no longer mixes the
        same-sequence chunks of every resource of the group."""
        first = self._resource(self.partners[0], ["one a", "one b"])
        second = self._resource(self.partners[1], ["two a", "two b"])

        def embedding(model, texts):
            if "two b" in texts:
                raise ConnectionError("upstream down")
            return [[0.1] for _t in texts]

        with patch.object(type(self.embed_model), "embedding", embedding):
            self.collection.embed_resources(batch_size=2)
        self.assertEqual(first.state, "ready")
        self.assertEqual(second.state, "chunked")

    # ------------------------------------------------------------------
    # chunkers
    # ------------------------------------------------------------------

    def _chunked(self, chunker, content, size=50):
        resource = self.Resource.create(
            {
                "name": "Chunker",
                "model_id": self.partner_model.id,
                "res_id": self.partners[2].id,
                "chunker": chunker,
                "target_chunk_size": size,
                "target_chunk_overlap": 0,
                "content": content,
            }
        )
        method = (
            resource._chunk_default
            if chunker == "default"
            else resource._chunk_structured
        )
        method()
        return resource

    def test_default_chunker_splits_a_sentence_without_end(self):
        content = "word " * 2000  # 10,000 chars, no sentence end
        resource = self._chunked("default", content)
        lengths = resource.chunk_ids.mapped(lambda c: len(c.content))
        self.assertGreater(len(lengths), 1)
        self.assertLessEqual(max(lengths), 50 * 4)
        self.assertEqual(
            "".join(resource.chunk_ids.sorted("sequence").mapped("content")).split(),
            content.split(),
        )

    def test_structured_chunker_splits_a_sentence_without_end(self):
        content = "x" * 9000  # one block, one "sentence", no whitespace
        resource = self._chunked("structured", content)
        lengths = resource.chunk_ids.mapped(lambda c: len(c.content))
        self.assertGreater(len(lengths), 1)
        # target_chunk_size is raised to the chunker's floor of 64 tokens
        self.assertLessEqual(max(lengths), 64 * 4)
