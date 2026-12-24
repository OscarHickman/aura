"""Regressions for failures that only showed up in the server's scheduled jobs."""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import requests

import run
from aura import briefs, email_digest, fetcher, llm, trends
from aura.vector_store import QdrantVectorStore

REPO = Path(__file__).resolve().parent.parent


def _groq_reply(text):
    return Mock(choices=[Mock(message=Mock(content=text))])


class TestEmailConfigDefaults(unittest.TestCase):
    def test_default_is_config_yaml_when_legacy_json_is_absent(self):
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "email_config.json"
            with patch.object(run, "LEGACY_EMAIL_CONFIG", missing):
                self.assertIsNone(run.default_email_config_path())
                missing.write_text("{}")
                self.assertEqual(run.default_email_config_path(), str(missing))

    def test_alternate_config_also_supplies_email_settings(self):
        cases = {"other.yaml": "other.yaml", "config.yaml": None}
        for config, expected in cases.items():
            with patch.object(run, "LEGACY_EMAIL_CONFIG", Path("/nonexistent")), \
                 patch.object(run, "load_config", return_value={}), \
                 patch.object(run, "cmd_email_digest") as command, \
                 patch("sys.argv", ["run.py", "--config", config, "email-digest"]):
                run.main()
            self.assertEqual(command.call_args.args[0].email_config, expected)


class TestPublicLinks(unittest.TestCase):
    def test_base_url_precedence(self):
        with patch.dict(os.environ, {"AURA_BASE_URL": "http://server/aura/"}):
            self.assertEqual(email_digest.resolve_base_url({}), "http://server/aura")
            self.assertEqual(email_digest.resolve_base_url({"base_url": "https://x"}), "https://x")

    def test_cli_digest_uses_the_web_app_persisted_secret(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ):
            os.environ.pop("AURA_SECRET_KEY", None)
            self.assertIsNone(email_digest.resolve_secret_key({}, td))
            (Path(td) / ".secret_key").write_text("persisted\n")
            self.assertEqual(email_digest.resolve_secret_key({}, td), "persisted")

    def test_deployment_sets_public_base_url(self):
        self.assertIn("AURA_BASE_URL", (REPO / "deploy/docker-compose.yml").read_text())


class TestWeeklyBriefWithoutEmail(unittest.TestCase):
    @patch("aura.briefs.generate_weekly_brief_content", return_value="<p>brief</p>")
    @patch("aura.briefs.RecommendationEngine")
    @patch("aura.email_digest.load_email_config", side_effect=ValueError("not configured"))
    def test_brief_is_saved_when_email_is_unavailable(self, _cfg, engine_cls, _gen):
        engine = engine_cls.return_value
        engine.db.get_brief.return_value = None
        result = briefs.send_weekly_brief_email("data", ["astro-ph.CO"], "m", "2026-12-21")
        engine.db.add_brief.assert_called_once_with("2026-12-21", "<p>brief</p>")
        self.assertEqual((result["status"], result["sent"]), ("generated", False))
        engine.close.assert_called_once()

    def test_fallback_accepts_lists_and_escapes_untrusted_text(self):
        html = briefs.build_fallback_brief_html(
            [{"arxiv_id": "1", "title": "<script>x</script>", "authors": ["Ada"],
              "categories": ["astro-ph.CO", "astro-ph.GA"], "summary": "s"}], "2026-12-21")
        self.assertIn("<li>astro-ph.GA</li>", html)
        self.assertNotIn("<script>", html)


