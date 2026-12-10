from odoo.exceptions import ValidationError
from odoo.tests.common import TransactionCase

from ..models.arguments_schema import validate_arguments_schema
from ..utils import render_template


class TestTranslationEnv(TransactionCase):
    """König translation-frame sweep 2026-12-10: both module functions translated with a bare ``_()``.

    ``render_template``'s frame holds the Jinja variable dict in a local named ``context``, so OCB ``_get_lang``
    read a prompt argument ``lang`` from it (or found no language outside a request); ``validate_arguments_schema``
    had no language at all outside a request. Both now translate with the caller's env.
    """

    def setUp(self):
        super().setUp()
        self.env["res.lang"]._activate_lang("de_DE")
        self.german = self.env(context=dict(self.env.context, lang="de_DE"))

    def test_schema_errors_use_the_env_language(self):
        with self.assertNoLogs("odoo.tools.translate", "WARNING"):
            valid, error = validate_arguments_schema(self.german, "{")
        self.assertFalse(valid)
        self.assertTrue(error.startswith("Ungültiges JSON: "), error)

    def test_template_error_uses_the_env_language_not_a_prompt_argument(self):
        # A prompt argument named "lang" must not choose the language of the error (the old frame lookup did).
        with self.assertRaises(ValidationError) as caught:
            render_template(
                template="{{ x", context={"lang": "en_US", "x": 1}, env=self.german
            )
        message = str(caught.exception)
        self.assertTrue(
            message.startswith("Konnte die Prompt-Vorlage nicht verarbeiten."), message
        )

    def test_env_is_required(self):
        with self.assertRaises(TypeError):
            render_template(template="Hi {{ x }}", context={"x": 1})  # pylint: disable=missing-kwoa
