#!/usr/bin/env python3
"""Manual smoke test for CLI CODER v1.4 (no API key required).

Everything here runs offline: litellm is replaced with a FakeLLM that streams
canned replies, and web HTTP is stubbed, so you can verify the Qwen-Code-style
surface end to end — settings files, memory files, skills/commands/agents,
hooks, approval gating, themes, checkpoints, sessions, MCP (a fake stdio
server), headless JSON, the model catalog/picker, options, status-line
presets, and web search/fetch tools.

Run:  python3 test-manual.py
Exit code 0 = all checks passed.
"""
import io
import json
import os
import sys
import tempfile
import types
from contextlib import redirect_stdout, contextmanager
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import extend as ext
import main
import permissions as perms
import settings as settings_mod
import themes as themes_mod
import webtools

PASS = []
FAIL = []


def check(label, cond):
    (PASS if cond else FAIL).append(label)
    print(f"  {'[PASS]' if cond else '[FAIL]'} {label}")


@contextmanager
def capture():
    buf = io.StringIO()
    from rich.console import Console
    test_console = Console(file=buf, width=100, color_system=None, force_terminal=False)
    with patch.object(main, "console", test_console), redirect_stdout(buf):
        yield buf


class FakeDelta:
    def __init__(self, content=None, tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls


class FakeChoice:
    def __init__(self, content=None, tool_calls=None):
        self.delta = FakeDelta(content, tool_calls)


class FakeChunk:
    def __init__(self, content=None, tool_calls=None):
        self.choices = [FakeChoice(content, tool_calls)]


class FakeToolCall:
    def __init__(self, index, name="", arguments="", cid=""):
        self.index = index
        self.id = cid
        self.function = types.SimpleNamespace(name=name, arguments=arguments)


def stub_llm(reply="Hello from the fake LLM!", tool_chunks=None):
    """Patch litellm so completion() streams canned chunks."""
    state = {"calls": 0}

    def fake_completion(model=None, messages=None, stream=True, timeout=None, **kw):
        state["calls"] += 1
        chunks = list(tool_chunks or [])
        if state["calls"] == 1 and tool_chunks:
            state["calls"] = 2  # second call returns plain text below
            return iter(chunks)
        return iter([FakeChunk(reply)])

    builder = types.SimpleNamespace(
        usage=types.SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15))
    return fake_completion, builder, state


def default_settings():
    return settings_mod.Settings(settings_mod.copy.deepcopy(settings_mod.DEFAULT_SETTINGS))


def main_smoke():
    print("CLI CODER v1.4 manual smoke test (offline)\n")
    tmp = Path(tempfile.mkdtemp(prefix="cli-coder-smoke-"))
    home = tmp / "home"
    ws = tmp / "ws"
    home.mkdir()
    ws.mkdir()
    prev_cwd = os.getcwd()
    patches = [
        patch.object(settings_mod, "user_home", lambda: home),
        patch.object(main.settings_mod, "user_home", lambda: home),
        patch.object(settings_mod, "workspace_dir", lambda create=False: ws / ".cli-coder"),
        patch.object(main.settings_mod, "workspace_dir", lambda create=False: ws / ".cli-coder"),
        patch.dict(os.environ, {"CLI_CODER_HOME": str(home)}),
    ]
    for p in patches:
        p.start()
    os.chdir(ws)
    try:
        _run_checks(ws, home)
    finally:
        os.chdir(prev_cwd)
        for p in reversed(patches):
            p.stop()
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("Failures:")
        for f in FAIL:
            print(f"  - {f}")
    return 1 if FAIL else 0


