"""German translation of llm_knowledge (König, user request 2026-11-05).

Up to 18.0.1.5.2 the module had no ``i18n/de.po``: collection messages stayed
English for German users. The reindex template keeps ``{count}`` (filled by
``_reset_ready_resources``) next to the ``%(model)s`` placeholder.
"""

from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestGermanTranslation(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env["res.lang"]._activate_lang("de_DE")

    def test_collection_messages_are_german(self):
        _ = self.env(context=dict(self.env.context, lang="de_DE"))._
        template = _(
            "Reset {count} resources for re-embedding with model %(model)s.",
            model="bge-m3",
        )
        self.assertEqual(
            template.format(count=3),
            "3 Ressourcen für das erneute Einbetten mit dem Modell bge-m3 zurückgesetzt.",
        )
        self.assertEqual(
            _("Error reindexing collection: %(error)s", error="timeout"),
            "Fehler beim Neuindizieren der Sammlung: timeout",
        )
