from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, new_test_user, tagged


@tagged("post_install", "-at_install")
class TestLlmRegenerate(TransactionCase):
    """Regenerate / edit the last question (UX (d2)/(d3), 2026-11-13).

    ``llm_prepare_regenerate`` removes everything after the last user message
    (answers, tool steps, progress lines) and optionally replaces that
    message's text; the client then streams ``generate`` with
    ``regenerate_message_id`` — the question is answered again without being
    posted a second time.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        provider = (
            cls.env["llm.provider"]
            .sudo()
            .create(
                {
                    "name": "Regen Provider",
                    "service": "openai",
                    "api_base": "https://test.example.com/v1",
                    "api_key": "sk-test-key",
                }
            )
        )
        model = (
            cls.env["llm.model"]
            .sudo()
            .create({"name": "regen-model", "provider_id": provider.id, "model_use": "chat"})
        )
        cls.owner = new_test_user(cls.env, login="llm_regen_owner", groups="base.group_user")
        cls.other = new_test_user(cls.env, login="llm_regen_other", groups="base.group_user")
        # Internal User plus the group llm_thread's access row names: Internal User again, or the AI
        # user group of a bridge such as koenig_ai_access that restricts AI chats — these users chat
        chat_group = cls.env.ref("llm_thread.access_llm_thread_user").group_id
        (cls.owner | cls.other).write({"groups_id": [(4, chat_group.id)]})
        cls.thread = (
            cls.env["llm.thread"]
            .sudo()
            .create(
                {
                    "name": "Regen thread",
                    "provider_id": provider.id,
                    "model_id": model.id,
                    "user_id": cls.owner.id,
                }
            )
        )
        post = cls.thread.message_post
        cls.q1 = post(body="<p>Q1</p>", llm_role="user", author_id=cls.owner.partner_id.id)
        cls.a1 = post(body="<p>A1</p>", llm_role="assistant", author_id=False)
        cls.q2 = post(body="<p>Q2</p>", llm_role="user", author_id=cls.owner.partner_id.id)
        cls.tool = post(body="", llm_role="tool", author_id=False, body_json={"tool_name": "x"})
        cls.progress = post(body="<p>🔎 Searching…</p>", message_type="notification", author_id=False)
        cls.a2 = post(body="<p>A2</p>", llm_role="assistant", author_id=False)

    def test_regenerate_removes_everything_after_the_last_question(self):
        result = self.thread.with_user(self.owner).llm_prepare_regenerate()
        self.assertEqual(result["message_id"], self.q2.id)
        self.assertEqual(sorted(result["deleted_ids"]), sorted([self.tool.id, self.progress.id, self.a2.id]))
        self.assertTrue(self.q1.exists() and self.a1.exists() and self.q2.exists())
        self.assertFalse((self.tool | self.progress | self.a2).exists())

    def test_edit_replaces_the_question_text_as_plain_text(self):
        result = self.thread.with_user(self.owner).llm_prepare_regenerate(new_body="Q2 <b>edited</b> & more")
        self.assertEqual(result["message_id"], self.q2.id)
        self.assertIn("Q2 &lt;b&gt;edited&lt;/b&gt; &amp; more", self.q2.body)
        self.assertEqual(result["message"]["id"], self.q2.id)
        self.assertFalse(self.a2.exists())

    def test_empty_edit_is_refused(self):
        with self.assertRaises(UserError):
            self.thread.with_user(self.owner).llm_prepare_regenerate(new_body="   ")
        self.assertTrue(self.a2.exists())

    def test_other_user_cannot_regenerate(self):
        with self.assertRaises(AccessError):
            self.thread.with_user(self.other).llm_prepare_regenerate()
        self.assertTrue(self.a2.exists())

    def test_thread_without_a_question_is_refused(self):
        empty = self.thread.sudo().copy({"name": "empty"})
        empty.message_ids.unlink()
        with self.assertRaises(UserError):
            empty.with_user(self.owner).llm_prepare_regenerate()

    def test_generate_with_regenerate_id_answers_without_reposting(self):
        self.thread.with_user(self.owner).llm_prepare_regenerate()
        before = self.thread.message_ids
        seen = []

        def fake_generate_messages(thread_self, last_message=None):
            seen.append(last_message)
            return iter(())

        with patch.object(type(self.thread), "generate_messages", fake_generate_messages, create=True):
            list(self.thread.with_user(self.owner).generate(None, regenerate_message_id=str(self.q2.id)))
        self.assertEqual(self.thread.message_ids, before, "no new user message is posted")
        self.assertEqual(seen, [self.q2])

    def test_regenerate_id_of_another_thread_is_refused(self):
        other_thread = self.thread.sudo().copy({"name": "other"})
        foreign = other_thread.message_post(body="<p>X</p>", llm_role="user", author_id=False)
        with self.assertRaises(UserError):
            list(self.thread.with_user(self.owner).generate(None, regenerate_message_id=str(foreign.id)))