class TestLlmFallbacks(unittest.TestCase):
    @patch("aura.llm.get_effective_providers_order", return_value=["ollama"])
    @patch("aura.llm._get_provider_setting", return_value=None)
    @patch("aura.llm.requests.post")
    def test_execute_llm_works_with_ollama_first(self, post, _setting, _order):
        post.return_value = Mock(status_code=200, json=lambda: {"response": " hello "})
        self.assertEqual(llm.execute_llm("p"), "hello")
        self.assertEqual(trends._generate_generic_text("p"), "hello")

    @patch("aura.llm._resolve_api_key", return_value="k")
    @patch("aura.llm._get_provider_setting", return_value=None)
    def test_groq_reasoning_models_get_room_and_empty_replies_fall_through(self, _s, _k):
        client = Mock()
        client.chat.completions.create.side_effect = [_groq_reply(""), _groq_reply("ok")]
        with patch("groq.Groq", return_value=client):
            self.assertEqual(llm.execute_llm("p", max_tokens=150, provider="groq"), "ok")
        for call in client.chat.completions.create.call_args_list:
            self.assertGreater(call.kwargs["max_tokens"], 1000)
            self.assertEqual(call.kwargs["extra_body"], {"reasoning_effort": "low"})

    @patch("aura.llm._resolve_api_key", return_value="secret-key")
    @patch("aura.llm._get_provider_setting", return_value="gemini-1.5-flash")
    @patch("aura.llm.requests.post")
    def test_execute_llm_google_needs_no_sdk_and_skips_retired_model(self, post, _s, _k):
        ok = {"candidates": [{"content": {"parts": [{"text": "gem"}]}}]}
        post.side_effect = [Mock(status_code=404), Mock(status_code=200, json=lambda: ok)]
        self.assertEqual(llm.execute_llm("p", provider="google"), "gem")
        self.assertNotIn("secret-key", post.call_args.args[0])

    @patch("aura.llm._get_provider_setting", return_value=None)
    @patch("aura.llm.requests.post")
    def test_google_summary_keeps_key_out_of_url(self, post, _s):
        post.return_value = Mock(status_code=404)
        llm._summarize_google("t", "a", api_key="secret-key")
        self.assertNotIn("secret-key", post.call_args.args[0])

    def test_retired_models_are_not_defaults(self):
        source = (REPO / "aura/llm.py").read_text() + (REPO / "aura/trends.py").read_text()
        for retired in ("llama-3.3-70b-versatile", "llama-3.1-8b-instant", '"gemini-1.5-', '"gemini-2.0-flash"', "claude-3-"):
            self.assertNotIn(retired, source)


class TestHonestFallback(unittest.TestCase):
    @patch("aura.llm.get_effective_providers_order", return_value=["extractive"])
    def test_deep_summary_without_ai_quotes_the_paper_only(self, _order):
        with patch("aura.llm.extract_text_from_pdf_url",
                   return_value="We measure the growth rate of structure with new galaxy data."):
            summary = llm.generate_full_summary("1", "http://x/1.pdf")
        self.assertIn("We measure the growth rate", summary)
        self.assertIn("not a full analysis", summary)
        self.assertNotIn("### Results", summary)


class TestArxivRetry(unittest.TestCase):
    @patch("aura.fetcher.time.sleep")
    @patch("aura.fetcher.requests.get")
    def test_rate_limit_then_success(self, get, sleep):
        limited = Mock(status_code=429, headers={"Retry-After": "20"})
        ok = Mock(status_code=200, headers={})
        get.side_effect = [limited, requests.Timeout(), ok]
        self.assertIs(fetcher._get_with_retry("u", {}, 1), ok)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [20, 30])

    @patch("aura.fetcher.time.sleep")
    @patch("aura.fetcher.requests.get")
    def test_permanent_error_is_not_retried(self, get, sleep):
        get.return_value = Mock(status_code=403, headers={})
        get.return_value.raise_for_status.side_effect = requests.HTTPError("403")
        with self.assertRaises(requests.HTTPError):
            fetcher._get_with_retry("u", {}, 1)
        sleep.assert_not_called()


class TestQdrantClientApi(unittest.TestCase):
    @patch("qdrant_client.QdrantClient")
    def test_search_uses_query_points(self, client_cls):
        client = Mock(spec=["get_collections", "create_collection", "query_points"])
        client.get_collections.return_value.collections = []
        client.query_points.return_value = SimpleNamespace(
            points=[SimpleNamespace(payload={"arxiv_id": "1"}, score=0.9)])
        client_cls.return_value = client
        store = QdrantVectorStore("http://q", None, "c", 2)
        self.assertEqual(store.search_similar(np.array([1.0, 0.0])), [("1", 0.9)])


class TestContainerEntrypoint(unittest.TestCase):
    def test_entrypoint_does_not_hide_an_invalid_migrate_call(self):
        self.assertNotIn("migrate --check", (REPO / "docker/entrypoint.sh").read_text())


if __name__ == "__main__":
    unittest.main()