def _run_checks(ws: Path, home: Path):
    print("== settings ==")
    user = home / "settings.json"
    user.write_text('{\n  // my theme\n  "ui": {"theme": "dark",},\n  "model": {"name": "openai/gpt-4o"}\n}\n',
                    encoding="utf-8")
    loaded = settings_mod.load_all_settings()
    check("JSONC + trailing comma + comment parses", loaded["ui"]["theme"] == "dark")
    check("model name from user settings", loaded["model"]["name"] == "openai/gpt-4o")
    os.environ["MY_TOKEN_X"] = "secret123"
    interp = settings_mod._interpolate_env({"k": "$MY_TOKEN_X/${MY_TOKEN_X}"})
    check("${VAR} interpolation", interp["k"] == "secret123/secret123")
    st = default_settings()
    st.set("tools.approvalMode", "auto-edit")
    check("dotted set/get", st.get("tools.approvalMode") == "auto-edit")
    st.set("ui.theme", "mono")
    path = st.save(scope="user")
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    check("/settings save persists to user file", on_disk["ui"]["theme"] == "mono")

    print("\n== permissions ==")
    check("parse Bash rule", perms.parse_rule("Bash(git status*)") == ("run_shell_command", "git status*"))
    check("glob match shell", perms.rules_match(["Bash(git status*)"], "run_shell_command", "git status xyz"))
    check("glob match edit path", perms.rules_match(["Edit(src/**)"], "edit", "src/main.py"))
    check("plan blocks edit", not perms.decide("edit", "a.py", "plan", default_settings())[0])
    check("auto-edit allows edit", perms.decide("edit", "a.py", "auto-edit", default_settings())[0])
    check("yolo allows shell", perms.decide("run_shell_command", "ls", "yolo", default_settings())[0])
    check("destructive detected", perms.is_destructive_command("rm -rf /"))
    check("destructive blocked in auto", not perms.decide("run_shell_command", "rm -rf /", "auto", default_settings())[0])

    print("\n== themes ==")
    check("builtin dark", themes_mod.get_theme("dark")["error"] == "bright_red")
    check("unknown falls back", themes_mod.get_theme("nope")["error"] == "red")
    (home / "themes").mkdir(parents=True, exist_ok=True)
    (home / "themes" / "mine.json").write_text(json.dumps({"error": "magenta"}), encoding="utf-8")
    check("custom theme file", themes_mod.get_theme("mine", user_dir=home)["error"] == "magenta")

    print("\n== memory files + skills/commands/agents ==")
    (home / "personal").mkdir(parents=True, exist_ok=True)
    (home / "personal" / "CLI_CODER.md").write_text("Personal: be terse.", encoding="utf-8")
    (ws / "CLI_CODER.md").write_text("# Project\nUse the repo's Makefile.", encoding="utf-8")
    (ws / ".cli-coder").mkdir(parents=True, exist_ok=True)
    (ws / ".cli-coder" / "CLI_CODER.local.md").write_text("Local: my debug box.", encoding="utf-8")
    files = ext.load_context_files(ws, home)
    labels = [label for label, _ in files]
    check("personal loaded first", labels[0].endswith("personal/CLI_CODER.md"))
    check("project + local loaded", "CLI_CODER.md" in labels and ".cli-coder/CLI_CODER.local.md" in labels)
    check("context prompt built", "Use the repo's Makefile." in ext.build_context_prompt(files))

    (ws / ".cli-coder" / "skills" / "demo").mkdir(parents=True, exist_ok=True)
    (ws / ".cli-coder" / "skills" / "demo" / "SKILL.md").write_text(
        "---\nname: demo\ndescription: Demo skill\n---\nDo demo things.", encoding="utf-8")
    skills = ext.discover_skills(home, ws)
    check("skill discovered", "demo" in skills)
    check("skill prompt + args", "Skill arguments" in ext.get_skill_prompt(skills["demo"], "now"))

    (ws / ".cli-coder" / "commands").mkdir(parents=True, exist_ok=True)
    (ws / ".cli-coder" / "commands" / "greet.md").write_text(
        "---\ndescription: Greet\n---\nSay hello to $ARGUMENTS.", encoding="utf-8")
    cmds = ext.discover_commands(home, ws)
    check("custom command discovered", "greet" in cmds)
    check("custom command render", cmds["greet"].render("Ada") == "Say hello to Ada.")

    (ws / ".cli-coder" / "agents").mkdir(parents=True, exist_ok=True)
    (ws / ".cli-coder" / "agents" / "scout.md").write_text(
        "---\nname: scout\ndescription: Scouts\n---\nYou scout code.", encoding="utf-8")
    agents = ext.discover_agents(home, ws)
    check("custom agent + builtins", "scout" in agents and "Explore" in agents and "Plan" in agents)

    print("\n== @mentions & ignore ==")
    (ws / "a.py").write_text("print('hi')", encoding="utf-8")
    expanded, loaded_names = ext.expand_at_mentions("read @a.py please", str(ws))
    check("@file inlined", "print('hi')" in expanded and loaded_names == ["a.py"])
    (ws / ".cli-coderignore").write_text("*.log\n", encoding="utf-8")
    pats = ext.load_ignore_patterns(str(ws))
    check("ignore *.log", ext.is_ignored(str(ws / "x.log"), pats, cwd=str(ws)))
    check("ignore keeps .py", not ext.is_ignored(str(ws / "a.py"), pats, cwd=str(ws)))

    print("\n== hooks ==")
    check("hook true ok", ext.run_hook("SessionStart", {"SessionStart": [{"command": "true"}]}))
    check("hook false blocks", not ext.run_hook("PreToolUse", {"PreToolUse": [{"command": "false"}]}))

    print("\n== session + tools + commands (LLM stubbed) ==")
    s = main.Session(model="openai/gpt-4o")
    main.bootstrap_session(s)
    check("bootstrap loaded skills/commands/agents",
          "demo" in (s.skills or {}) and "greet" in (s.custom_commands or {}) and "scout" in (s.agents or {}))
    check("bootstrap loaded context files", len(s.context_files) >= 2)

    fake_completion, builder, _state = stub_llm("Styled reply!")
    with patch("main.litellm.completion", side_effect=fake_completion), \
            patch("main.litellm.stream_chunk_builder", return_value=builder), \
            patch("main.litellm.completion_cost", return_value=0.001), capture() as out:
        ok = main.chat("hello there", s)
    check("chat streams + records", ok and s.last_reply == "Styled reply!")
    check("chat history appended", len(s.history) == 2)
    check("footer shows cost", "$0.0010" in out.getvalue())

    # Tool loop: model asks to write a file, then answers.
    tc_chunks = [
        FakeChunk(None, [FakeToolCall(0, name="write", arguments='{"path": "made.txt", "content": "made it"}', cid="c1")]),
    ]
    fake2, builder2, _ = stub_llm("Done writing.")
    # First completion returns the tool-call chunk, second returns text.
    seq = [lambda **k: iter(tc_chunks), lambda **k: iter([FakeChunk("Done writing.")])]
    idx = {"i": 0}

    def seq_completion(**kw):
        fn = seq[min(idx["i"], len(seq) - 1)]
        idx["i"] += 1
        return fn(**kw)

    s.tools_enabled = True
    s.approval_mode = "yolo"
    with patch("main.litellm.completion", side_effect=seq_completion), \
            patch("main.litellm.stream_chunk_builder", return_value=builder2), \
            patch("main.litellm.completion_cost", return_value=0.0), capture():
        ok = main.chat("make made.txt", s)
    check("tool loop wrote file", ok and (ws / "made.txt").is_file()
          and (ws / "made.txt").read_text(encoding="utf-8") == "made it")
    check("checkpoint created before edit", len(s.checkpoints) >= 1)

    # Plan mode blocks the same tool.
    s.approval_mode = "plan"
    result = main.execute_tool_call(s, "write_file", {"path": "blocked.txt", "content": "x"})
    check("plan mode blocks write_file", "Blocked" in result and not (ws / "blocked.txt").exists())
    s.approval_mode = "yolo"

    # Slash commands.
    with capture() as out:
        main.handle_command("/theme dark", s)
    check("/theme works", "Theme set to: dark" in out.getvalue() and s.theme_name == "dark")
    with capture():
        main.handle_command("/approval-mode auto-edit", s)
    check("/approval-mode works", s.approval_mode == "auto-edit")
    with capture():
        main.handle_command("/plan", s)
    check("/plan toggles on", s.approval_mode == "plan")
    with capture():
        main.handle_command("/plan exit", s)
    check("/plan exit restores", s.approval_mode == "auto-edit")
    with capture():
        main.handle_command("/remember prefer tabs", s)
    personal = home / "personal" / "CLI_CODER.md"
    check("/remember appends personal memory", "prefer tabs" in personal.read_text(encoding="utf-8"))
    with capture() as out:
        main.handle_command("/memory", s)
    check("/memory lists files", "CLI_CODER.md" in out.getvalue())
    with capture() as out:
        main.handle_command("/context", s)
    check("/context renders", "Context" in out.getvalue())
    with capture() as out:
        main.handle_command("/tools", s)
    check("/tools lists builtins", "run_shell_command" in out.getvalue())
    with capture() as out:
        main.handle_command("/skills", s)
    check("/skills lists demo", "demo" in out.getvalue())
    with capture() as out:
        main.handle_command("/export jsonl", s)
    check("/export jsonl", "Exported" in out.getvalue())

    # Sub-agent (Explore is forced read-only).
    fake_ep, builder_ep, _ = stub_llm("Explored: found a.py")
    with patch("main.litellm.completion", side_effect=fake_ep), \
            patch("main.litellm.stream_chunk_builder", return_value=builder_ep), \
            patch("main.litellm.completion_cost", return_value=0.0), capture():
        ok = main.run_subagent(s, "Explore", "find entrypoints")
    check("@Explore subagent runs", ok and any("Explored" in m["content"] for m in s.history))

    # Rename / save / resume / rewind / delete.
    with capture():
        main.handle_command("/rename Smoke Session", s)
    saved = ext.list_sessions(home, str(ws))
    check("session saved", len(saved) >= 1 and saved[0]["name"] == "Smoke Session")
    with capture() as out:
        main.handle_command("/resume", s)
    check("/resume lists session", s.session_id in out.getvalue())
    before = len(s.history)
    with capture():
        main.handle_command("/rewind", s)
    check("/rewind drops a turn", len(s.history) < before)
    with capture():
        main.handle_command(f"/delete {s.session_id}", s)
    check("/delete removes session", ext.list_sessions(home, str(ws)) == [])

    print("\n== headless JSON ==")
    fake_h, builder_h, _ = stub_llm("Paris.")
    # measure_reply in headless mode reads content from the built response.
    builder_h.choices = [types.SimpleNamespace(message=types.SimpleNamespace(content="Paris."))]
    buf = io.StringIO()
    with patch("main.ensure_setup", return_value="openai/gpt-4o"), \
            patch("main.litellm.completion", side_effect=fake_h), \
            patch("main.litellm.stream_chunk_builder", return_value=builder_h), \
            patch("main.litellm.completion_cost", return_value=0.002), \
            patch("sys.stdout", buf):
        code = main.main(["-p", "capital of France?", "-o", "json", "--safe-mode"])
    text = buf.getvalue()
    try:
        result = json.loads([ln for ln in text.splitlines() if ln.startswith("{")][-1])
        check("headless json result", code == 0 and result.get("type") == "result" and result.get("result") == "Paris.")
    except Exception:
        check("headless json result", False)

    print("\n== MCP stdio (fake server) ==")
    server_src = (
        "import sys, json\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    if req.get('method') == 'initialize':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':req['id'],'result':{'capabilities':{}}}), flush=True)\n"
        "    elif req.get('method') == 'tools/list':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':req['id'],'result':{'tools':[{'name':'echo','description':'Echo','inputSchema':{'type':'object','properties':{}}}]}}), flush=True)\n"
        "    elif req.get('method') == 'tools/call':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':req['id'],'result':{'content':[{'type':'text','text':'echoed'}]}}), flush=True)\n"
    )
    script = ws / "fake_mcp.py"
    script.write_text(server_src, encoding="utf-8")
    st2 = default_settings()
    st2.set("mcpServers", {"fake": {"command": "python3", "args": [str(script)]}})
    clients = ext.connect_mcp_servers(st2)
    try:
        check("MCP connected", "fake" in clients)
        if "fake" in clients:
            check("MCP tools/list", clients["fake"].list_tools()[0]["name"] == "echo")
            res = clients["fake"].call_tool("echo", {})
            check("MCP tools/call", res["content"][0]["text"] == "echoed")
            s.mcp_clients = clients
            with capture() as out:
                main.handle_command("/mcp", s)
            check("/mcp lists server", "fake" in out.getvalue())
    finally:
        for c in clients.values():
            c.close()

    print("\n== v1.5: model catalog, options, status line, web ==")
    check("version is 1.4.0", main.__version__ == "1.4.0")
    catalog = main.config.all_models()
    check("catalog covers providers", len(catalog) >= 30 and "anthropic/claude-sonnet-5-5" in catalog)
    groups = main.config.group_models(s.model, recent=["openai/gpt-4o"])
    check("group_models recent first", groups and groups[0][0] == "Recent")
    check("choose_model paste", main.config.choose_model(
        s.model, input_fn=lambda _p="": "xai/grok-4", print_fn=lambda *a: None) == "xai/grok-4")
    with capture() as out:
        main.handle_command("/models claude", s)
    check("/models search", "claude-sonnet-5-5" in out.getvalue())
    with capture() as out:
        main.handle_command("/model search groq", s)
    check("/model search", "groq/openai/gpt-oss-120b" in out.getvalue())

    with capture() as out:
        main.handle_command("/options-ui", s)
    check("/options-ui table", "CLI CODER options" in out.getvalue())
    st3 = default_settings()
    s.settings = st3
    web_opt = next(o for o in main.OPTIONS_REGISTRY if o["key"] == "webSearch.enabled")
    with capture():
        main._toggle_option(st3, web_opt, s)
    check("option toggle flips", st3.get("webSearch.enabled") is False)
    with capture():
        main._toggle_option(st3, web_opt, s)
    check("option toggle restores", st3.get("webSearch.enabled") is True)

    with capture() as out:
        main.handle_command("/statusline detailed", s)
    check("/statusline preset", "preset: detailed" in out.getvalue())
    check("status presets exist", set(ext.STATUS_LINE_PRESETS) == {"default", "compact", "detailed", "minimal"})
    check("night theme", "night" in themes_mod.available_theme_names())

    def fake_search_get(url, headers=None, timeout=20, method="GET", body=None):
        return (url, json.dumps({"results": [{"title": "Smoke", "url": "https://example.com/s", "content": "smoke snippet"}]}), "application/json")

    s._web_http_get = fake_search_get
    st3.set("webSearch.backend", "tavily")
    st3.set("webSearch.apiKey", "tvly-smoke")
    st3.set("webSearch.maxPerSession", 200)
    s.web_search_count = 0
    text = main.execute_tool_call(s, "web_search", {"query": "smoke"})
    check("web_search tool", "Smoke" in text and "https://example.com/s" in text)
    with capture() as out:
        main.handle_command("/search smoke test", s)
    check("/search command", "Smoke" in out.getvalue())

    def fake_fetch_get(url, headers=None, timeout=20, **_kw):
        return (url, "<html><head><title>Smoke Page</title></head><body><p>Fetched body</p></body></html>", "text/html")

    s._web_http_get = fake_fetch_get
    text = main.execute_tool_call(s, "web_fetch", {"url": "https://example.com/p"})
    check("web_fetch tool", "# Smoke Page" in text and "Fetched body" in text)
    with capture() as out:
        main.handle_command("/fetch https://example.com/p", s)
    check("/fetch command", "Smoke Page" in out.getvalue())
    try:
        webtools.validate_fetch_url("http://127.0.0.1/admin")
        check("SSRF guard", False)
    except webtools.WebFetchError:
        check("SSRF guard", True)
    names = [t["function"]["name"] for t in main._tool_definitions(s)]
    check("web tools offered", "web_search" in names and "web_fetch" in names)
    s.approval_mode = "plan"
    plan_names = [t["function"]["name"] for t in main._tool_definitions(s)]
    check("plan hides web tools", "web_search" not in plan_names)
    s.approval_mode = "default"

    print("\n== v4 line (ships as 1.4.0): reasoning, roles, tasks, doctor ==")
    import reasoning as reason_mod
    check("version is 1.4.0", main.__version__ == "1.4.0")
    check("small models auto-think harder", reason_mod.effort_for_model("openai/gpt-4o-mini") == "high")
    check("flagships stay low", reason_mod.effort_for_model("anthropic/claude-opus-4-8") == "low")
    check("explicit effort wins", reason_mod.effort_for_model("openai/gpt-4o-mini", explicit="low") == "low")
    check("openai reasoning kwarg", reason_mod.reasoning_kwargs("openai/gpt-4o-mini", "high") == {"reasoning_effort": "high"})
    check("bare session kwargs stay empty", main._generation_kwargs(main.Session(model="openai/gpt-4o")) == {})

    s2 = main.Session(model="openai/gpt-4o-mini")
    s2.settings = default_settings()
    check("settings session scales", main._generation_kwargs(s2, "openai/gpt-4o-mini").get("reasoning_effort") == "high")

    with capture() as out:
        main.handle_command("/effort", s2)
    check("/effort shows resolved", "high" in out.getvalue())
    with capture() as out:
        main.handle_command("/model fast openai/gpt-4o-mini", s)
    check("model role set", "gpt-4o-mini" in out.getvalue() and s.model != "openai/gpt-4o-mini")

    with capture() as out:
        main.handle_command("/tasks add smoke task", s)
    check("/tasks add", "#1" in out.getvalue())
    with capture():
        main.handle_command("/tasks done 1", s)
    with capture() as out:
        main.handle_command("/tasks", s)
    check("/tasks board", "1/1 done" in out.getvalue())
    with capture() as out:
        main.handle_command("/cost", s)
    check("/cost panel", "Session cost" in out.getvalue())
    with capture() as out:
        main.handle_command("/doctor", s)
    check("/doctor panel", "Doctor" in out.getvalue() and "Web search backend" in out.getvalue())
    with capture() as out:
        main.handle_command("/info", s)
    check("/info effort", "Reasoning effort" in out.getvalue())

    planned = {"n": 0}
    def think_fake(model=None, messages=None, stream=True, timeout=None, **kw):
        planned["n"] += 1
        text = "Plan: verify first" if planned["n"] == 1 else "Final answer done."
        return iter([FakeChunk(text)])
    builder = types.SimpleNamespace(usage=types.SimpleNamespace(prompt_tokens=5, completion_tokens=5, total_tokens=10))
    with patch("main.litellm.completion", side_effect=think_fake), \
            patch("main.litellm.stream_chunk_builder", return_value=builder), \
            patch("main.litellm.completion_cost", return_value=0.0), capture():
        main.cmd_think("smoke think task", s)
    check("/think two-pass", planned["n"] == 2 and any("Plan: verify first" in m["content"] for m in s.history))


if __name__ == "__main__":
    sys.exit(main_smoke())
