"""KOENIG fork (U4, 2026-11-30): initialise the stored collection chunk count.

``llm.knowledge.collection.chunk_count`` was a compute (one COUNT over every
chunk of the collection on each form open); it is a stored column now, kept
current by SQL deltas. One GROUP BY fills it once: measured on intranettest
2026-11-30 at 4.0 s warm (9.3 s cold for collection 3 alone; 6,174,878 of
6.25M chunks in five collections).
"""

import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    cr.execute(
        """
        UPDATE llm_knowledge_collection c
           SET chunk_count = COALESCE(s.n, 0)
          FROM llm_knowledge_collection c2
          LEFT JOIN (SELECT rel.collection_id, count(*) AS n
                       FROM llm_knowledge_resource_collection_rel rel
                       JOIN llm_knowledge_chunk ch ON ch.resource_id = rel.resource_id
                      GROUP BY rel.collection_id) s
            ON s.collection_id = c2.id
         WHERE c.id = c2.id
        """
    )
    _logger.info(
        "llm_knowledge: chunk_count initialised for %s collections", cr.rowcount
    )
