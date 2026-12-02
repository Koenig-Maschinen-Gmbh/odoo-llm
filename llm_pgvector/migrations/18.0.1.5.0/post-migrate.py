"""KOENIG fork (rag-copy-dedup C2, 2026-12-02): rebuild the vector indexes.

The pre-migration script rebuilt ``llm_knowledge_chunk_embedding`` with one
row per distinct text and dropped the old table with its ANN indexes. Build
them again here, once per embedding model, so the first search after the
update does not fall back to an exact scan. ``maintenance_work_mem`` is raised
for this transaction only: an HNSW build that fits in memory is much faster
than one that spills (pgvector README, "Index Build Time").
"""

import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    store = env["llm.store"].search([("service", "=", "pgvector")], limit=1)
    if not store:
        return
    cr.execute("SET LOCAL maintenance_work_mem = '4GB'")
    cr.execute(
        "SELECT DISTINCT embedding_model_id FROM llm_knowledge_chunk_embedding"
        " WHERE embedding IS NOT NULL"
    )
    for (model_id,) in cr.fetchall():
        store._create_vector_index(model_id)
        _logger.info("llm_pgvector: vector index rebuilt for model %s", model_id)
