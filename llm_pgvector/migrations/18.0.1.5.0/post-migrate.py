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
    if store:
        cr.execute("SET LOCAL maintenance_work_mem = '4GB'")
        cr.execute(
            "SELECT DISTINCT embedding_model_id FROM llm_knowledge_chunk_embedding"
            " WHERE embedding IS NOT NULL"
        )
        for (model_id,) in cr.fetchall():
            store._create_vector_index(model_id)
            # _create_vector_index logs and falls back (ivfflat) on errors; a
            # missing or invalid ANN index would turn every large-collection
            # search into a full sort (9-pass F-W5/F2), so the update fails.
            index = store._get_index_name("llm_knowledge_chunk_embedding", model_id)
            method = store.pgvector_index_method or "ivfflat"
            cr.execute(
                """
                SELECT i.indisvalid, am.amname
                  FROM pg_class c
                  JOIN pg_index i ON i.indexrelid = c.oid
                  JOIN pg_am am ON am.oid = c.relam
                 WHERE c.relname = %s
                """,
                (index,),
            )
            row = cr.fetchone()
            if not row or not row[0] or row[1] != method:
                # not user-facing: aborts the update for the operator (no env for _())
                raise RuntimeError(
                    f"llm_pgvector: vector index {index} missing, invalid or not {method}: {row}"
                )
            _logger.info("llm_pgvector: vector index %s rebuilt (%s)", index, row[1])
    else:
        _logger.warning("llm_pgvector: no pgvector store; vector indexes not rebuilt")
    # Planner statistics for the rebuilt table and the new chunk text index
    # (CREATE INDEX does not collect them; 9-pass F-W2).
    cr.execute("ANALYZE llm_knowledge_chunk")
    cr.execute("ANALYZE llm_knowledge_chunk_embedding")
