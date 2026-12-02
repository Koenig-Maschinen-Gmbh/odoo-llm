"""KOENIG fork (rag-copy-dedup C2, 2026-12-02): one vector per distinct text.

``llm.knowledge.chunk.embedding`` was keyed by chunk; every copy of a text held
its own 4096-dim vector (intranettest collection 3: 1,613,972 vectors for
699,713 distinct texts). The rows are now keyed by ``(content_hash,
embedding_model_id)`` with ``content_hash = md5(chunk content)``.

The table is rebuilt instead of updated in place: an UPDATE of every row is a
non-HOT update (full pages) that re-inserts each vector into the HNSW index,
and the duplicate deletes would leave the index full of dead entries. The
kept rows (the lowest id per text and model) are copied into a new table, the
old table (with its vector index) is dropped, the sequence moves along. The
vector index is rebuilt in the post-migration script.
"""

import logging

from odoo.tools import SQL

_logger = logging.getLogger(__name__)

TABLE = SQL.identifier("llm_knowledge_chunk_embedding")
NEW_TABLE = SQL.identifier("llm_knowledge_chunk_embedding_c2")
CONSTRAINT = "llm_knowledge_chunk_embedding_unique_text_embedding_model"


def migrate(cr, version):
    if not version:
        return
    cr.execute(
        SQL(
            """
            SELECT 1 FROM information_schema.columns
             WHERE table_schema = current_schema() AND table_name = %s AND column_name = 'chunk_id'
            """,
            "llm_knowledge_chunk_embedding",
        )
    )
    if not cr.fetchone():
        return
    cr.execute(SQL("SELECT count(*) FROM %s", TABLE))
    before = cr.fetchone()[0]
    # The kept row per (text, model): lowest id; vectors without a chunk or
    # without an embedding are dropped (unusable before and after).
    cr.execute(
        SQL(
            """
            CREATE TEMP TABLE llm_vector_keep ON COMMIT DROP AS
            SELECT DISTINCT ON (md5(c.content), e.embedding_model_id)
                   e.id, md5(c.content) AS content_hash
              FROM %s e
              JOIN llm_knowledge_chunk c ON c.id = e.chunk_id
             WHERE e.embedding IS NOT NULL
             ORDER BY md5(c.content), e.embedding_model_id, e.id
            """,
            TABLE,
        )
    )
    cr.execute(
        SQL(
            """
            SELECT column_name FROM information_schema.columns
             WHERE table_schema = current_schema() AND table_name = %s ORDER BY ordinal_position
            """,
            "llm_knowledge_chunk_embedding",
        )
    )
    columns = [row[0] for row in cr.fetchall()]
    column_list = SQL(", ").join(SQL.identifier(name) for name in columns)
    source_list = SQL(", ").join(SQL.identifier("e", name) for name in columns)
    cr.execute(SQL("CREATE TABLE %s (LIKE %s INCLUDING DEFAULTS)", NEW_TABLE, TABLE))
    cr.execute(SQL("ALTER TABLE %s ADD COLUMN content_hash varchar", NEW_TABLE))
    cr.execute(
        SQL(
            """
            INSERT INTO %s (%s, content_hash)
            SELECT %s, k.content_hash
              FROM %s e
              JOIN llm_vector_keep k ON k.id = e.id
            """,
            NEW_TABLE,
            column_list,
            source_list,
            TABLE,
        )
    )
    after = cr.rowcount
    cr.execute(
        SQL("SELECT pg_get_serial_sequence(%s, 'id')", "llm_knowledge_chunk_embedding")
    )
    sequence = cr.fetchone()[0]
    if sequence:
        # "schema.name" as returned by PostgreSQL (unquoted for plain names)
        schema, name = (part.strip('"') for part in sequence.split(".", 1))
        cr.execute(
            SQL(
                "ALTER SEQUENCE %s OWNED BY %s",
                SQL.identifier(schema, name),
                SQL.identifier("llm_knowledge_chunk_embedding_c2", "id"),
            )
        )
    cr.execute(SQL("DROP TABLE %s", TABLE))
    cr.execute(SQL("ALTER TABLE %s RENAME TO %s", NEW_TABLE, TABLE))
    cr.execute(
        SQL("ALTER TABLE %s DROP COLUMN chunk_id, DROP COLUMN resource_id", TABLE)
    )
    cr.execute(
        SQL(
            "ALTER TABLE %s ADD CONSTRAINT %s PRIMARY KEY (id)",
            TABLE,
            SQL.identifier("llm_knowledge_chunk_embedding_pkey"),
        )
    )
    # The text key now, not at the end of the update (9-pass F-W1): Odoo adds
    # _sql_constraints in finalize_constraints after ALL modules and only logs a
    # warning on failure, and every vector insert is an upsert ON CONFLICT on it.
    # The comment carries the definition Odoo compares (odoo.tools.sql
    # constraint_definition), so the ORM sees the constraint as present.
    cr.execute(SQL("ALTER TABLE %s ALTER COLUMN content_hash SET NOT NULL", TABLE))
    cr.execute(
        SQL(
            "ALTER TABLE %s ADD CONSTRAINT %s UNIQUE (content_hash, embedding_model_id)",
            TABLE,
            SQL.identifier(CONSTRAINT),
        )
    )
    cr.execute(
        SQL(
            "COMMENT ON CONSTRAINT %s ON %s IS %s",
            SQL.identifier(CONSTRAINT),
            TABLE,
            "UNIQUE(content_hash, embedding_model_id)",
        )
    )
    _logger.info(
        "llm_pgvector: vectors keyed by text — %s rows kept of %s (%s copies removed)",
        after,
        before,
        before - after,
    )
