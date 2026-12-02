import hashlib
import logging
import threading
from collections import Counter

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools.lru import LRU
from odoo.tools.sql import create_index


def content_hash(text):
    """Passage key of a chunk text (KOENIG fork, rag-copy-dedup C2): md5 hex of
    the UTF-8 text, equal to PostgreSQL ``md5(content)`` in a UTF-8 database —
    the expression the chunk index and vector stores key on. Identity, not
    security: a collision could only give one text another text's vector."""
    return hashlib.md5((text or "").encode(), usedforsecurity=False).hexdigest()


_logger = logging.getLogger(__name__)


# KOENIG fork: per-thread stash for embedding-generation failures during a
# vector search. `_generate_embeddings_for_collections` previously swallowed
# provider errors (auth outage, 5xx) and silently fell back to a plain ORM
# search — consumers could not distinguish "no matches" from "retrieval
# degraded" and reported confidently wrong answers. The stash records each
# failed embedding model for the current search; callers (koenig_ai_core
# source mixin) pop it after the search to detect full degradation.
# Thread-local so concurrent requests don't cross-contaminate.
_embedding_search_errors = threading.local()


class LLMKnowledgeChunk(models.Model):
    _name = "llm.knowledge.chunk"
    _description = "Document Chunk for RAG"
    _order = "sequence, id"

    name = fields.Char(
        string="Name",
        compute="_compute_name",
        store=True,
    )
    resource_id = fields.Many2one(
        "llm.resource",
        string="Resource",
        required=True,
        ondelete="cascade",
        index=True,
    )
    sequence = fields.Integer(
        string="Sequence",
        default=10,
        help="Order of the chunk within the resource",
    )
    content = fields.Text(
        string="Content",
        required=True,
        help="Chunk text content",
    )
    metadata = fields.Json(
        string="Metadata",
        default={},
        help="Additional metadata for this chunk",
    )
    # KOENIG fork (U39): set when the embedding model rejected this chunk's
    # text (HTTP 400/413/422) while its batch neighbours embedded. A skipped
    # chunk is not sent again and does not keep its resource ``chunked``;
    # re-chunking the resource creates new chunks without it.
    embedding_skip_reason = fields.Text(
        string="Embedding Skipped",
        readonly=True,
        copy=False,
        help="Why the embedding model refused this chunk; it has no vector.",
    )
    # Related field to resource collections
    collection_ids = fields.Many2many(
        "llm.knowledge.collection",
        string="Collections",
        related="resource_id.collection_ids",
        store=False,
    )
    # Virtual field for vector search input
    # This field is handled by the search() method override
    embedding = fields.Char(
        string="Embedding",
        store=False,
        search="_search_embedding",
    )

    # Virtual field to store similarity score in search results
    similarity = fields.Float(
        string="Similarity Score", store=False, compute="_compute_similarity"
    )

    def _search_embedding(self, operator, value):
        """Search method for the embedding field.

        This is called by Odoo's domain parser when it encounters an embedding field in the domain.
        We store the search term in context and return an always-true domain.
        The actual vector search is handled by the search() method override.
        """
        # KOENIG fork (LLM-P7): never assign ``self.env.context`` — that
        # overwrote the shared environment's context, so the search term
        # leaked into every later search on that env. ``search`` /
        # ``search_fetch`` / ``search_count`` take the term out of the domain
        # before this runs; a path that still reaches it (e.g. read_group)
        # gets an always-true clause.
        return [("id", ">", 0)]

    @api.depends("resource_id.name", "sequence")
    def _compute_name(self):
        for chunk in self:
            if chunk.resource_id and chunk.resource_id.name:
                chunk.name = f"{chunk.resource_id.name} - Chunk {chunk.sequence}"
            else:
                chunk.name = f"Chunk {chunk.sequence}"

    def _compute_similarity(self):
        """Compute method for the similarity field."""
        for record in self:
            # Get the similarity score from the context
            record.similarity = self.env.context.get("similarity_scores", {}).get(
                record.id, 0.0
            )

    def open_chunk_detail(self):
        """Open a form view of the chunk for detailed viewing."""
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "res_model": "llm.knowledge.chunk",
            "res_id": self.id,
            "view_mode": "form",
            "target": "new",
        }

    def get_collection_embedding_models(self):
        """Helper method to get embedding models for this chunk's collections"""
        self.ensure_one()
        models = self.env["llm.model"]
        for collection in self.collection_ids:
            if collection.embedding_model_id:
                models |= collection.embedding_model_id
        return models

    @api.model_create_multi
    def create(self, vals_list):
        """KOENIG fork (U4): new chunks are added to the stored chunk count of
        their resource's collections (one UPDATE per create batch)."""
        chunks = super().create(vals_list)
        self.env["llm.knowledge.collection"]._shift_chunk_counts(
            Counter(c.resource_id.id for c in chunks)
        )
        return chunks

    def write(self, vals):
        """KOENIG fork (U4): a chunk moved to another resource moves its count."""
        if "resource_id" not in vals:
            return super().write(vals)
        before = Counter(c.resource_id.id for c in self)
        result = super().write(vals)
        deltas = Counter(c.resource_id.id for c in self)
        deltas.subtract(before)
        self.env["llm.knowledge.collection"]._shift_chunk_counts(dict(deltas))
        return result

    def unlink(self):
        """Override unlink to remove vectors from vector stores before deleting chunks

        KOENIG fork (U4): the deleted chunks leave the stored chunk count of
        their resource's collections."""
        removed = Counter(c.resource_id.id for c in self)
        # Group chunks by collection for efficient processing
        chunks_by_collection = {}
        for chunk in self:
            for collection in chunk.collection_ids:
                if collection.id not in chunks_by_collection:
                    chunks_by_collection[collection.id] = self.env[
                        "llm.knowledge.chunk"
                    ]
                chunks_by_collection[collection.id] |= chunk

        # Remove vectors from each collection's store
        for collection_id, chunks in chunks_by_collection.items():
            collection = self.env["llm.knowledge.collection"].browse(collection_id)
            if collection.store_id:
                try:
                    collection.delete_vectors(ids=chunks.ids)
                    _logger.info(
                        f"Removed {len(chunks)} vectors from collection {collection.name} (ID: {collection.id})"
                    )
                except Exception as e:
                    _logger.warning(
                        f"Error removing vectors for chunks from collection {collection.name} (ID: {collection.id}): {str(e)}"
                    )

        # Proceed with standard deletion
        result = super().unlink()
        self.env["llm.knowledge.collection"]._shift_chunk_counts(
            {rid: -n for rid, n in removed.items()}
        )
        return result

    def _has_vector_search(self, domain, vector_search_term=None, query_vector=None):
        """Check if vector search should be performed.

        Args:
            domain: Search domain
            vector_search_term: Explicit search term from kwargs
            query_vector: Pre-computed query vector from kwargs

        Returns:
            bool: True if vector search should be performed
        """
        has_embedding = any(
            isinstance(arg, (list, tuple)) and len(arg) == 3 and arg[0] == "embedding"
            for arg in domain
        )
        has_context_search = self.env.context.get("_embedding_search_term")
        return bool(
            has_embedding or has_context_search or vector_search_term or query_vector
        )

    def _parse_vector_search_domain(self, domain):
        """Parse domain to extract vector search term and filter out embedding clauses.

        Returns:
            tuple: (vector_search_term, filtered_domain)
                - vector_search_term: str or None
                - filtered_domain: list of domain clauses without embedding
        """
        vector_search_term = self.env.context.get("_embedding_search_term")
        filtered_domain = []

        for arg in domain:
            if (
                isinstance(arg, (list, tuple))
                and len(arg) == 3
                and arg[0] == "embedding"
                and isinstance(arg[2], str)
            ):
                vector_search_term = arg[2]
            else:
                filtered_domain.append(arg)

        return vector_search_term, filtered_domain

    def _get_vector_search_collections(
        self, vector_search_term, query_vector, collection_id
    ):
        """Get collections eligible for vector search.

        Returns:
            llm.knowledge.collection recordset
        """
        collections = self.env["llm.knowledge.collection"]

        if collection_id:
            collection = self.env["llm.knowledge.collection"].browse(collection_id)
            if (
                collection.exists()
                and collection.store_id
                and (query_vector or collection.embedding_model_id)
            ):
                collections |= collection
        else:
            domain = [
                ("active", "=", True),
                ("store_id", "!=", False),
            ]
            if vector_search_term and not query_vector:
                domain.append(("embedding_model_id", "!=", False))
            collections = self.env["llm.knowledge.collection"].search(domain)

        return collections

    def _generate_embeddings_for_collections(self, collections, vector_search_term):
        """Generate embeddings for the search term across collection models.

        Returns:
            tuple: (model_vector_map, filtered_collections)
        """
        model_vector_map = {}
        embedding_models = collections.mapped("embedding_model_id")
        # Reset the per-thread failure stash for THIS search — a caller popping
        # it afterwards sees exactly this search's failures, never leftovers
        # from a previous search on the same thread.
        _embedding_search_errors.value = None

        if not embedding_models:
            return model_vector_map, collections

        failed = []
        # KOENIG fork (judge J1-9, 2026-11-30): a list view fetches the page
        # (``search_fetch``) and counts it (``search_count``) with the same
        # embedding clause — each paid one provider embedding call per model.
        # The query vector is kept for the cursor's lifetime (one request;
        # the pattern of OCB ir_actions_report.py:727 / ir_fields.py:422),
        # bounded like OCB's LRU(256) there — a cron cursor survives its
        # commits (9-pass LK-03, 2026-11-30).
        # Failures are not cached.
        vector_cache = self.env.cr.cache.setdefault(
            "llm_knowledge_query_vectors", LRU(64)
        )
        term = vector_search_term.strip()
        for model in embedding_models:
            cache_key = (model.id, term)
            if cache_key in vector_cache:
                model_vector_map[model.id] = vector_cache[cache_key]
                continue
            try:
                model_vector_map[model.id] = vector_cache[cache_key] = model.embedding(
                    term
                )[0]
            except Exception as exc:
                failed.append(
                    {
                        "model_id": model.id,
                        "model_name": model.name or model.model or str(model.id),
                        "provider_id": model.provider_id.id
                        if model.provider_id
                        else False,
                        "error": str(exc) or type(exc).__name__,
                    }
                )
                _logger.warning(
                    "llm_knowledge: embedding generation failed for model %s "
                    "(provider %s) during vector search: %s",
                    model.id,
                    model.provider_id.id if model.provider_id else "?",
                    exc,
                )
                # Remove collections using this failed model
                collections = collections.filtered(
                    lambda c, failed_model_id=model.id: (
                        c.embedding_model_id.id != failed_model_id
                    )
                )

        if failed:
            _embedding_search_errors.value = {
                "failed": failed,
                "total": len(embedding_models),
                "full_failure": len(failed) == len(embedding_models),
            }

        return model_vector_map, collections

    @api.model
    def _pop_embedding_search_errors(self):
        """Pop (read-and-clear) the embedding failures stashed by the last
        vector search on this thread. Returns ``None`` when the last search
        had no failures (or never ran). Consumers use this to distinguish
        "no matches" from "retrieval degraded" — see module-level comment."""
        value = getattr(_embedding_search_errors, "value", None)
        _embedding_search_errors.value = None
        return value

    @api.model
    def search_fetch(self, domain, field_names, offset=0, limit=None, order=None):
        """Override search_fetch to use our search() method when vector search is involved."""
        if self._has_vector_search(domain):
            # Call our search() override which handles vector search
            records = self.search(domain, offset=offset, limit=limit, order=order)

            # Fetch the fields
            if field_names:
                records.fetch(field_names)

            return records
        else:
            # No vector search, use standard implementation
            return super().search_fetch(
                domain, field_names, offset=offset, limit=limit, order=order
            )

    @api.model
    def search_count(self, domain, limit=None):
        """KOENIG fork (LLM-P7): the list pager counts with ``search_count``,
        which went through ``_search_embedding`` and counted ``id > 0`` over
        every chunk (6.27M). A vector search counts its own result."""
        vector_search_term, _filtered = self._parse_vector_search_domain(domain)
        if vector_search_term:
            return len(self.search(domain, limit=limit))
        return super().search_count(domain, limit=limit)

    @api.model
    def search(self, args, offset=0, limit=None, order=None, **kwargs):  # noqa: C901
        count = kwargs.pop("count", False)
        # Pop custom kwargs that BaseModel.search() does not accept — they are
        # consumed below and must NOT leak into the super().search() fallback.
        specific_collection_id = kwargs.pop("collection_id", None)
        query_vector = kwargs.pop("query_vector", None)
        query_min_similarity = kwargs.pop("query_min_similarity", None)
        query_operator = kwargs.pop("query_operator", None)
        explicit_vector_search_term = kwargs.pop("vector_search_term", None)

        # Parse domain to extract vector search term and remove embedding clauses
        vector_search_term, search_args = self._parse_vector_search_domain(args)

        # Override with explicit vector_search_term from kwargs if provided
        if explicit_vector_search_term:
            vector_search_term = explicit_vector_search_term

        if query_vector and not specific_collection_id:
            raise UserError(
                _(
                    "A pre-computed 'query_vector' can only be used when a specific 'collection_id' is also provided."
                    " Searching across multiple collections requires a 'vector_search_term' for model-specific embedding generation."
                )
            )

        if not self._has_vector_search(args, vector_search_term, query_vector):
            if count:
                return super().search_count(search_args)
            return super().search(
                search_args,
                offset=offset,
                limit=limit,
                order=order,
                **kwargs,
            )

        # Get eligible collections
        collections = self._get_vector_search_collections(
            vector_search_term, query_vector, specific_collection_id
        )

        if not collections:
            return 0 if count else self.browse([])

        # Generate embeddings if needed
        model_vector_map = {}
        if vector_search_term and not query_vector:
            model_vector_map, collections = self._generate_embeddings_for_collections(
                collections, vector_search_term
            )

            # If no embeddings generated (no models or all failed), fallback
            if not model_vector_map or not collections:
                if count:
                    return super().search_count(search_args)
                return super().search(
                    search_args,
                    offset=offset,
                    limit=limit,
                    order=order,
                    **kwargs,
                )

        return self._vector_search_aggregate(
            collections=collections,
            query_vector=query_vector,
            vector_search_term=vector_search_term,
            model_vector_map=model_vector_map,
            search_args=search_args,
            min_similarity=query_min_similarity
            or self.env.context.get("search_min_similarity", 0.5),
            query_operator=query_operator
            or self.env.context.get("search_vector_operator", "<=>"),
            offset=offset,
            limit=limit,
            count=count,
        )

    def _vector_search_aggregate(
        self,
        collections,
        query_vector,
        vector_search_term,
        model_vector_map,
        search_args,
        min_similarity,
        query_operator,
        offset,
        limit,
        count,
    ):
        """Performs vector search across collections, aggregates, sorts, and limits.

        KOENIG fork (rag-copy-dedup C2): a store that keys vectors by text
        returns one hit per distinct text with ``metadata.content_hash``. By
        default each hit is expanded back to every chunk of the collection with
        that text (same score, chunk id order) — the result callers got before,
        when every copy had its own identical vector. With the context key
        ``llm_vector_distinct_texts`` the distinct hits are returned as they
        are; the caller then expands them itself for its access check
        (koenig_ai_core ``_ai_expand_shared_text``)."""
        distinct = self.env.context.get("llm_vector_distinct_texts")
        # The store and the expansion are asked for offset + limit rows: the page
        # is cut after merging the collections (9-pass LK-C2-3: page 2 was empty).
        want = limit + offset if limit else None
        # List of tuples: (score, chunk_id)
        aggregated_results = []

        for collection in collections:
            current_query_vector = query_vector
            if not current_query_vector and vector_search_term:
                current_query_vector = model_vector_map.get(
                    collection.embedding_model_id.id
                )

            if not current_query_vector or not collection.store_id:
                continue

            try:
                # one failing collection must not abort the transaction for the
                # others (9-pass LK-C2-2)
                with self.env.cr.savepoint():
                    results = collection.search_vectors(
                        query_vector=current_query_vector,
                        limit=want,
                        filter=search_args if search_args else None,
                        query_operator=query_operator,
                        min_similarity=min_similarity,
                        offset=0,
                    )
                    if not distinct:
                        results = self._expand_text_hits(collection, results, want)
                for result in results:
                    score = result.get("score", 0.0)
                    chunk_id = result.get("id")
                    aggregated_results.append((score, chunk_id))
            except Exception as e:
                _logger.error(f"Error searching collection {collection.name}: {e}")
                # visible to consumers that report degraded retrieval
                stash = getattr(_embedding_search_errors, "value", None) or {
                    "failed": [],
                    "total": 0,
                    "full_failure": False,
                }
                stash.setdefault("store_failed", []).append(
                    {"collection": collection.name, "error": str(e)}
                )
                _embedding_search_errors.value = stash
                continue

        if not aggregated_results:
            return 0 if count else self.browse([])

        aggregated_results.sort(key=lambda x: (x[0], -x[1]), reverse=True)

        if count:
            return len(aggregated_results)

        final_results = aggregated_results[offset : offset + limit if limit else None]
        chunk_ids = [res[1] for res in final_results]
        similarities = [res[0] for res in final_results]
        similarity_scores = dict(zip(chunk_ids, similarities))  # noqa: B905
        return self.browse(chunk_ids).with_context(similarity_scores=similarity_scores)

    @staticmethod
    def _hit_text_hash(result):
        """``metadata.content_hash`` of a store hit (stores keyed by text), else None."""
        return (result.get("metadata") or {}).get("content_hash")

    def _expand_text_hits(self, collection, results, limit):
        """Every chunk of ``collection`` carrying the text of each hit, with the
        hit's score, best hit first, at most ``limit`` rows (KOENIG fork, C2).
        Hits without ``metadata.content_hash`` (stores keyed by chunk) pass
        through unchanged. Each text reads at most ``limit`` chunks from the
        chunk text index (9-pass LK-C2-1: one text can sit on > 10,000 chunks).

        Chunks of resources not embedded yet are included when their text has a
        vector: the text is identical, so it is a genuine match."""
        hashes = list(dict.fromkeys(h for h in map(self._hit_text_hash, results) if h))
        if not hashes:
            return results
        self.flush_model(["content", "resource_id"])
        self.env.cr.execute(
            """
            SELECT h.text_hash, x.id
              FROM unnest(%s::text[]) AS h(text_hash)
             CROSS JOIN LATERAL (
                   SELECT c.id
                     FROM llm_knowledge_chunk c
                     JOIN llm_knowledge_resource_collection_rel rel
                       ON rel.resource_id = c.resource_id AND rel.collection_id = %s
                    WHERE md5(c.content) = h.text_hash
                    ORDER BY c.resource_id, c.id
                    LIMIT %s
             ) x
            """,
            (hashes, collection.id, limit),
        )
        chunks_by_hash = {}
        for text_hash, chunk_id in self.env.cr.fetchall():
            chunks_by_hash.setdefault(text_hash, []).append(chunk_id)
        expanded = []
        for result in results:
            text_hash = self._hit_text_hash(result)
            ids = chunks_by_hash.get(text_hash) if text_hash else None
            for chunk_id in ids or [result["id"]]:
                expanded.append({**result, "id": chunk_id})
                if limit and len(expanded) >= limit:
                    return expanded
        return expanded

    def init(self):
        """Expression index on the passage key (KOENIG fork, C2; owned here since
        9-pass R7/W5 — callers rely on it for every text lookup).

        ``md5(content)`` instead of a stored column: no rewrite of the chunk
        table (6.25 M rows on intranettest) and the key can never go stale.
        ``md5(text)`` is IMMUTABLE, ``sha256(convert_to(...))`` is not
        (``convert_to`` is STABLE), so only md5 can be indexed. ``resource_id``
        rides along: lookups read a text's chunks in index order.
        Pattern: ``odoo.tools.sql.create_index`` in ``init``, as
        ``OCB/addons/account/models/account_move_line.py:1517``."""
        res = super().init()
        create_index(
            self.env.cr,
            "llm_knowledge_chunk_content_md5_idx",
            self._table,
            ["md5(content)", "resource_id"],
        )
        return res
