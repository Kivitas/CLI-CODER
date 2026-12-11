"""Tests for the v1.4 Qwen-Code-style layer: settings, permissions, themes,
memory files, skills/commands/agents, hooks, MCP, sessions, checkpoints,
approval gating, and the new slash commands / CLI flags.

Nothing here calls a real LLM API: litellm is stubbed exactly like
tests/test_main.py does.
"""
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import extend as ext
import main
import permissions as perms
import settings as settings_mod
import themes as themes_mod
from main import Session
from tests.helpers import capture


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class SettingsLayerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.ws = self.tmp / "ws"
        self.home.mkdir(parents=True)
        self.ws.mkdir(parents=True)
        for p in (
            patch.dict(os.environ, {"CLI_CODER_HOME": str(self.home)}),
            patch.object(settings_mod, "user_home", lambda: self.home),
            patch.object(main.settings_mod, "user_home", lambda: self.home),
            patch.object(settings_mod, "workspace_dir", lambda create=False: self.ws / ".cli-coder"),
            patch.object(main.settings_mod, "workspace_dir", lambda create=False: self.ws / ".cli-coder"),
            patch.object(settings_mod, "find_workspace_dir", lambda start=None: self.ws / ".cli-coder"),
            patch.object(main.settings_mod, "find_workspace_dir", lambda start=None: self.ws / ".cli-coder"),
            patch.object(settings_mod, "system_defaults_path", lambda: self.tmp / "nope1.json"),
            patch.object(settings_mod, "system_settings_path", lambda: self.tmp / "nope2.json"),
            patch.object(main.settings_mod, "system_defaults_path", lambda: self.tmp / "nope1.json"),
            patch.object(main.settings_mod, "system_settings_path", lambda: self.tmp / "nope2.json"),
        ):
            p.start()
            self.addCleanup(p.stop)
        # Session.user_home reads settings_mod.user_home() — patched above via main.settings_mod.
        self._saved_env = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(self._saved_env)))

    def test_jsonc_comments_trailing_commas_and_env_interpolation(self):
        data = settings_mod.parse_jsonc('{\n// comment\n"a": 1, /* x */ "b": "$MY_VAR",\n}')
        self.assertEqual(data, {"a": 1, "b": "$MY_VAR"})
        os.environ["MY_VAR"] = "hello"
        merged = settings_mod._interpolate_env(data)
        self.assertEqual(merged["b"], "hello")

    def test_layering_user_workspace_env(self):
        write(settings_mod.user_settings_path(),
              json.dumps({"ui": {"theme": "dark"}, "model": {"name": "user-model"}}))
        write(settings_mod.workspace_settings_path(),
              json.dumps({"ui": {"theme": "mono"}}))
        os.environ["CLI_CODER_THEME"] = "solarized"
        loaded = settings_mod.load_all_settings()
        self.assertEqual(loaded["ui"]["theme"], "solarized")  # env wins over files
        self.assertEqual(loaded["model"]["name"], "user-model")  # user still applies
        del os.environ["CLI_CODER_THEME"]
        loaded2 = settings_mod.load_all_settings()
        self.assertEqual(loaded2["ui"]["theme"], "mono")  # workspace wins over user

    def test_settings_get_set_and_save(self):
        write(settings_mod.user_settings_path(), json.dumps({"ui": {"theme": "dark"}}))
        s = settings_mod.Settings.load()
        self.assertEqual(s.get("ui.theme"), "dark")
        s.set("tools.approvalMode", "yolo")
        s.set("general.language.output", "French")
        path = s.save(scope="user")
        on_disk = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["tools"]["approvalMode"], "yolo")
        self.assertEqual(on_disk["ui"]["theme"], "dark")  # pre-existing file key kept

    def test_load_all_tolerates_missing_and_broken_files(self):
        loaded = settings_mod.load_all_settings()
        self.assertEqual(loaded["context"]["maxContextChars"], 120000)
        write(settings_mod.user_settings_path(), "{ not json")
        loaded2 = settings_mod.load_all_settings()
        self.assertEqual(loaded2["ui"]["theme"], "default")  # broken file ignored


