"""v1.5 tests: model catalog/picker, options registry, status-line presets,
themes, and web search/fetch (all HTTP stubbed - no network)."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main
import webtools
from tests.helpers import capture
from tests.test_main import SessionTestCase


def _fake_http(payload, capture_list=None):
    def getter(url, headers=None, timeout=20, method="GET", body=None):
        if capture_list is not None:
            capture_list.append({"url": url, "headers": headers or {}, "method": method, "body": body})
        text = payload if isinstance(payload, str) else json.dumps(payload)
        return (url, text, "application/json")
    return getter


class ModelCatalogTests(SessionTestCase):
    def test_all_models_covers_every_provider(self):
        models = main.config.all_models()
        for provider in main.config.PROVIDERS:
            self.assertIn(provider.default_model, models)
            self.assertGreaterEqual(len(provider.models), 3)

    def test_group_models_recent_first_and_current_custom_last(self):
        groups = main.config.group_models(
            "custom/mystery-1",
            recent=["openai/gpt-4o", "anthropic/claude-opus-4-8"],
        )
        labels = [label for label, _ in groups]
        self.assertEqual(labels[0], "Recent")
        flat = [e for _l, entries in groups for e in entries]
        self.assertTrue(any(e["model"] == "custom/mystery-1" and e["current"] for e in flat))
        self.assertTrue(any(e["model"] == "openai/gpt-4o" and e["tag"] == "recent" for e in flat))

    def test_search_models_filters_case_insensitively(self):
        hits = main.config.search_models("SONNET", current_model="anthropic/claude-sonnet-5-5")
        self.assertTrue(hits)
        self.assertTrue(all("sonnet" in e["model"].lower() for e in hits))

    def test_choose_model_number_paste_and_filter(self):
        self.assertEqual(
            main.config.choose_model("openai/gpt-5.6", input_fn=lambda _p="": "1", print_fn=lambda *a: None),
            "openai/gpt-5.6",
        )
        self.assertEqual(
            main.config.choose_model("openai/gpt-5.6", input_fn=lambda _p="": "xai/grok-4", print_fn=lambda *a: None),
            "xai/grok-4",
        )
        self.assertEqual(
            main.config.choose_model("", input_fn=lambda _p="": "groq/gpt-oss-120b", print_fn=lambda *a: None),
            "groq/gpt-oss-120b",
        )
        self.assertEqual(
            main.config.choose_model("openai/gpt-5.6", input_fn=lambda _p="": "", print_fn=lambda *a: None),
            "openai/gpt-5.6",
        )
        self.assertIsNone(
            main.config.choose_model("openai/gpt-5.6", input_fn=lambda _p="": "q", print_fn=lambda *a: None)
        )

    def test_cmd_model_recent_and_search(self):
        self.s.recent_models = ["openai/gpt-4o"]
        with capture() as out:
            main.handle_command("/model recent", self.s)
        self.assertIn("openai/gpt-4o", out.getvalue())
        with capture() as out:
            main.handle_command("/model search claude", self.s)
        text = out.getvalue()
        self.assertIn("anthropic/claude-sonnet-5-5", text)
        self.assertIn("[flagship]", text) or self.assertIn("[balanced]", text) or self.assertIn("[fast/cheap]", text)


class OptionsTests(SessionTestCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir(parents=True)
        self.prev_home = os.environ.get("CLI_CODER_HOME")
        os.environ["CLI_CODER_HOME"] = str(self.home)
        self.addCleanup(self._restore_env)
        self._patchers = [
            patch.object(main.settings_mod, "user_home", lambda: self.home),
            patch.object(main, "settings_mod"),  # placeholder replaced below
        ]
        self._patchers.pop()
        self.settings = main.settings_mod.Settings({})
        self.s.settings = self.settings
        patcher = patch.object(main.settings_mod, "user_settings_path", lambda: self.home / "settings.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _restore_env(self):
        if self.prev_home is None:
            os.environ.pop("CLI_CODER_HOME", None)
        else:
            os.environ["CLI_CODER_HOME"] = self.prev_home

    def test_registry_covers_web_and_ui(self):
        keys = {o["key"] for o in main.OPTIONS_REGISTRY}
        for expected in ("webSearch.enabled", "webSearch.backend", "webFetch.enabled",
                         "ui.theme", "ui.statusLinePreset", "tools.approvalMode"):
            self.assertIn(expected, keys)

    def test_toggle_bool_flips_and_persists(self):
        option = next(o for o in main.OPTIONS_REGISTRY if o["key"] == "webSearch.enabled")
        self.assertEqual(main._option_value(self.settings, option, self.s), True)
        with capture():
            main._toggle_option(self.settings, option, self.s)
        self.assertEqual(self.settings.get("webSearch.enabled"), False)
        saved = (self.home / "settings.json").read_text(encoding="utf-8") if (self.home / "settings.json").exists() else "{}"
        self.assertIn("webSearch", saved)

    def test_options_ui_non_tty_prints_table(self):
        with patch.object(main.sys.stdin, "isatty", lambda: False), capture() as out:
            main.handle_command("/options-ui", self.s)
        text = out.getvalue()
        self.assertIn("CLI CODER options", text)
        self.assertIn("Web: search enabled", text)
        self.assertIn("Non-interactive", text)

    def test_options_alias_routes_to_settings(self):
        with capture() as out:
            main.handle_command("/options webSearch.enabled", self.s)
        self.assertIn("webSearch.enabled", out.getvalue())


class WebSearchBackendTests(unittest.TestCase):
    def test_resolve_max_per_session(self):
        self.assertEqual(webtools.resolve_max_per_session(None), 200)
        self.assertEqual(webtools.resolve_max_per_session(0), 200)
        self.assertEqual(webtools.resolve_max_per_session(-3), 200)
        self.assertEqual(webtools.resolve_max_per_session(10001), 200)
        self.assertEqual(webtools.resolve_max_per_session(42), 42)
        self.assertEqual(webtools.resolve_max_per_session(True), 200)

    def test_duckduckgo_html_parses_and_unwraps(self):
        body = """
        <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fa&amp;rut=x">First &amp; Title</a>
        <a class="result__snippet" href="//duckduckgo.com/l/?kh=-1">A snippet here</a>
        <a class="result__a" href="https://example.com/b">Second</a>
        """
        results = webtools.parse_duckduckgo_html(body, 5)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0].url, "https://example.com/a")
        self.assertIn("First", results[0].title)
        self.assertIn("snippet", results[0].snippet)

    def test_brave_backend(self):
        seen = []
        backend = webtools.BraveBackend(
            api_key="key-123",
            http_get=_fake_http({"web": {"results": [
                {"title": "Docs", "url": "https://example.com/docs", "description": "Read me"},
            ]}}, seen),
        )
        response = backend.search(webtools.SearchRequest("docs", num_results=3))
        self.assertEqual(response.provider, "brave")
        self.assertEqual(response.results[0].title, "Docs")
        self.assertEqual(seen[0]["headers"]["X-Subscription-Token"], "key-123")

    def test_tavily_body_and_domain_filter(self):
        seen = []
        backend = webtools.TavilyBackend(
            api_key="tvly-x",
            http_get=_fake_http({"results": [
                {"title": "Keep", "url": "https://docs.python.org/3", "content": "ok"},
                {"title": "Drop", "url": "https://spam.example/x", "content": "no"},
            ]}, seen),
        )
        response = backend.search(webtools.SearchRequest(
            "python", include_domains=["docs.python.org"], search_depth="advanced", topic="general"))
        self.assertEqual([r.title for r in response.results], ["Keep"])
        body = seen[0]["body"]
        self.assertEqual(body["search_depth"], "advanced")
        self.assertEqual(body["include_domains"], ["docs.python.org"])

    def test_exa_and_searxng_and_custom(self):
        exa = webtools.ExaBackend(api_key="k", http_get=_fake_http({"results": [
            {"title": "E", "url": "https://e.example", "text": "snip"}]}))
        self.assertEqual(exa.search(webtools.SearchRequest("q")).results[0].title, "E")

        searx = webtools.SearxngBackend(base_url="http://localhost:8888", http_get=_fake_http({"results": [
            {"title": "S", "url": "https://s.example", "content": "snip"}]}))
        self.assertEqual(searx.search(webtools.SearchRequest("q")).provider, "searxng")

        custom = webtools.CustomEndpointBackend(base_url="https://search.example/api", http_get=_fake_http([
            {"title": "C", "link": "https://c.example", "snippet": "snip"}]))
        response = custom.search(webtools.SearchRequest("q"))
        self.assertEqual(response.results[0].url, "https://c.example")

    def test_auto_backend_prefers_configured_key(self):
        settings = main.settings_mod.Settings({"webSearch": {"backend": "auto", "apiKey": "tvly-1"}})
        backend = webtools.resolve_backend(settings)
        self.assertEqual(backend.name, "tavily")

    def test_unknown_backend_is_friendly_error_envelope(self):
        settings = main.settings_mod.Settings({"webSearch": {"backend": "nope"}})
        text = webtools.execute_search(webtools.SearchRequest("q"), settings)
        self.assertIn("Web search failed", text)
        self.assertIn("do not invent", text)

    def test_format_dedupes_and_truncates(self):
        response = webtools.SearchResponse(query="q", provider="x", results=[
            webtools.SearchResultItem(title="A", url="https://a.example", snippet="s" * 900),
            webtools.SearchResultItem(title="A2", url="https://a.example", snippet="dup"),
        ])
        text = webtools.format_search_results(response)
        self.assertIn("(1 result(s), via x)", text)
        self.assertLessEqual(len(text), 8000 + 30)


class WebFetchTests(unittest.TestCase):
    def test_validate_blocks_private_and_credentials(self):
        for bad in ("http://localhost/x", "http://127.0.0.1/x", "http://10.0.0.5/x",
                    "http://192.168.1.2/x", "https://user:pass@example.com/x", "file:///etc/passwd"):
            with self.assertRaises(webtools.WebFetchError, msg=bad):
                webtools.validate_fetch_url(bad)
        self.assertEqual(webtools.validate_fetch_url("example.com/a?b=1"), "https://example.com/a?b=1")

    def test_html_to_text_extracts_title_links_and_skips_scripts(self):
        title, text = webtools.html_to_text(
            "<html><head><title>Hi</title><script>evil()</script></head>"
            "<body><h1>Head</h1><p>See <a href=\"/x\">there</a>.</p></body></html>",
            "https://example.com/dir/page",
        )
        self.assertEqual(title, "Hi")
        self.assertIn("Head", text)
        self.assertIn("](https://example.com/x)", text)
        self.assertNotIn("evil", text)

    def test_fetch_url_html_and_truncation(self):
        def getter(url, headers=None, timeout=20, **_kw):
            return (url, "<html><head><title>T</title></head><body><p>" + "word " * 500 + "</p></body></html>", "text/html")
        text = webtools.fetch_url("https://example.com/page", max_chars=300, fetcher=getter)
        self.assertIn("# T", text)
        self.assertTrue(text.endswith("[Content truncated.]") or len(text) <= 330)


class WebToolExecutionTests(SessionTestCase):
    def setUp(self):
        super().setUp()
        self.settings = main.settings_mod.Settings({})
        self.s.settings = self.settings
        self.s._web_http_get = _fake_http({"results": [
            {"title": "Result", "url": "https://example.com/r", "content": "snippet"}]})
        self.s.tools_enabled = True

    def test_web_search_tool_and_session_cap(self):
        self.settings.set("webSearch.backend", "tavily")
        self.settings.set("webSearch.apiKey", "tvly-x")
        text = main.execute_tool_call(self.s, "web_search", {"query": "cli coder"})
        self.assertIn("Result", text)
        self.assertEqual(self.s.web_search_count, 1)
        self.settings.set("webSearch.maxPerSession", 1)
        blocked = main.execute_tool_call(self.s, "web_search", {"query": "again"})
        self.assertIn("limit reached", blocked)

    def test_web_search_disabled_and_plan_blocked(self):
        self.settings.set("webSearch.enabled", False)
        text = main.execute_tool_call(self.s, "web_search", {"query": "x"})
        self.assertIn("disabled", text)
        self.s.approval_mode = "plan"
        text = main.execute_tool_call(self.s, "web_search", {"query": "x"})
        self.assertIn("plan mode", text)
        names = [t["function"]["name"] for t in main._tool_definitions(self.s)]
        self.assertNotIn("web_search", names)

    def test_web_fetch_tool(self):
        self.s._web_http_get = lambda url, headers=None, timeout=20, **_kw: (
            url, "<html><head><title>Page</title></head><body><p>Body</p></body></html>", "text/html")
        text = main.execute_tool_call(self.s, "web_fetch", {"url": "https://example.com/p"})
        self.assertIn("# Page", text)
        self.assertIn("Body", text)

    def test_slash_search_and_fetch(self):
        self.settings.set("webSearch.backend", "tavily")
        self.settings.set("webSearch.apiKey", "tvly-x")
        with capture() as out:
            main.handle_command("/search hello world", self.s)
        self.assertIn("Result", out.getvalue())
        self.s._web_http_get = lambda url, headers=None, timeout=20, **_kw: (
            url, "<html><head><title>P</title></head><body><p>B</p></body></html>", "text/html")
        with capture() as out:
            main.handle_command("/fetch https://example.com/p", self.s)
        self.assertIn("# P", out.getvalue())


class StatusLineAndThemeTests(SessionTestCase):
    def setUp(self):
        super().setUp()
        self.settings = main.settings_mod.Settings({})
        self.s.settings = self.settings
        self.s.usage.record(120, 30, 0.02)

    def test_presets_change_segments(self):
        default = main.ext.status_line_text(self.s, self.settings)
        self.assertIn("mode:", default)
        self.settings.set("ui.statusLinePreset", "compact")
        compact = main.ext.status_line_text(self.s, self.settings)
        self.assertNotIn("tok", compact)
        self.settings.set("ui.statusLinePreset", "detailed")
        detailed = main.ext.status_line_text(self.s, self.settings)
        self.assertIn("tok", detailed)

    def test_custom_template_expands(self):
        self.settings.set("ui.statusLine", "{model} :: {mode}")
        text = main.ext.status_line_text(self.s, self.settings)
        self.assertIn(self.s.model, text)
        self.assertIn("mode:", text)

    def test_statusline_command_preset_and_off(self):
        with capture() as out:
            main.handle_command("/statusline detailed", self.s)
        self.assertIn("preset: detailed", out.getvalue())
        with capture() as out:
            main.handle_command("/statusline off", self.s)
        self.assertIn("hidden", out.getvalue())

    def test_new_themes_resolve(self):
        for name in ("night", "ocean", "high-contrast"):
            theme = main.themes_mod.get_theme(name)
            self.assertEqual(set(theme), set(main.themes_mod.ROLES))
        self.assertIn("night", main.themes_mod.available_theme_names())
