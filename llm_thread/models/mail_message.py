import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.osv import expression
from odoo.tools.sql import column_exists, create_column

_logger = logging.getLogger(__name__)


class MailMessage(models.Model):
    _inherit = "mail.message"

    user_vote = fields.Integer(
        string="User Vote",
        default=0,
        help="Vote status given by the user. 0: No vote, 1: Upvoted, -1: Downvoted.",
    )

    def _auto_init(self):
        """Create ``user_vote`` in SQL before the ORM fills its default.

        With ``default=0`` the ORM fills the new column with one UPDATE over every
        existing ``mail_message`` row — 6.58 M rows on production, over 7 minutes of
        release downtime on a production clone (2026-12-03). Existing messages have
        no vote; NULL reads as 0 for an Integer field and nothing filters on the
        stored value. Pattern: OCB ``hr_expense/models/product_template.py``
        ``_auto_init``; same fix as ``llm`` 18.0.1.10.2 for ``llm_role``/``is_error``.
        """
        if not column_exists(self.env.cr, "mail_message", "user_vote"):
            create_column(self.env.cr, "mail_message", "user_vote", "int4")
        return super()._auto_init()

    @api.model
    def _message_fetch(
        self, domain, search_term=None, before=None, after=None, around=None, limit=30
    ):
        """Override to filter only LLM messages for llm.thread model.

        For LLM threads, we only want to display messages that have an llm_role
        (user, assistant, tool), not system notifications or other message types
        that would clutter the AI conversation interface.
        """
        # Check if this is for an llm.thread model
        is_llm_thread = any(
            condition[0] == "model"
            and condition[1] == "="
            and condition[2] == "llm.thread"
            for condition in domain
            if isinstance(condition, (list, tuple)) and len(condition) == 3
        )

        if is_llm_thread:
            # Add LLM role filter for LLM threads - only show messages with llm_role
            llm_role_filter = [("llm_role", "!=", False)]
            domain = expression.AND([domain, llm_role_filter])

        # Call parent method with modified domain
        return super()._message_fetch(domain, search_term, before, after, around, limit)

    # pylint: disable=missing-return  # void store hook: mutates `store`, no return value
    def _extras_to_store(self, store, format_reply):
        """Add LLM-specific fields to the message store."""
        super()._extras_to_store(store, format_reply)

        tool_titles = self._llm_tool_titles()
        for message in self:
            data = {}

            # Add LLM-specific fields
            if hasattr(message, "llm_role") and message.llm_role:
                data["llm_role"] = message.llm_role
                # Set is_note=True for LLM messages to get the right bubble style
                data["is_note"] = True

            if hasattr(message, "user_vote"):
                data["user_vote"] = message.user_vote

            if hasattr(message, "body_json") and message.body_json:
                data["body_json"] = message.body_json

            # P-CHAT M2: surface is_error so the frontend can keep failed-run
            # error messages prominent (o-llm-message-error) and OUTSIDE the
            # steps drawer. Only sent when True (absent ⇒ falsy on the client).
            if hasattr(message, "is_error") and message.is_error:
                data["is_error"] = True

            # UI-13: the human tool title for the HUD step line ("Using
            # <title>…"). Only sent when the tool is known.
            title = tool_titles.get(message._llm_tool_name())
            if title:
                data["llm_tool_title"] = title

            if data:  # Only add to store if we have data
                store.add(message, data)

    def _llm_tool_name(self):
        """Technical tool name of a tool message, else ``""``."""
        self.ensure_one()
        if getattr(self, "llm_role", False) != "tool":
            return ""
        body_json = getattr(self, "body_json", None)
        if not isinstance(body_json, dict):
            return ""
        return body_json.get("tool_name") or ""

    def _llm_tool_titles(self):
        """``{tool name: title}`` for the tool messages in ``self`` (one query).

        sudo: a tool's display title is not sensitive, and a regular chat user
        may hold no read access to ``llm.tool`` records.
        """
        names = {name for name in (m._llm_tool_name() for m in self) if name}
        if not names:
            return {}
        tools = (
            self.env["llm.tool"]
            .sudo()
            .with_context(active_test=False)
            .search_read([("name", "in", list(names))], ["name", "title"])
        )
        return {tool["name"]: tool["title"] for tool in tools if tool["title"]}

    def set_user_vote(self, vote_value):
        """Sets the user vote on this message, performing validation checks.

        Only a user who may read the message votes (2026-11-13: without the
        explicit check any internal user could vote on another user's thread
        — the field reads below do not check mail.message access; the write
        is sudo). ``check_access('read')`` applies the document rule (the
        ``llm.thread`` owner rule) as OCB's mail.message does.
        """
        self.ensure_one()
        self.check_access("read")
        if self.llm_role not in ("assistant", "tool"):
            raise UserError(
                _(
                    "Voting is only allowed on messages generated by the assistant or a tool."
                )
            )
        if not isinstance(vote_value, int) or vote_value not in [-1, 0, 1]:
            raise ValidationError(
                _(
                    "Invalid vote value. Must be an integer: 1 (up), -1 (down), or 0 (none)."
                )
            )
        self.sudo().write({"user_vote": vote_value})