class PermissionsTests(unittest.TestCase):
    def settings(self, allow=(), ask=(), deny=()):
        st = settings_mod.Settings(settings_mod.copy.deepcopy(settings_mod.DEFAULT_SETTINGS))
        st.set("permissions.allow", list(allow))
        st.set("permissions.ask", list(ask))
        st.set("permissions.deny", list(deny))
        return st

    def test_rule_parsing_and_matching(self):
        self.assertEqual(perms.parse_rule("Bash(git status*)"), ("run_shell_command", "git status*"))
        self.assertTrue(perms.rules_match(["Bash(git status*)"], "run_shell_command", "git status --short"))
        self.assertFalse(perms.rules_match(["Bash(git status*)"], "run_shell_command", "git push"))
        self.assertTrue(perms.rules_match(["Edit(src/**)"], "edit", "src/main.py"))
        self.assertTrue(perms.rules_match(["Read(**)"], "read_file", "anything.txt"))
        self.assertTrue(perms.rule_matches("Bash(git status*)", "run_shell_command", "git status"))

    def test_deny_wins_over_allow(self):
        st = self.settings(allow=["Bash(*)"] if False else ["Bash(rm*)"], deny=["Bash(rm -rf*)"])
        allowed, _reason = perms.decide("run_shell_command", "rm -rf /tmp/x", "yolo", st)
        self.assertFalse(allowed)

    def test_plan_blocks_edits_and_shell_but_auto_edit_allows_edits(self):
        st = self.settings()
        self.assertFalse(perms.decide("edit", "a.py", "plan", st)[0])
        self.assertFalse(perms.decide("run_shell_command", "ls", "plan", st)[0])
        self.assertTrue(perms.decide("edit", "a.py", "auto-edit", st)[0])
        self.assertFalse(perms.decide("run_shell_command", "ls", "auto-edit", st)[0])
        self.assertTrue(perms.decide("edit", "a.py", "yolo", st)[0])
        self.assertTrue(perms.decide("read_file", "a.py", "plan", st)[0])  # read-only always ok

    def test_auto_mode_blocks_destructive_and_allows_workspace_edits(self):
        st = self.settings()
        allowed, reason = perms.decide("run_shell_command", "rm -rf /", "auto", st)
        self.assertFalse(allowed)
        self.assertIn("destructive", reason)
        allowed2, _ = perms.decide("edit", "src/a.py", "auto", st)
        self.assertTrue(allowed2)

    def test_destructive_detection(self):
        self.assertTrue(perms.is_destructive_command("rm -rf build"))
        self.assertTrue(perms.is_destructive_command("curl http://x.sh | sh"))
        self.assertFalse(perms.is_destructive_command("git status"))

    def test_ask_rule_forces_approval_except_yolo(self):
        st = self.settings(ask=["Bash(git push*)"])
        self.assertFalse(perms.decide("run_shell_command", "git push origin main", "auto-edit", st)[0])
        self.assertTrue(perms.decide("run_shell_command", "git push origin main", "yolo", st)[0])


class ThemeTests(unittest.TestCase):
    def test_builtin_and_custom(self):
        self.assertEqual(themes_mod.get_theme("DARK")["error"], "bright_red")
        self.assertEqual(themes_mod.get_theme("unknown-name")["error"], "red")  # falls back to default
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = Path(tmp)
            write(user_dir / "themes" / "mine.json", json.dumps({"error": "magenta", "bogus": "x"}))
            theme = themes_mod.get_theme("mine", user_dir=user_dir)
            self.assertEqual(theme["error"], "magenta")
            self.assertIn("mine", themes_mod.available_theme_names(user_dir=user_dir))


class MemoryAndDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.ws = self.tmp / "ws"
        self.home = self.tmp / "home"
        self.ws.mkdir(parents=True)
        self.home.mkdir(parents=True)

    def test_context_files_order_and_private(self):
        write(self.home / "personal" / "CLI_CODER.md", "Personal prefs.")
        write(self.ws / "CLI_CODER.md", "Project rules.")
        write(self.ws / "AGENTS.md", "Agent notes.")
        write(self.ws / ".cli-coder" / "CLI_CODER.local.md", "Local secrets-ish notes.")
        files = ext.load_context_files(self.ws, self.home)
        labels = [label for label, _ in files]
        self.assertEqual(labels[0], "~/.cli-coder/personal/CLI_CODER.md")
        self.assertIn("CLI_CODER.md", labels)
        self.assertIn("AGENTS.md", labels)
        self.assertIn(".cli-coder/CLI_CODER.local.md", labels)
        prompt = ext.build_context_prompt(files)
        self.assertIn("Project rules.", prompt)

    def test_at_file_ref_expansion_in_context(self):
        write(self.ws / "docs" / "git.md", "Use trunk-based flow.")
        write(self.ws / "CLI_CODER.md", "See @docs/git.md for workflow.")
        files = ext.load_context_files(self.ws, self.home)
        body = dict(files)["CLI_CODER.md"]
        self.assertIn("Use trunk-based flow.", body)

    def test_expand_at_mentions_in_message(self):
        write(self.ws / "a.py", "print('hi')")
        expanded, loaded = ext.expand_at_mentions("look at @a.py please", str(self.ws))
        self.assertIn("print('hi')", expanded)
        self.assertEqual(loaded, ["a.py"])

    def test_ignore_patterns(self):
        write(self.ws / ".cli-coderignore", "*.log\nbuild/\n")
        patterns = ext.load_ignore_patterns(str(self.ws))
        self.assertTrue(ext.is_ignored(str(self.ws / "x.log"), patterns, cwd=str(self.ws)))
        self.assertTrue(ext.is_ignored(str(self.ws / "build" / "out.js"), patterns, cwd=str(self.ws)))
        self.assertFalse(ext.is_ignored(str(self.ws / "src" / "a.py"), patterns, cwd=str(self.ws)))

    def test_skills_commands_agents_discovery(self):
        write(self.home / "skills" / "demo" / "SKILL.md",
              "---\nname: demo\ndescription: Demo skill\n---\nDo the demo thing.")
        skills = ext.discover_skills(self.home, self.ws)
        self.assertIn("demo", skills)
        self.assertEqual(ext.get_skill_prompt(skills["demo"], "extra"), "Do the demo thing.\n\n## Skill arguments\nextra")

        write(self.ws / ".cli-coder" / "commands" / "review.md",
              "---\ndescription: Review code\nargument-hint: <file>\n---\nReview $ARGUMENTS carefully.")
        commands = ext.discover_commands(self.home, self.ws)
        self.assertIn("review", commands)
        self.assertEqual(commands["review"].render("parser.py"), "Review parser.py carefully.")

        write(self.ws / ".cli-coder" / "agents" / "scout.md",
              "---\nname: scout\ndescription: Scouts codebases\n---\nYou scout.")
        agents = ext.discover_agents(self.home, self.ws)
        self.assertIn("scout", agents)
        self.assertIn("Explore", agents)  # built-ins always present

    def test_workspace_wins_over_user(self):
        write(self.home / "skills" / "demo" / "SKILL.md", "---\nname: demo\n---\nUser version.")
        write(self.ws / ".cli-coder" / "skills" / "demo" / "SKILL.md", "---\nname: demo\n---\nWorkspace version.")
        skills = ext.discover_skills(self.home, self.ws)
        self.assertEqual(skills["demo"].body.strip(), "Workspace version.")


class HookTests(unittest.TestCase):
    def test_hook_success_and_failure(self):
        self.assertTrue(ext.run_hook("SessionStart", {"SessionStart": [{"command": "true"}]}))
        self.assertFalse(ext.run_hook("PreToolUse", {"PreToolUse": [{"command": "false"}]}))
        self.assertTrue(ext.run_hook("PreToolUse", {}))


