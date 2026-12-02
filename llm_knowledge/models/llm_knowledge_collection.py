import logging
from collections import defaultdict

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.osv import expression
from odoo.tools import SQL
from odoo.tools.misc import split_every
from odoo.tools.safe_eval import datetime as safe_datetime
from odoo.tools.safe_eval import safe_eval
from odoo.tools.safe_eval import time as safe_time

from .llm_knowledge_chunk import content_hash
from .llm_resource_chunker import (
    DEFAULT_CHUNK_OVERLAP,
    DEFAULT_CHUNK_SIZE,
    split_text_by_bytes,
)

_logger = logging.getLogger(__name__)

# KOENIG fork (memory-safety plan 2026-11-30, M-O1–M-O3): collection 3 on
# intranettest holds ~481k resources / 6.17M chunks; loading such a collection
# as one recordset raised MemoryError (koenig_ai_attachments, 2026-11-13).
# Resources per id page of the collection-level operations.
RESOURCE_BATCH = 1000
# Chunks per embedding group (as koenig_ai_attachments.EMBED_GROUP_CHUNKS).
EMBED_GROUP_CHUNKS = 1500

# KOENIG fork (U39): input limit of the embedding model in tokens. A chunk whose
# UTF-8 size is above the limit minus the margin is split before it is sent (a
# byte-level BPE token covers at least one byte, so bytes bound tokens). The
# default is the common floor of embedding models (OpenAI 8,191); the system
# parameter changes it per database. Addons that know the embedding model's
# input limit override ``_embedding_max_input_tokens`` (U47).
EMBED_MAX_INPUT_PARAM = "llm_knowledge.embedding_max_input_tokens"
DEFAULT_EMBED_MAX_INPUT_TOKENS = 8192
# Room for the special and instruction tokens the endpoint adds.
EMBED_LIMIT_MARGIN_TOKENS = 64
# HTTP statuses that mean "this input is refused" (not an outage).
EMBED_INPUT_ERROR_STATUSES = frozenset({400, 413, 422})


