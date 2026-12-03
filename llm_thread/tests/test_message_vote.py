from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged


@tagged("post_install", "-at_install")
class TestLlmMessageVote(TransactionCase):
    """Thumbs feedback on assistant answers (UX (d4), 2026-11-13).

    The chat shows thumbs up/down on the final answer and calls
    ``mail.message.set_user_vote``. Only a user who can read the message
    (the thread owner — ``llm.thread`` rule ``user_id = user``) may vote;
    the vote is stored with sudo because a regular user cannot write
    messages they did not author.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        provider = (
            cls.env["llm.provider"]
            .sudo()
            .create(
                {
                    "name": "Vote Provider",
                    "service": "openai",
                    "api_base": "https://test.example.com/v1",
                    "api_key": "sk-test-key",
                }
            )
        )
        model = (
            cls.env["llm.model"]
            .sudo()
            .create({"name": "vote-model", "provider_id": provider.id, "model_use": "chat"})
        )
        cls.owner = new_test_user(cls.env, login="llm_vote_owner", groups="base.group_user")
        cls.other = new_test_user(cls.env, login="llm_vote_other", groups="base.group_user")
        # Internal User plus the group llm_thread's access row names: Internal User again, or the AI
        # user group of a bridge such as koenig_ai_access that restricts AI chats — these users chat
        chat_group = cls.env.ref("llm_thread.access_llm_thread_user").group_id
        (cls.owner | cls.other).write({"groups_id": [(4, chat_group.id)]})
        cls.thread = (
            cls.env["llm.thread"]
            .sudo()
            .create(
                {
                    "name": "Vote thread",
                    "provider_id": provider.id,
                    "model_id": model.id,
                    "user_id": cls.owner.id,
                }
            )
        )
        cls.answer = cls.thread.message_post(body="<p>Answer</p>", llm_role="assistant", author_id=False)
        cls.question = cls.thread.message_post(
            body="<p>Question</p>", llm_role="user", author_id=cls.owner.partner_id.id
        )

    def test_owner_votes_and_clears(self):
        self.answer.with_user(self.owner).set_user_vote(1)
        self.assertEqual(self.answer.user_vote, 1)
        self.answer.with_user(self.owner).set_user_vote(-1)
        self.assertEqual(self.answer.user_vote, -1)
        self.answer.with_user(self.owner).set_user_vote(0)
        self.assertEqual(self.answer.user_vote, 0)

    def test_vote_reaches_the_chat_store(self):
        self.answer.sudo().write({"user_vote": 1})
        self.assertEqual(self.answer.to_store_format().get("user_vote"), 1)

    def test_other_user_cannot_vote_on_a_foreign_thread(self):
        with self.assertRaises(AccessError):
            self.answer.with_user(self.other).set_user_vote(1)
        self.assertEqual(self.answer.user_vote, 0)

    def test_user_messages_and_bad_values_are_refused(self):
        with self.assertRaises(UserError):
            self.question.with_user(self.owner).set_user_vote(1)
        with self.assertRaises(ValidationError):
            self.answer.with_user(self.owner).set_user_vote(2)