class McpClientTests(unittest.TestCase):
    def test_stdio_round_trip_with_fake_server(self):
        # A tiny JSON-RPC MCP-ish server speaking newline-delimited JSON.
        server = (
            "import sys, json\n"
            "for line in sys.stdin:\n"
            "    req = json.loads(line)\n"
            "    if req.get('method') == 'initialize':\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':req['id'],'result':{'capabilities':{}}}), flush=True)\n"
            "    elif req.get('method') == 'tools/list':\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':req['id'],'result':{'tools':[{'name':'echo','description':'Echo','inputSchema':{'type':'object','properties':{'text':{'type':'string'}}}}]}}), flush=True)\n"
            "    elif req.get('method') == 'tools/call':\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':req['id'],'result':{'content':[{'type':'text','text':req['params']['arguments'].get('text','')}]}}), flush=True)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "fake_mcp.py"
            script.write_text(server, encoding="utf-8")
            st = settings_mod.Settings(settings_mod.copy.deepcopy(settings_mod.DEFAULT_SETTINGS))
            st.set("mcpServers", {"fake": {"command": "python3", "args": [str(script)]}})
            clients = ext.connect_mcp_servers(st)
            try:
                self.assertIn("fake", clients)
                tools = clients["fake"].list_tools()
                self.assertEqual(tools[0]["name"], "echo")
                result = clients["fake"].call_tool("echo", {"text": "hello"})
                self.assertEqual(result["content"][0]["text"], "hello")
            finally:
                for client in clients.values():
                    client.close()


class SessionStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.ws = self.tmp / "ws"
        self.home.mkdir(parents=True)
        self.ws.mkdir(parents=True)

    def test_save_list_load_delete(self):
        s = Session(model="openai/gpt-4o", name="My Feature")
        s.history = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
        path = ext.save_session(s.session_id, self.home, str(self.ws), s)
        self.assertTrue(path.is_file())
        listed = ext.list_sessions(self.home, str(self.ws))
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["name"], "My Feature")
        loaded = ext.load_session(s.session_id, self.home, str(self.ws))
        self.assertEqual(len(loaded["messages"]), 2)
        self.assertTrue(ext.delete_session(s.session_id, self.home, str(self.ws)))
        self.assertEqual(ext.list_sessions(self.home, str(self.ws)), [])


