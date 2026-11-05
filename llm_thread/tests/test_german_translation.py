"""German translation of llm_thread (König, user request 2026-11-05).

Up to 18.0.1.41.1 the module had no ``i18n/de.po``: the AI chat window
(buttons, notices, the "Unsupported file(s)" note) stayed English for German
users. Python texts come from the code translations, JS texts from the web
client translation bundle — both read ``i18n/de.po``.
"""

from odoo.tests import TransactionCase, tagged
from odoo.tools.translate import code_translations


@tagged("post_install", "-at_install")
class TestGermanTranslation(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env["res.lang"]._activate_lang("de_DE")

    def test_python_texts_are_german(self):
        _ = self.env(context=dict(self.env.context, lang="de_DE"))._
        self.assertEqual(_("Unsupported file(s)"), "Nicht unterstützte Datei(en)")
        self.assertEqual(
            _("These files will be skipped."), "Diese Dateien werden übersprungen."
        )

    def test_chat_window_texts_are_german(self):
        messages = code_translations.get_web_translations("llm_thread", "de_DE")[
            "messages"
        ]
        german = {message["id"]: message["string"] for message in messages}
        self.assertEqual(
            german.get("Analyzing your request…"), "Ihre Anfrage wird analysiert …"
        )
