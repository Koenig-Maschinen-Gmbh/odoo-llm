import logging

from odoo import api, fields, models
from odoo.tools.sql import create_index

from ..fields import PgVector

_logger = logging.getLogger(__name__)


class LLMKnowledgeChunkEmbedding(models.Model):
    """One vector per distinct passage text and embedding model.

    KOENIG fork (rag-copy-dedup C2, 2026-12-02): the row is keyed by the
    passage text (``content_hash`` = ``md5`` of the chunk ``content``, the exact
    input of the embedding model) instead of one chunk. Every chunk with the
    same text shares the vector, so a text that hangs on hundreds of records is
    embedded, stored and indexed once (intranettest attachments: 1,613,972
    vectors for 698,156 distinct texts). Chunks find their vector through the
    expression index ``llm_knowledge_chunk_content_md5_idx``
    (``llm.knowledge.chunk.init``). A vector whose text no chunk carries any
    more is an orphan: search never returns it (search joins the chunks) and
    ``llm.store._pgvector_gc_vectors`` removes it.
    """

    _name = "llm.knowledge.chunk.embedding"
    _description = "Vector Embedding for Knowledge Chunks"
    _rec_name = "content_hash"

    content_hash = fields.Char(
        string="Text Hash",
        required=True,
        readonly=True,
        index=True,
        help="md5 of the embedded chunk text; every chunk with this text shares the vector.",
    )
    embedding_model_id = fields.Many2one(
        "llm.model",
        string="Embedding Model",
        domain="[('model_use', '=', 'embedding')]",
        required=True,
        ondelete="restrict",
        index=True,
    )
    embedding = PgVector(
        string="Vector Embedding",
        help="Vector embedding for similarity search",
    )

    _sql_constraints = [
        (
            "unique_text_embedding_model",
            "UNIQUE(content_hash, embedding_model_id)",
            "A text can only have one embedding per embedding model",
        ),
    ]

    @api.model
    def _valid_field_parameter(self, field, name):
        return name == "dimension" or super()._valid_field_parameter(field, name)


class LLMKnowledgeChunk(models.Model):
    _inherit = "llm.knowledge.chunk"

    def init(self):
        """Expression index on the passage key (KOENIG fork, C2).

        ``md5(content)`` instead of a stored column: no rewrite of the chunk
        table (6.25 M rows on intranettest) and the key can never go stale.
        ``md5(text)`` is IMMUTABLE, ``sha256(convert_to(...))`` is not
        (``convert_to`` is STABLE), so only md5 can be indexed. ``resource_id``
        rides along so the collection test of a hash reads the index first.
        Pattern: ``odoo.tools.sql.create_index`` in ``init``, as
        ``OCB/addons/account/models/account_move_line.py:1517``."""
        super().init()
        create_index(
            self.env.cr,
            "llm_knowledge_chunk_content_md5_idx",
            self._table,
            ["md5(content)", "resource_id"],
        )