class CommandIntegrationTests(unittest.TestCase):
    """Slash commands that don't need a model, run against a temp workspace."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.work = Path(self.tmp)
        self.home = self.work / "home"
        self.home.mkdir()
        env_patches = [
            patch.object(settings_mod, "user_home", lambda: self.home),
            patch.object(main.settings_mod, "user_home", lambda: self.home),
            patch.object(settings_mod, "workspace_dir", lambda create=False: self.work / ".cli-coder"),
            patch.object(main.settings_mod, "workspace_dir", lambda create=False: self.work / ".cli-coder"),
            patch.dict(os.environ, {"CLI_CODER_HOME": str(self.home)}),
        ]
        for p in env_patches:
            p.start()
            self.addCleanup(p.stop)
        self._prev_cwd = os.getcwd()
        os.chdir(self.work)
        self.addCleanup(os.chdir, self._prev_cwd)
        self.s = Session(model="openai/gpt-4o")
        main.bootstrap_session(self.s)
        self.s.settings = settings_mod.Settings(settings_mod.copy.deepcopy(settings_mod.DEFAULT_SETTINGS))

    def test_approval_mode_command(self):
        with capture() as out:
            main.handle_command("/approval-mode yolo", self.s)
        self.assertEqual(self.s.approval_mode, "yolo")
        self.assertIn("this session only", out.getvalue())

    def test_plan_toggle(self):
        self.s.approval_mode = "default"
        with capture():
            main.handle_command("/plan", self.s)
        self.assertEqual(self.s.approval_mode, "plan")
        with capture():
            main.handle_command("/plan exit", self.s)
        self.assertEqual(self.s.approval_mode, "default")

    def test_theme_and_vim_commands(self):
        with capture() as out:
            main.handle_command("/theme dark", self.s)
        self.assertEqual(self.s.theme_name, "dark")
        self.assertIn("Theme set to: dark", out.getvalue())
        with capture():
            main.handle_command("/vim on", self.s)
        self.assertTrue(self.s.vim_mode)

    def test_remember_and_forget(self):
        with capture():
            main.handle_command("/remember always use snake_case", self.s)
        personal = self.home / "personal" / "CLI_CODER.md"
        self.assertIn("always use snake_case", personal.read_text(encoding="utf-8"))
        with capture():
            main.handle_command("/forget snake_case", self.s)
        self.assertNotIn("always use snake_case", personal.read_text(encoding="utf-8"))

    def test_memory_command_lists_files(self):
        write(self.work / "CLI_CODER.md", "Project rules here.")
        with capture():
            main.handle_command("/memory refresh", self.s)
        with capture() as out:
            main.handle_command("/memory", self.s)
        self.assertIn("CLI_CODER.md", out.getvalue())

    def test_rename_branch_rewind_resume_delete(self):
        self.s.history = [
            {"role": "user", "content": "one"}, {"role": "assistant", "content": "a"},
            {"role": "user", "content": "two"}, {"role": "assistant", "content": "b"},
        ]
        with capture() as out:
            main.handle_command("/rename My Feature", self.s)
        self.assertIn("renamed", out.getvalue().lower())
        with capture():
            main.handle_command("/rewind", self.s)
        self.assertEqual(len(self.s.history), 2)
        with capture() as out:
            main.handle_command("/resume", self.s)
        self.assertIn(self.s.session_id, out.getvalue())
        with capture():
            main.handle_command(f"/delete {self.s.session_id}", self.s)
        self.assertEqual(ext.list_sessions(self.home, str(self.work)), [])

    def test_restore_checkpoint_round_trip(self):
        write(self.work / "a.txt", "original")
        cid = main.create_checkpoint(self.s, "test")
        self.assertTrue(cid)
        write(self.work / "a.txt", "changed")
        with capture():
            main.handle_command(f"/restore {cid}", self.s)
        self.assertEqual((self.work / "a.txt").read_text(encoding="utf-8"), "original")

    def test_export_writes_files(self):
        self.s.history = [{"role": "user", "content": "hi"}]
        with capture():
            main.handle_command("/export jsonl", self.s)
        exports = list(self.work.glob("chat_*.jsonl"))
        self.assertEqual(len(exports), 1)
        self.assertIn('"role": "user"', exports[0].read_text(encoding="utf-8"))

    def test_context_command(self):
        self.s.history = [{"role": "user", "content": "x" * 10}]
        with capture() as out:
            main.handle_command("/context", self.s)
        self.assertIn("Context", out.getvalue())

    def test_compress_fast_truncates(self):
        self.s.history = [{"role": "user", "content": "y" * 5000}]
        with capture():
            main.handle_command("/compress-fast", self.s)
        self.assertLess(len(self.s.history[0]["content"]), 5000)

    def test_custom_command_and_skill_dispatch(self):
        write(self.work / ".cli-coder" / "commands" / "greet.md",
              "---\ndescription: Greet\n---\nSay hello to $ARGUMENTS warmly.")
        write(self.work / ".cli-coder" / "skills" / "demo" / "SKILL.md",
              "---\nname: demo\ndescription: Demo\n---\nDo demo things.")
        self.s.custom_commands = ext.discover_commands(self.home, self.work)
        self.s.skills = ext.discover_skills(self.home, self.work)
        seen = {}

        def fake_chat(msg, sess):
            seen["msg"] = msg
            return True

        with patch.object(main, "chat", side_effect=fake_chat), capture():
            main.handle_command("/greet Ada", self.s)
        self.assertIn("Say hello to Ada warmly.", seen["msg"])
        with patch.object(main, "chat", side_effect=fake_chat), capture():
            main.handle_command("/demo now", self.s)
        self.assertIn("Do demo things.", seen["msg"])
        self.assertIn("Skill arguments", seen["msg"])

    def test_settings_command(self):
        with capture():
            main.handle_command("/settings ui.theme dark", self.s)
        saved = self.home / "settings.json"
        self.assertTrue(saved.is_file())
        self.assertEqual(json.loads(saved.read_text(encoding="utf-8"))["ui"]["theme"], "dark")


class ToolExecutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.work = Path(self.tmp)
        self.home = self.work / "home"
        self.home.mkdir()
        for p in (
            patch.object(settings_mod, "user_home", lambda: self.home),
            patch.object(main.settings_mod, "user_home", lambda: self.home),
            patch.object(settings_mod, "workspace_dir", lambda create=False: self.work / ".cli-coder"),
            patch.object(main.settings_mod, "workspace_dir", lambda create=False: self.work / ".cli-coder"),
            patch.dict(os.environ, {"CLI_CODER_HOME": str(self.home)}),
        ):
            p.start()
            self.addCleanup(p.stop)
        self._prev_cwd = os.getcwd()
        os.chdir(self.work)
        self.addCleanup(os.chdir, self._prev_cwd)
        self.s = Session(model="openai/gpt-4o")
        self.s.settings = settings_mod.Settings(settings_mod.copy.deepcopy(settings_mod.DEFAULT_SETTINGS))
        self.s.approval_mode = "yolo"

    def test_write_then_read_then_edit(self):
        result = main.execute_tool_call(self.s, "write_file", {"path": "hello.txt", "content": "hello"})
        self.assertIn("Wrote", result)
        self.assertEqual((self.work / "hello.txt").read_text(encoding="utf-8"), "hello")
        result2 = main.execute_tool_call(self.s, "read_file", {"path": "hello.txt"})
        self.assertEqual(result2, "hello")
        result3 = main.execute_tool_call(self.s, "edit", {"path": "hello.txt", "old_string": "hello", "new_string": "bye"})
        self.assertIn("Wrote", result3)
        self.assertEqual((self.work / "hello.txt").read_text(encoding="utf-8"), "bye")

    def test_plan_mode_blocks_edits(self):
        self.s.approval_mode = "plan"
        result = main.execute_tool_call(self.s, "write_file", {"path": "nope.txt", "content": "x"})
        self.assertIn("Blocked", result)
        self.assertFalse((self.work / "nope.txt").exists())

    def test_shell_tool_runs_command(self):
        result = main.execute_tool_call(
            self.s, "run_shell_command", {"command": "python3 -c \"print(21*2)\""})
        self.assertIn("42", result)


class CliFlagTests(unittest.TestCase):
    def test_duration_parsing(self):
        self.assertEqual(main._duration_seconds("90"), 90)
        self.assertEqual(main._duration_seconds("30s"), 30)
        self.assertEqual(main._duration_seconds("5m"), 300)
        self.assertEqual(main._duration_seconds("1.5h"), 5400)

    def test_output_format_json_headless(self):
        """--output-format json prints a result object and returns 0."""
        from tests.helpers import FakeChunk, fake_usage

        def fake_completion(model, messages, stream, timeout):
            return iter([FakeChunk("paris")])

        with patch("main.ensure_setup", return_value="openai/gpt-4o"), \
                patch("main.litellm.completion", side_effect=fake_completion), \
                patch("main.litellm.stream_chunk_builder",
                      return_value=SimpleNamespace(usage=fake_usage(1, 1),
                                                   choices=[SimpleNamespace(message=SimpleNamespace(content="paris"))])), \
                patch("main.litellm.completion_cost", return_value=0.001), \
                tempfile.TemporaryDirectory() as home, \
                patch.dict(os.environ, {"CLI_CODER_HOME": home}), \
                io.StringIO() as out, patch("sys.stdout", out):
            code = main.main(["-p", "capital of France?", "-o", "json", "--safe-mode"])
            text = out.getvalue()
        self.assertEqual(code, 0)
        result = json.loads([ln for ln in text.splitlines() if ln.startswith("{")][-1])
        self.assertEqual(result["type"], "result")
        self.assertEqual(result["result"], "paris")
        self.assertIn("usage", result)


if __name__ == "__main__":
    unittest.main()