class LLMKnowledgeCollection(models.Model):
    _name = "llm.knowledge.collection"
    _description = "Knowledge Collection for RAG"
    _inherit = ["llm.store.collection", "mail.thread", "mail.activity.mixin"]
    _order = "name"

    name = fields.Char(
        string="Name",
        required=True,
        tracking=True,
    )
    description = fields.Text(
        string="Description",
        tracking=True,
    )
    active = fields.Boolean(
        string="Active",
        default=True,
        tracking=True,
    )
    embedding_model_id = fields.Many2one(
        "llm.model",
        string="Embedding Model",
        domain="[('model_use', '=', 'embedding')]",
        required=True,
        tracking=True,
        help="The model used to create embeddings for documents in this collection",
    )
    resource_ids = fields.Many2many(
        "llm.resource",
        string="Resources",
        relation="llm_knowledge_resource_collection_rel",
        column1="collection_id",
        column2="resource_id",
    )
    # Domain filters for automatically adding resources
    domain_ids = fields.One2many(
        "llm.knowledge.domain",
        "collection_id",
        string="Domain Filters",
        help="Domain filters to select records for RAG document creation",
    )
    resource_count = fields.Integer(
        string="Resource Count",
        compute="_compute_resource_count",
    )
    # KOENIG fork (U4, 2026-11-30): stored and kept current by SQL deltas
    # (chunk create/unlink/move, resource unlink, membership changes) — the
    # form counted every chunk of the collection on each open (6.17M rows
    # for collection 3 on intranettest: 19.2 s cold, ~4 s warm). Drift is
    # repaired by ``_recount_chunk_counts`` (form button, weekly cron).
    chunk_count = fields.Integer(
        string="Chunk Count",
        readonly=True,
        default=0,
        copy=False,
        help="Number of chunks of the resources in this collection. Kept current "
        "when chunks or memberships change; recounted weekly.",
    )
    # KOENIG fork (9-pass review 2026-11-30, LLM-P1): the computed
    # ``chunk_ids`` (every chunk of every resource) is gone — the list, kanban
    # and form views loaded it through ``chunk_count``, ~6.17M chunk ids for
    # collection 3 on intranettest. The chunks are one click away
    # (``action_view_chunks``, domain on ``llm.knowledge.chunk.collection_ids``).

    # Default chunking settings for resources in this collection
    default_chunk_size = fields.Integer(
        string="Default Chunk Size",
        default=DEFAULT_CHUNK_SIZE,
        required=True,
        help="Default target size of chunks in tokens for resources in this collection",
        tracking=True,
    )
    default_chunk_overlap = fields.Integer(
        string="Default Chunk Overlap",
        default=DEFAULT_CHUNK_OVERLAP,
        required=True,
        help="Default number of tokens to overlap between chunks for resources in this collection",
        tracking=True,
    )

    default_chunker = fields.Selection(
        selection="_get_available_chunkers",
        string="Default Chunker",
        default="default",
        required=True,
        help="Default chunker to use for resources in this collection",
        tracking=True,
    )

    default_parser = fields.Selection(
        selection="_get_available_parsers",
        string="Default Parser",
        default="default",
        required=True,
        help="Default parser to use for resources in this collection",
        tracking=True,
    )

    @api.model
    def _get_available_parsers(self):
        return self.env["llm.resource"]._get_available_parsers()

    @api.model
    def _get_available_chunkers(self):
        return self.env["llm.resource"]._get_available_chunkers()

    def _collection_counts(self, query):
        """``{collection_id: count}`` of ``query`` (an ``SQL`` grouping by
        ``rel.collection_id``) for the saved records of ``self``."""
        ids = [collection_id for collection_id in self._origin.ids if collection_id]
        if not ids:
            return {}
        self.env.cr.execute(SQL(query, ids))
        return dict(self.env.cr.fetchall())

    @api.depends("resource_ids")
    def _compute_resource_count(self):
        """Counted in SQL on the relation table (KOENIG fork, LLM-P1):
        ``len(resource_ids)`` loaded ~481k resource ids per collection."""
        self.flush_model(["resource_ids"])
        counts = self._collection_counts(
            """
            SELECT rel.collection_id, count(*)
              FROM llm_knowledge_resource_collection_rel rel
             WHERE rel.collection_id = ANY(%s)
             GROUP BY rel.collection_id
            """
        )
        for record in self:
            record.resource_count = counts.get(record._origin.id, 0)

    # ------------------------------------------------------------------
    # Stored chunk count (KOENIG fork, U4)
    # ------------------------------------------------------------------

    def _flush_chunk_count_sources(self):
        """The delta queries read the relation and chunk tables in SQL."""
        self.flush_model(["resource_ids"])
        self.env["llm.resource"].flush_model(["collection_ids"])
        self.env["llm.knowledge.chunk"].flush_model(["resource_id"])

    @api.model
    def _shift_chunk_counts(self, resource_deltas):
        """Add ``{resource_id: delta}`` chunk deltas to the collections each
        resource belongs to, in one UPDATE (no recount)."""
        deltas = {rid: d for rid, d in resource_deltas.items() if rid and d}
        if not deltas:
            return
        self._flush_chunk_count_sources()
        self.env.cr.execute(
            SQL(
                """
                UPDATE llm_knowledge_collection c
                   SET chunk_count = COALESCE(c.chunk_count, 0) + s.delta
                  FROM (SELECT rel.collection_id, SUM(v.delta) AS delta
                          FROM llm_knowledge_resource_collection_rel rel
                          JOIN unnest(%s::int[], %s::int[]) AS v(resource_id, delta)
                            ON v.resource_id = rel.resource_id
                         GROUP BY rel.collection_id) s
                 WHERE c.id = s.collection_id
                """,
                list(deltas),
                list(deltas.values()),
            )
        )
        self.invalidate_model(["chunk_count"])

    @api.model
    def _shift_collection_chunk_counts(self, collection_deltas):
        """Add ``{collection_id: delta}`` to the stored chunk counts."""
        for cid, delta in collection_deltas.items():
            if cid and delta:
                self.env.cr.execute(
                    SQL(
                        "UPDATE llm_knowledge_collection SET chunk_count = COALESCE(chunk_count, 0) + %s WHERE id = %s",
                        delta,
                        cid,
                    )
                )
        self.invalidate_model(["chunk_count"])

    @api.model
    def _shift_chunk_counts_for_membership(self, changes):
        """Resources joined or left collections: ``changes`` is
        ``{collection_id: (added_resource_ids, removed_resource_ids)}``; the
        delta per collection is the chunks of the added resources minus the
        chunks of the removed ones (one count query over those resources)."""
        changes = {
            cid: (set(a), set(r)) for cid, (a, r) in changes.items() if cid and (a or r)
        }
        if not changes:
            return
        self._flush_chunk_count_sources()
        resource_ids = set()
        for added, removed in changes.values():
            resource_ids |= added | removed
        self.env.cr.execute(
            SQL(
                "SELECT resource_id, count(*) FROM llm_knowledge_chunk WHERE resource_id = ANY(%s) GROUP BY resource_id",
                list(resource_ids),
            )
        )
        per_resource = dict(self.env.cr.fetchall())
        deltas = {}
        for cid, (added, removed) in changes.items():
            delta = sum(per_resource.get(r, 0) for r in added) - sum(
                per_resource.get(r, 0) for r in removed
            )
            if delta:
                deltas[cid] = delta
        self._shift_collection_chunk_counts(deltas)

    def _recount_chunk_counts(self):
        """Recount the stored chunk count exactly, one statement per
        collection (bounded: never one query over all collections), and return
        ``{collection_id: (stored, real)}`` for the collections that drifted."""
        self._flush_chunk_count_sources()
        drift = {}
        for collection in self:
            self.env.cr.execute(
                SQL(
                    """
                    SELECT count(*)
                      FROM llm_knowledge_resource_collection_rel rel
                      JOIN llm_knowledge_chunk c ON c.resource_id = rel.resource_id
                     WHERE rel.collection_id = %s
                    """,
                    collection.id,
                )
            )
            real = self.env.cr.fetchone()[0]
            self.env.cr.execute(
                SQL(
                    "SELECT chunk_count FROM llm_knowledge_collection WHERE id = %s",
                    collection.id,
                )
            )
            stored = self.env.cr.fetchone()[0] or 0
            if stored != real:
                drift[collection.id] = (stored, real)
                self.env.cr.execute(
                    SQL(
                        "UPDATE llm_knowledge_collection SET chunk_count = %s WHERE id = %s",
                        real,
                        collection.id,
                    )
                )
        self.invalidate_model(["chunk_count"])
        if drift:
            _logger.warning(
                "llm_knowledge: chunk counts corrected (collection: stored → real): %s",
                drift,
            )
        return drift

    def action_recount_chunks(self):
        """Form button: recount this collection's chunks."""
        self._recount_chunk_counts()
        return True

    @api.model
    def _cron_recount_chunk_counts(self):
        """Weekly drift repair of the stored chunk counts."""
        # A handful of collections; every one is recounted on purpose.
        self.with_context(active_test=False).search([])._recount_chunk_counts()  # pylint: disable=no-search-all

    @api.model_create_multi
    def create(self, vals_list):
        """Extend create to initialize store collection if needed"""
        collections = super().create(vals_list)
        # resources given at create already carry their chunks (KOENIG, U4)
        self._shift_chunk_counts_for_membership(
            {c.id: (c.resource_ids.ids, ()) for c in collections if c.resource_ids}
        )
        for collection in collections:
            # Initialize the store if one is assigned
            if collection.store_id:
                collection._initialize_store()
            # Apply default chunk settings to resources if they exist
            if collection.resource_ids:
                collection._apply_default_settings_to_resources(
                    update_size=True,
                    update_overlap=True,
                    update_chunker=True,
                    update_parser=True,
                )
        return collections

    def _handle_resource_ids_change(self, old_resources_by_collection):
        """Handle changes to resource_ids field.

        Args:
            old_resources_by_collection: Dictionary mapping collection IDs to their previous resource IDs
        """
        for collection in self:
            old_resource_ids = old_resources_by_collection.get(collection.id, [])
            # KOENIG fork (LLM-P3): a set difference — the list membership
            # test was O(n²) (~2.3e11 comparisons at 481k resources).
            current_resource_ids = set(collection.resource_ids.ids)

            # Find resources that were removed from this collection
            removed_resource_ids = [
                rid for rid in old_resource_ids if rid not in current_resource_ids
            ]

            # Handle removed resources
            collection._handle_removed_resources(removed_resource_ids)

        return True

    def write(self, vals):
        """Override write to handle various field changes and their effects"""
        # Track embedding model and store changes
        embedding_model_changed = "embedding_model_id" in vals
        store_changed = "store_id" in vals

        # Track resources before the write if resource_ids is changing
        collections_resources = {}
        if "resource_ids" in vals:
            for collection in self:
                collections_resources[collection.id] = collection.resource_ids.ids

        # Track old embedding models and stores for cleanup
        old_embedding_models = {}
        old_stores = {}
        if embedding_model_changed or store_changed:
            for collection in self:
                old_embedding_models[collection.id] = collection.embedding_model_id.id
                old_stores[collection.id] = (
                    collection.store_id.id if collection.store_id else False
                )

        # Perform the write operation
        result = super().write(vals)

        # Handle changes to embedding model or store
        if embedding_model_changed or store_changed:
            for collection in self:
                # If store changed, initialize the new store
                if store_changed:
                    # First, clean up the old store if it existed
                    if old_stores.get(collection.id):
                        old_store = self.env["llm.store"].browse(
                            old_stores[collection.id]
                        )
                        if old_store.exists():
                            collection._cleanup_old_store(old_store)

                    if collection.store_id:
                        collection._initialize_store()

                    collection._reset_ready_resources(
                        success_message=_(
                            "Store changed. Reset {count} resources for re-embedding into the new store."
                        )
                    )
                if embedding_model_changed:
                    collection._reset_ready_resources(
                        success_message=_(
                            "Embedding model changed. Reset {count} resources for re-embedding."
                        )
                    )

        # Handle changes to chunking settings
        if (
            "default_chunk_size" in vals
            or "default_chunk_overlap" in vals
            or "default_chunker" in vals
            or "default_parser" in vals
        ):
            self._apply_default_settings_to_resources(
                update_size="default_chunk_size" in vals,
                update_overlap="default_chunk_overlap" in vals,
                update_chunker="default_chunker" in vals,
                update_parser="default_parser" in vals,
            )

        # Handle resource_ids changes
        if "resource_ids" in vals:
            # stored chunk count: chunks of joined minus left resources (U4)
            changes = {}
            for collection in self:
                old_ids = set(collections_resources.get(collection.id, []))
                new_ids = set(collection.resource_ids.ids)
                changes[collection.id] = (new_ids - old_ids, old_ids - new_ids)
            self._shift_chunk_counts_for_membership(changes)
            self._handle_resource_ids_change(collections_resources)

        return result

    def unlink(self):
        """Extend unlink to clean up store data"""
        for collection in self:
            # Clean up store data if a store is assigned
            if collection.store_id:
                try:
                    collection.store_id.delete_collection(collection.id)
                except Exception as e:
                    _logger.warning(f"Error deleting collection from store: {str(e)}")
        return super().unlink()

    def _initialize_store(self):
        """Initialize the store for this collection"""
        if not self.store_id:
            return False

        # Create collection in store if it doesn't exist
        collection_exists = self.store_id.collection_exists(self.id)
        _logger.info(f"collection exists {collection_exists}")
        if not collection_exists:
            created = self.store_id.create_collection(self.id)
            if not created:
                raise UserError(
                    _("Failed to create collection in store for collection %s")
                    % self.name
                )

        _logger.info(f"Initialized store for collection {self.name}")

    def _cleanup_old_store(self, old_store):
        """Clean up the old store when switching to a new one"""
        try:
            # Delete the collection from the old store
            if old_store.collection_exists(self.id):
                old_store.delete_collection(self.id)
            return True
        except Exception as e:
            _logger.warning(f"Error cleaning up old store: {str(e)}")
            return False

    def _reset_ready_resources(
        self, success_message="Reset {{count}} resources for re-embedding."
    ):
        """Finds ready resources, resets their state to 'chunked', and posts a message.

        KOENIG fork: id pages of ``RESOURCE_BATCH`` instead of filtering the
        whole ``resource_ids`` recordset (memory-safety plan 2026-11-30, M-O3).
        """
        self.ensure_one()
        count = 0
        for ids in self._resource_id_pages(SQL("r.state = 'ready'")):
            resources = self.env["llm.resource"].browse(ids)
            resources.write({"state": "chunked"})
            resources.invalidate_recordset()
            count += len(ids)
        if count:
            self._post_styled_message(
                success_message.format(count=count), message_type="info"
            )
        return count

    def action_view_resources(self):
        """Open a view with all resources in this collection"""
        self.ensure_one()
        return {
            "name": _("Collection Resources"),
            "view_mode": "list,form",
            "res_model": "llm.resource",
            # KOENIG fork (LLM-P2): a relational domain; ``id in resource_ids.ids``
            # put ~481k ids into the action and every search_read sent them back.
            "domain": [("collection_ids", "=", self.id)],
            "type": "ir.actions.act_window",
            "context": {"default_collection_ids": [(6, 0, [self.id])]},
        }

    def action_view_chunks(self):
        """Open a view with all chunks from resources in this collection"""
        self.ensure_one()

        return {
            "name": _("Collection Chunks"),
            "view_mode": "list,form",
            "res_model": "llm.knowledge.chunk",
            "domain": [("collection_ids", "=", self.id)],
            "type": "ir.actions.act_window",
        }

    def sync_resources(self):
        """
        Synchronize collection resources with domain filters.
        This will:
        1. Add new resources for records matching domain filters
        2. Remove resources that no longer match domain filters

        KOENIG fork (memory-safety plan 2026-11-30, M-O2): matching records are
        read in id pages of ``RESOURCE_BATCH`` (a domain can match all 2.78M
        attachments on intranettest), existing resources are looked up once
        per page instead of once per record, and the removal pass walks the
        collection in id pages instead of holding every kept resource.
        """
        for collection in self:
            if not collection.domain_ids:
                continue

            created_count = 0
            linked_count = 0
            # {model_id: (model_name, [domain, ...])} for the removal pass
            filters_by_model = {}

            # Process each model and its domain
            for domain_filter in collection.domain_ids.filtered(lambda d: d.active):
                model_name = domain_filter.model_name
                # Validate model exists
                if model_name not in self.env:
                    collection._post_styled_message(
                        _("Model '%(model)s' not found. Skipping.", model=model_name),
                        message_type="warning",
                    )
                    continue

                # KOENIG fork (LLM-P8): the domain widget writes ``uid`` /
                # ``context_today`` / ``time`` domains — evaluate them with the
                # usual domain context instead of failing with NameError.
                domain = safe_eval(
                    domain_filter.domain, collection._domain_eval_context()
                )
                model_id = domain_filter.model_id.id
                filters_by_model.setdefault(model_id, (model_name, []))[1].append(
                    domain
                )
                model_label = domain_filter.model_id.name

                found_any = False
                for record_ids in collection._domain_record_id_pages(
                    model_name, domain
                ):
                    found_any = True
                    created, linked = collection._sync_record_page(
                        model_name, model_id, record_ids
                    )
                    created_count += created
                    linked_count += linked

                if not found_any:
                    collection._post_styled_message(
                        _(
                            "No records found for model '%(model)s' with given domain.",
                            model=model_label,
                        ),
                        message_type="info",
                    )

            # Remove resources that no longer match any domains
            # (only from this collection, the resources are not deleted)
            removed_count = collection._remove_unmatched_resources(filters_by_model)

            # Post summary message
            if created_count > 0 or linked_count > 0 or removed_count > 0:
                collection._post_styled_message(
                    _(
                        "Synchronization complete: Created %(created)s new resources, "
                        "linked %(linked)s existing resources, "
                        "removed %(removed)s resources no longer matching domains.",
                        created=created_count,
                        linked=linked_count,
                        removed=removed_count,
                    ),
                    message_type="success",
                )
            else:
                collection._post_styled_message(
                    _("No changes made - collection is already in sync with domains."),
                    message_type="info",
                )

    def process_resources(self):
        """Process resources through retrieval, parsing, and chunking (up to chunked state)

        KOENIG fork: one id page of ``RESOURCE_BATCH`` resources per call and
        the cache released after each page (memory-safety plan 2026-11-30, M-O3).
        """
        for collection in self:
            for ids in collection._resource_id_pages():
                self.env["llm.resource"].browse(ids).process_resource()
                self.env.invalidate_all()

    def reindex_collection(self):
        """
        Reindex all resources in the collection.
        This will reset resource states from 'ready' to 'chunked',
        and recreate the collection in the store if necessary.
        """
        for collection in self:
            # If we have a store, recreate the collection
            if collection.store_id:
                try:
                    # Delete and recreate the collection in the store
                    if collection.store_id.collection_exists(collection.id):
                        collection.store_id.delete_collection(collection.id)

                    # Create the collection again
                    collection.store_id.create_collection(collection.id)

                    # Mark resources for re-embedding
                    reset_count = collection._reset_ready_resources(
                        success_message=_(
                            "Reset {count} resources for re-embedding with model %(model)s.",
                            model=collection.embedding_model_id.name,
                        )
                    )
                    if not reset_count:
                        collection._post_styled_message(
                            _("No resources found to reindex."), message_type="info"
                        )

                except Exception as e:
                    collection._post_styled_message(
                        _("Error reindexing collection: %(error)s", error=str(e)),
                        message_type="error",
                    )
            else:
                # For collections without a store, just reset resource states
                reset_count = collection._reset_ready_resources(
                    success_message=_(
                        "Reset {count} resources for re-embedding with model %(model)s.",
                        model=collection.embedding_model_id.name,
                    )
                )
                # KOENIG fork (LLM-N1): ``_reset_ready_resources`` posts the
                # reset message itself since 18.0.1.5.4; a second post here
                # doubled it.
                if not reset_count:
                    collection._post_styled_message(
                        _("No resources found to reindex."), message_type="info"
                    )

    def action_open_upload_wizard(self):
        """Open the upload resource wizard with this collection pre-selected"""
        self.ensure_one()
        return {
            "name": "Upload Resources",
            "type": "ir.actions.act_window",
            "res_model": "llm.upload.resource.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {
                "default_collection_id": self.id,
                "default_resource_name_template": "{filename}",
            },
        }

    def action_embed_resources(self, specific_resource_ids=None):
        """
        Action handler for embedding resources in the UI.
        Wraps the embed_resources method and returns a proper action dictionary.

        Args:
            specific_resource_ids: Optional list of resource IDs to process.
        """
        self.ensure_one()
        result = self.embed_resources(specific_resource_ids=specific_resource_ids)

        # Return a proper action dictionary with the result in context
        if result and result.get("success"):
            return True
        else:
            return {
                "type": "ir.actions.client",
                "tag": "display_notification",
                "params": {
                    "title": _("Embedding Failed"),
                    "message": _(
                        "Failed to embed resources. Check the logs for details."
                    ),
                    "type": "warning",
                    "sticky": False,
                },
            }

    def embed_resources(self, specific_resource_ids=None, batch_size=50):
        """
        Embed all chunked resources using the collection's embedding model and store.

        Args:
            specific_resource_ids: Optional list of resource IDs to process.
                                If provided, only chunks from these resources will be processed.
            batch_size: Number of chunks to process in each batch

        KOENIG fork (memory-safety plan 2026-11-30, M-O1): the target resources
        are walked in id pages of ``RESOURCE_BATCH`` and their chunks loaded in
        groups of about ``EMBED_GROUP_CHUNKS`` — the old single chunk search
        materialised every chunk of the collection (6.17M in collection 3 on
        intranettest). Resources are marked ready per group (and committed, as
        every batch already was) and the cache is released after each group.

        KOENIG fork (U39): chunks are batched per resource (``resource_id,
        sequence``) instead of the chunk order ``sequence, id``, which put the
        same-sequence chunks of every resource of the group into one batch; a
        chunk above the model's input limit is split before it is sent
        (``_split_oversized_chunks``); a batch the model refuses as input is
        retried chunk by chunk and the refused chunks are skipped with a
        recorded reason (``_embed_refused_batch_per_chunk``). Before, one
        oversized chunk kept 31 resources ``chunked`` and their 1,518 good
        chunks were embedded again every 2 h (intranettest, collection 3).
        """
        Chunk = self.env["llm.knowledge.chunk"]
        # KOENIG fork (LLM-P5): one result per collection — the ``return``
        # inside the loop embedded only the first collection of a multi-record
        # call.
        results = []
        for collection in self:
            if not collection.embedding_model_id:
                collection._post_styled_message(
                    _("No embedding model configured for this collection."),
                    message_type="warning",
                )
                continue

            # Ensure we have a store to use
            if not collection.store_id:
                collection._post_styled_message(
                    _("No vector store configured for this collection."),
                    message_type="warning",
                )
                continue

            # Ensure the collection exists in the store
            collection._initialize_store()

            # Resources of this collection to process: the given ids, else
            # every chunked resource.
            if specific_resource_ids:
                condition = SQL("r.id = ANY(%s)", list(specific_resource_ids))
            else:
                condition = SQL("r.state = 'chunked'")

            total_chunks, total_resources = collection._count_target_chunks(condition)
            if not total_chunks:
                message = _("No chunks found for resources in chunked state")
                if specific_resource_ids:
                    message += _(" for the specified resource IDs")
                collection._post_styled_message(message, message_type="info")
                continue
            _logger.info(
                f"Collection '{collection.name}': Starting embedding for {total_chunks} chunks from {total_resources} resources."
            )

            max_bytes = collection._embedding_max_input_bytes()
            processed_chunks_count = 0
            ready_count = 0
            batch_num = 0
            chunk_index = 0
            for page_ids in collection._resource_id_pages(condition):
                for group_ids in collection._embed_group_ids(page_ids):
                    chunks = Chunk.search(
                        [("resource_id", "in", group_ids)],
                        order="resource_id, sequence, id",
                    )
                    chunks = collection._split_oversized_chunks(chunks, max_bytes)
                    # Map resource ID to the set of its chunk IDs we intend to process
                    resource_target_chunks = defaultdict(set)
                    for chunk in chunks:
                        resource_target_chunks[chunk.resource_id.id].add(chunk.id)
                    # KOENIG fork (U39): chunks skipped by an earlier run are
                    # not sent again and do not keep their resource chunked.
                    skipped = chunks.filtered("embedding_skip_reason")
                    successfully_processed_chunk_ids = set(skipped.ids)
                    to_send = chunks - skipped

                    for i in range(0, len(to_send), batch_size):
                        batch = to_send[i : i + batch_size]
                        batch_start_index = chunk_index
                        batch_end_index = chunk_index + len(batch) - 1
                        chunk_index += len(batch)
                        _logger.info(
                            f"Processing batch {batch_num + 1} (chunks {batch_start_index}-{batch_end_index} of {total_chunks})..."
                        )
                        resource_ids_in_batch = set(batch.resource_id.ids)

                        try:
                            collection._embed_chunk_batch(batch)

                            # Mark chunks in this batch as successfully processed
                            successfully_processed_chunk_ids.update(batch.ids)
                            processed_chunks_count += len(batch)

                            _logger.info(
                                f"Batch {batch_num + 1} successful. Committing transaction."
                            )
                            # Commit transaction after each successful batch
                            self.env.cr.commit()
                        except Exception as e:
                            per_chunk = None
                            if collection._is_embedding_input_error(e):
                                per_chunk = collection._embed_refused_batch_per_chunk(
                                    batch
                                )
                            if per_chunk:
                                embedded, refused = per_chunk
                                successfully_processed_chunk_ids.update(embedded.ids)
                                successfully_processed_chunk_ids.update(refused.ids)
                                processed_chunks_count += len(embedded)
                                # pylint: disable=invalid-commit
                                # Same contract as the per-batch commit above.
                                self.env.cr.commit()
                                batch_num += 1
                                continue
                            # Format resource IDs for the message
                            resource_ids_str = ", ".join(
                                map(str, sorted(list(resource_ids_in_batch)))
                            )
                            error_msg = _(
                                "Error processing batch %d (chunks %d-%d, resources [%s]): %s"
                            ) % (
                                batch_num + 1,
                                batch_start_index,
                                batch_end_index,
                                resource_ids_str,
                                str(e),
                            )
                            _logger.error(error_msg)
                            collection._post_styled_message(
                                error_msg, message_type="error"
                            )
                            # Post messages to individual resources
                            self._post_resources_error(
                                resource_ids_in_batch, str(e), batch_num
                            )
                            # Continue with the next batch
                        batch_num += 1

                    # Mark the group's fully processed resources ready
                    ready_ids = [
                        res_id
                        for res_id, target_chunks in resource_target_chunks.items()
                        if target_chunks.issubset(successfully_processed_chunk_ids)
                    ]
                    if ready_ids:
                        self.env["llm.resource"].browse(ready_ids).write(
                            {"state": "ready"}
                        )
                        ready_count += len(ready_ids)
                        # pylint: disable=invalid-commit
                        # Same contract as the per-batch commit above: a
                        # restart loses at most one group, not the whole run.
                        self.env.cr.commit()
                    # Release the group's chunks and resources from the cache
                    self.env.invalidate_all()

            results.append(
                collection._finalize_embedding(
                    [], processed_chunks_count, already_marked=ready_count
                )
            )
        return self._merge_embedding_results(results)

    def _embed_chunk_batch(self, chunks):
        """Embed ``chunks`` and insert their vectors (one model call).

        KOENIG fork (LLM-P4): inside a savepoint, so a database error in the
        store insert (pgvector writes on this cursor) rolls back only this
        batch — without it the error message and every later batch failed with
        InFailedSqlTransaction. Raises what the model or the store raised.

        KOENIG fork (rag-copy-dedup C2): when the store keys vectors by text
        (``_known_content_hashes`` is not None), only texts without a vector
        are sent, each once — a chunk whose text already has a vector counts
        as embedded. intranettest attachments: 6.17 M chunks, 1.05 M distinct
        texts.
        """
        self.ensure_one()
        known = self._known_content_hashes(chunks)
        to_send = chunks
        if known is not None:
            to_send = self.env["llm.knowledge.chunk"]
            sent = set(known)
            for chunk in chunks:
                text_hash = content_hash(chunk.content)
                if text_hash in sent:
                    continue
                sent.add(text_hash)
                to_send |= chunk
            if not to_send:
                return
        texts = []
        metadata_list = []
        for chunk in to_send:
            texts.append(chunk.content)
            metadata = {
                "resource_id": chunk.resource_id.id,
                "resource_name": chunk.resource_id.name,
                "chunk_id": chunk.id,
                "sequence": chunk.sequence,
            }
            # Add custom metadata if present
            if chunk.metadata:
                metadata.update(chunk.metadata)
            metadata_list.append(metadata)
        with self.env.cr.savepoint():
            embeddings = self.embedding_model_id.embedding(texts)
            self.insert_vectors(
                vectors=embeddings, metadata=metadata_list, ids=to_send.ids
            )

    def _known_content_hashes(self, chunks):
        """Text keys of ``chunks`` that already have a vector in this
        collection's store for its embedding model, or ``None`` when the store
        does not key vectors by text (KOENIG fork, C2). Hook of the store
        service: ``<service>_known_content_hashes(collection_id, hashes)``."""
        self.ensure_one()
        store = self.store_id
        method = store and getattr(store, f"{store.service}_known_content_hashes", None)
        if not method:
            return None
        return method(self.id, {content_hash(chunk.content) for chunk in chunks})

    def _embedding_max_input_tokens(self):
        """Input limit in tokens of this collection's embedding model (KOENIG
        fork, U47). Hook: an addon that knows the model's input limit overrides
        it (koenig_ai_core uses the model registry's context window). Here:
        system parameter ``EMBED_MAX_INPUT_PARAM``, default
        ``DEFAULT_EMBED_MAX_INPUT_TOKENS`` — the fallback for unknown models."""
        value = self.env["ir.config_parameter"].sudo().get_param(EMBED_MAX_INPUT_PARAM)
        try:
            return int(value) if value else DEFAULT_EMBED_MAX_INPUT_TOKENS
        except ValueError:
            _logger.warning(
                "%s=%r is not a number; using %s",
                EMBED_MAX_INPUT_PARAM,
                value,
                DEFAULT_EMBED_MAX_INPUT_TOKENS,
            )
            return DEFAULT_EMBED_MAX_INPUT_TOKENS

    def _embedding_max_input_bytes(self):
        """UTF-8 bytes a chunk may have to be sent to the embedding model
        (KOENIG fork, U39): ``_embedding_max_input_tokens`` minus the margin."""
        return max(self._embedding_max_input_tokens() - EMBED_LIMIT_MARGIN_TOKENS, 64)

    def _split_oversized_chunks(self, chunks, max_bytes):
        """Replace every chunk above ``max_bytes`` UTF-8 bytes by pieces that
        fit (KOENIG fork, U39). The pieces are new chunks with the same
        sequence, created in text order; the oversized chunk is unlinked, which
        removes its vectors from every collection of its resource and keeps the
        stored chunk counts current. Returns the chunks of the same resources
        re-read in ``resource_id, sequence, id`` order when something was split,
        else ``chunks``."""
        oversized = chunks.filtered(lambda c: len(c.content.encode()) > max_bytes)
        if not oversized:
            return chunks
        Chunk = self.env["llm.knowledge.chunk"]
        for chunk in oversized:
            pieces = split_text_by_bytes(chunk.content, max_bytes)
            Chunk.create(
                [
                    {
                        "resource_id": chunk.resource_id.id,
                        "sequence": chunk.sequence,
                        "content": piece,
                        "metadata": dict(chunk.metadata or {}),
                    }
                    for piece in pieces
                ]
            )
            chunk.resource_id._post_styled_message(
                _(
                    "Chunk %(sequence)s had %(size)s bytes, above the embedding "
                    "input limit of %(limit)s bytes; it was split into %(count)s "
                    "chunks.",
                    sequence=chunk.sequence,
                    size=len(chunk.content.encode()),
                    limit=max_bytes,
                    count=len(pieces),
                ),
                message_type="info",
            )
        resource_ids = chunks.resource_id.ids
        oversized.unlink()
        return Chunk.search(
            [("resource_id", "in", resource_ids)],
            order="resource_id, sequence, id",
        )

    @api.model
    def _is_embedding_input_error(self, error):
        """True when ``error`` is the model refusing the input (HTTP 400, 413,
        422 — ``openai.BadRequestError`` and kin carry ``status_code``), not
        an outage or a budget stop (KOENIG fork, U39)."""
        return getattr(error, "status_code", None) in EMBED_INPUT_ERROR_STATUSES

    def _embed_refused_batch_per_chunk(self, batch):
        """Embed a refused ``batch`` chunk by chunk (KOENIG fork, U39).

        Returns ``(embedded, refused)`` when at least one chunk embedded: the
        refused chunks get ``embedding_skip_reason`` and a message on their
        resource. Returns ``None`` when nothing embedded — a refusal of every
        input (wrong model name, misconfiguration) is no fault of one input, so
        no chunk is skipped and the resources stay ``chunked``. A chunk that
        fails with another error (outage) is neither: its resource stays
        ``chunked`` and the next run retries it.
        """
        self.ensure_one()
        if len(batch) < 2:
            return None
        Chunk = self.env["llm.knowledge.chunk"]
        embedded = Chunk
        refused = []
        for chunk in batch:
            try:
                self._embed_chunk_batch(chunk)
            except Exception as e:  # noqa: BLE001 — sorted below, never swallowed silently
                if self._is_embedding_input_error(e):
                    refused.append((chunk, str(e)))
                else:
                    _logger.warning(
                        "Chunk %s: embedding failed (%s); retried next run",
                        chunk.id,
                        e,
                    )
                continue
            embedded |= chunk
        if not embedded:
            return None
        refused_chunks = Chunk
        for chunk, reason in refused:
            chunk.embedding_skip_reason = reason
            refused_chunks |= chunk
            _logger.warning(
                "Chunk %s of resource %s refused by the embedding model; skipped: %s",
                chunk.id,
                chunk.resource_id.id,
                reason,
            )
            chunk.resource_id._post_styled_message(
                _(
                    "Chunk %(sequence)s was refused by the embedding model and is "
                    "skipped (it has no vector): %(reason)s",
                    sequence=chunk.sequence,
                    reason=reason,
                ),
                message_type="warning",
            )
        return embedded, refused_chunks

    @api.model
    def _merge_embedding_results(self, results):
        """One collection: its result dict (unchanged contract); several: the
        sums, ``success`` when every collection succeeded; none: ``None``."""
        results = [result for result in results if result]
        if not results:
            return None
        if len(results) == 1:
            return results[0]
        return {
            "success": all(result.get("success") for result in results),
            "processed_chunks": sum(
                result.get("processed_chunks", 0) for result in results
            ),
            "processed_resources": sum(
                result.get("processed_resources", 0) for result in results
            ),
        }

    def _domain_eval_context(self):
        """Evaluation context of a domain-filter domain (KOENIG fork, LLM-P8),
        as ``ir.rule`` / ``ir.filters`` domains get it."""
        return {
            "uid": self.env.uid,
            "user": self.env.user,
            "time": safe_time,
            "datetime": safe_datetime,
            "context_today": lambda: fields.Date.context_today(self),
            "company_id": self.env.company.id,
            "company_ids": self.env.companies.ids,
        }

    def _post_resources_error(self, resource_ids, error_msg, batch_num):
        resources = self.env["llm.resource"].browse(list(resource_ids))
        for resource in resources:
            resource_error_msg = _(
                "Failed to process this resource in batch %d: %s"
            ) % (
                batch_num + 1,
                error_msg,
            )
            resource._post_styled_message(resource_error_msg, message_type="error")

    def _finalize_embedding(
        self, fully_processed_resource_ids, processed_chunks_count, already_marked=0
    ):
        """Mark ``fully_processed_resource_ids`` ready and post the summary.

        KOENIG fork: ``embed_resources`` marks resources ready per group and
        passes their number as ``already_marked`` (memory-safety plan
        2026-11-30, M-O1); ``fully_processed_resource_ids`` keeps working for
        callers that still pass ids.
        """
        # Update states only for fully processed resources
        if fully_processed_resource_ids:
            _logger.info(
                f"Updating state to 'ready' for {len(fully_processed_resource_ids)} fully processed resources."
            )
            self.env["llm.resource"].browse(list(fully_processed_resource_ids)).write(
                {"state": "ready"}
            )
            # Final commit after state updates
            self.env.cr.commit()

        doc_count = len(fully_processed_resource_ids or ()) + already_marked
        if doc_count:
            # Prepare message with resource details for clarity
            msg = _(
                "Successfully embedded %(chunks)s chunks from %(docs)s resources using %(model)s.",
                chunks=processed_chunks_count,
                docs=doc_count,
                model=self.embedding_model_id.name,
            )

            self._post_styled_message(msg, message_type="success")

            return {
                "success": True,
                "processed_chunks": processed_chunks_count,
                "processed_resources": doc_count,
            }
        else:
            # Check if any chunks were processed at all, even if no resource was fully completed
            if processed_chunks_count > 0:
                message = (
                    _(
                        "Processed %d chunks, but no resources were fully completed due to errors in some batches."
                    )
                    % processed_chunks_count
                )
            else:
                message = _(
                    "No chunks were successfully embedded. Check logs for errors."
                )

            _logger.warning(f"Collection '{self.name}': {message}")
            self._post_styled_message(message, message_type="warning")

            return {
                "success": False,
                "processed_chunks": processed_chunks_count,
                "processed_resources": 0,
            }

    def _apply_default_settings_to_resources(
        self,
        update_size=True,
        update_overlap=True,
        update_chunker=True,
        update_parser=True,
    ):
        """Apply collection chunk settings to all resources in this collection

        KOENIG fork: written in id pages of ``RESOURCE_BATCH`` (memory-safety
        plan 2026-11-30, M-O3).
        """
        for collection in self:
            # Only update the fields that were changed
            update_vals = {}
            if update_size:
                update_vals["target_chunk_size"] = collection.default_chunk_size
            if update_overlap:
                update_vals["target_chunk_overlap"] = collection.default_chunk_overlap
            if update_chunker:
                update_vals["chunker"] = collection.default_chunker
            if update_parser:
                update_vals["parser"] = collection.default_parser
            if not update_vals:
                continue
            for ids in collection._resource_id_pages():
                resources = self.env["llm.resource"].browse(ids)
                resources.write(update_vals)
                resources.invalidate_recordset()

    # ------------------------------------------------------------------
    # KOENIG fork: bounded-memory helpers (memory-safety plan 2026-11-30)
    # ------------------------------------------------------------------

    def _resource_id_pages(self, condition=None, batch_size=None):
        """Yield the ids of this collection's resources in ascending pages.

        Keyset paging (``r.id > last``) runs a fresh query per page, so the
        caller may change the yielded resources (state, collections) before
        asking for the next page. ``condition``: optional ``SQL`` filter on
        ``r`` (``llm_resource``).
        """
        self.ensure_one()
        batch_size = batch_size or RESOURCE_BATCH
        last_id = 0
        while True:
            self.env["llm.resource"].flush_model()
            self.flush_model(["resource_ids"])
            self.env.cr.execute(
                SQL(
                    """
                    SELECT r.id
                      FROM llm_resource r
                      JOIN llm_knowledge_resource_collection_rel rel
                        ON rel.resource_id = r.id AND rel.collection_id = %s
                     WHERE r.id > %s AND %s
                     ORDER BY r.id
                     LIMIT %s
                    """,
                    self.id,
                    last_id,
                    condition or SQL("TRUE"),
                    batch_size,
                )
            )
            ids = [row[0] for row in self.env.cr.fetchall()]
            if not ids:
                return
            yield ids
            if len(ids) < batch_size:
                return
            last_id = ids[-1]

    def _count_target_chunks(self, condition):
        """``(chunks, resources)`` counted in SQL for the embedding log/empty check."""
        self.ensure_one()
        self.env["llm.knowledge.chunk"].flush_model(["resource_id"])
        self.env["llm.resource"].flush_model(["state"])
        self.flush_model(["resource_ids"])
        self.env.cr.execute(
            SQL(
                """
                SELECT count(c.id), count(DISTINCT c.resource_id)
                  FROM llm_knowledge_chunk c
                  JOIN llm_resource r ON r.id = c.resource_id
                  JOIN llm_knowledge_resource_collection_rel rel
                    ON rel.resource_id = r.id AND rel.collection_id = %s
                 WHERE %s
                """,
                self.id,
                condition,
            )
        )
        return self.env.cr.fetchone()

    def _embed_group_ids(self, resource_ids):
        """Split ``resource_ids`` into groups of about ``EMBED_GROUP_CHUNKS``
        chunks (same grouping as ``koenig_ai_attachments._ai_embed_groups``).
        Resources without chunks are left out, as the old chunk search did."""
        self.env.cr.execute(
            SQL(
                "SELECT resource_id, count(*) FROM llm_knowledge_chunk"
                " WHERE resource_id = ANY(%s) GROUP BY resource_id",
                list(resource_ids),
            )
        )
        counts = dict(self.env.cr.fetchall())
        groups, current, size = [], [], 0
        for resource_id in resource_ids:
            if not counts.get(resource_id):
                continue
            current.append(resource_id)
            size += counts[resource_id]
            if size >= EMBED_GROUP_CHUNKS:
                groups.append(current)
                current, size = [], 0
        if current:
            groups.append(current)
        return groups

    def _domain_record_id_pages(self, model_name, domain):
        """Yield the ids of ``model_name`` records matching ``domain`` in
        ascending pages of ``RESOURCE_BATCH`` (keyset on id)."""
        model = self.env[model_name]
        last_id = 0
        while True:
            records = model.search(
                expression.AND([domain, [("id", ">", last_id)]]),
                order="id",
                limit=RESOURCE_BATCH,
            )
            if not records:
                return
            ids = records.ids
            yield ids
            if len(ids) < RESOURCE_BATCH:
                return
            last_id = ids[-1]

    def _sync_record_page(self, model_name, model_id, record_ids):
        """Create or link the resources of one page of matching records.

        One resource lookup and one collection-membership query per page
        replace the per-record ``search(limit=1)``. Returns ``(created, linked)``.
        """
        self.ensure_one()
        Resource = self.env["llm.resource"]
        existing = Resource.search(
            [("model_id", "=", model_id), ("res_id", "in", record_ids)]
        )
        found_res_ids = set(existing.mapped("res_id"))
        in_collection = set()
        if existing:
            Resource.flush_model(["collection_ids"])
            self.flush_model(["resource_ids"])
            self.env.cr.execute(
                SQL(
                    "SELECT resource_id FROM llm_knowledge_resource_collection_rel"
                    " WHERE collection_id = %s AND resource_id = ANY(%s)",
                    self.id,
                    existing.ids,
                )
            )
            in_collection = {row[0] for row in self.env.cr.fetchall()}
        to_link = existing.filtered(lambda r: r.id not in in_collection)
        if to_link:
            # Linked from the resource side: the collection-side write loads
            # every resource id of the collection before and after each write.
            to_link.write({"collection_ids": [(4, self.id)]})

        vals_list = []
        missing = [rid for rid in record_ids if rid not in found_res_ids]
        for record in self.env[model_name].browse(missing):
            # Create new resource with meaningful name
            if hasattr(record, "display_name") and record.display_name:
                name = record.display_name
            elif hasattr(record, "name") and record.name:
                name = record.name
            else:
                model_display = self.env["ir.model"]._get(model_name).name
                name = f"{model_display} #{record.id}"
            vals_list.append(
                {
                    "name": name,
                    "model_id": model_id,
                    "res_id": record.id,
                    "parser": "json",
                    "collection_ids": [(4, self.id)],
                }
            )
        if vals_list:
            Resource.create(vals_list)
        self.env.invalidate_all()
        return len(vals_list), len(to_link)

    def _remove_unmatched_resources(self, filters_by_model):
        """Remove (not delete) collection resources whose record no longer
        matches any active domain filter, one id page at a time.

        ``filters_by_model``: ``{model_id: (model_name, [domain, ...])}``.
        Returns the number of removed resources.
        """
        self.ensure_one()
        removed = 0
        for ids in self._resource_id_pages():
            self.env.cr.execute(
                SQL(
                    "SELECT id, model_id, res_id FROM llm_resource WHERE id = ANY(%s)",
                    ids,
                )
            )
            by_model = defaultdict(dict)
            for resource_id, model_id, res_id in self.env.cr.fetchall():
                by_model[model_id][res_id] = resource_id
            keep = set()
            for model_id, res_map in by_model.items():
                if model_id not in filters_by_model:
                    continue
                model_name, domains = filters_by_model[model_id]
                for domain in domains:
                    matched = self.env[model_name].search(
                        expression.AND([domain, [("id", "in", list(res_map))]])
                    )
                    keep.update(res_map[rid] for rid in matched.ids)
            gone = [rid for rid in ids if rid not in keep]
            if gone:
                # Resource-side write: same vector cleanup per resource
                # (_handle_collection_ids_change → _handle_removed_resources).
                self.env["llm.resource"].browse(gone).write(
                    {"collection_ids": [(3, self.id)]}
                )
                removed += len(gone)
            self.env.invalidate_all()
        return removed

    # Helper method for resource-collection relationship changes
    def _handle_removed_resources(self, removed_resource_ids):
        """Handle cleanup for resources that were removed from this collection.

        KOENIG fork (9-pass review 2026-11-30, LLM-P6): per page of
        ``RESOURCE_BATCH`` resources one ``delete_vectors`` call with all their
        chunk ids, one state reset write and ONE summary message on the
        collection — the per-resource loop made two chatter messages and one
        store call per resource (≈ 200k messages for a sync that removes 100k
        resources, in one transaction).

        Args:
            removed_resource_ids: List of resource IDs that were removed
        """
        self.ensure_one()
        if not removed_resource_ids:
            return True
        _logger.info(
            "%d resources were removed from collection %s",
            len(removed_resource_ids),
            self.id,
        )
        store_ready = bool(self.store_id) and self.store_id.collection_exists(self.id)
        Chunk = self.env["llm.knowledge.chunk"]
        removed_chunks = failed_pages = 0
        for page in split_every(RESOURCE_BATCH, list(removed_resource_ids)):
            resources = self.env["llm.resource"].browse(page)
            if store_ready:
                chunk_ids = Chunk.search([("resource_id", "in", list(page))]).ids
                if chunk_ids:
                    try:
                        self.delete_vectors(ids=chunk_ids)
                        removed_chunks += len(chunk_ids)
                    except Exception as e:  # noqa: BLE001 — the store may be down; keep the removal
                        failed_pages += 1
                        _logger.warning(
                            "Error removing vectors of %d resources from collection %s: %s",
                            len(page),
                            self.id,
                            e,
                        )
            # Reset resources that left every collection (one write per page).
            resources.filtered(
                lambda r: r.state == "ready" and not r.collection_ids
            ).write({"state": "chunked"})
            self.env.invalidate_all()
        if removed_chunks:
            self._post_styled_message(
                _(
                    "Vectors of %(chunks)s chunks removed for %(resources)s resources.",
                    chunks=removed_chunks,
                    resources=len(removed_resource_ids),
                ),
                "info",
            )
        if failed_pages:
            self._post_styled_message(
                _(
                    "Error removing vectors for %(pages)s of the removed resource pages; see the server log.",
                    pages=failed_pages,
                ),
                "warning",
            )
        return True

    def _handle_resource_removal(self, resource):
        """Handle cleanup when a resource is removed from this collection.

        This method:
        1. Removes vectors from the collection's store
        2. Posts appropriate messages

        Args:
            resource: The resource record that was removed
        """
        self.ensure_one()

        if self.store_id and self.store_id.collection_exists(self.id):
            # Get chunks for this resource
            chunks = resource.chunk_ids
            if chunks:
                try:
                    # Delete vectors using chunk IDs directly
                    self.delete_vectors(ids=chunks.ids)
                    _logger.info(
                        f"Removed vectors for {len(chunks)} chunks from resource {resource.id} in collection {self.id}"
                    )
                    self._post_styled_message(
                        _("Vectors removed for resource %s") % resource.name,
                        "info",
                    )
                    resource._post_styled_message(
                        _("Vectors removed from collection %s") % self.name,
                        "info",
                    )
                except Exception as e:
                    _logger.warning(
                        f"Error removing vectors for resource {resource.id} from collection {self.id}: {str(e)}"
                    )
                    self._post_styled_message(
                        _("Error removing vectors for resource %s") % resource.name,
                        "warning",
                    )
                    resource._post_styled_message(
                        _("Error removing vectors from collection %s") % self.name,
                        "warning",
                    )

        return True
