"""KOENIG fork: cached prompt tokens in ``_openai_extract_usage``.

OpenAI-compatible providers report prompt-cache hits in
``usage.prompt_tokens_details.cached_tokens`` (OpenAI schema; Scaleway's
DeepSeek models also send ``created_cache_tokens`` — live probe 2026-11-12,
koenig_ai/docs_dev/research/RESEARCH_2026-11-12_prompt-cache-probe.md). The
normaliser flattens them to ``cached_tokens`` / ``cache_write_tokens`` so the
telemetry layer (koenig_ai_core trace + spend) never depends on the SDK
object shape. Pure unit test — no provider call.
"""

from types import SimpleNamespace

from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestOpenAIUsageCachedTokens(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Provider = cls.env["llm.provider"]

    def _extract(self, usage):
        return self.Provider._openai_extract_usage(SimpleNamespace(usage=usage))

    def test_sdk_object_with_cached_tokens(self):
        """SDK-object shape: details object with cached_tokens → flat key."""
        usage = SimpleNamespace(
            prompt_tokens=8160,
            completion_tokens=2,
            total_tokens=8162,
            prompt_tokens_details=SimpleNamespace(
                cached_tokens=7936, created_cache_tokens=0
            ),
        )
        out = self._extract(usage)
        self.assertEqual(out["prompt_tokens"], 8160)
        self.assertEqual(out["cached_tokens"], 7936)
        self.assertNotIn(
            "cache_write_tokens", out, "zero cache writes are not reported"
        )

    def test_dict_shape_with_cache_write(self):
        """Plain-dict shape (raw JSON): cache creation is kept separately."""
        usage = {
            "prompt_tokens": 7958,
            "completion_tokens": 3,
            "total_tokens": 7961,
            "prompt_tokens_details": {"cached_tokens": 0, "created_cache_tokens": 7936},
        }
        out = self._extract(usage)
        self.assertEqual(out["cached_tokens"], 0)
        self.assertEqual(out["cache_write_tokens"], 7936)

    def test_details_absent_keeps_old_shape(self):
        """``prompt_tokens_details: null`` (GLM / IONOS today) → no cache keys,
        the dict stays exactly the pre-fork shape."""
        usage = SimpleNamespace(
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
            prompt_tokens_details=None,
        )
        out = self._extract(usage)
        self.assertEqual(
            out, {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        )
