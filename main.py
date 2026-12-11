"""
CLI CODER — A terminal AI coding assistant (v1.4).

  Normal chat  → direct LLM API call (via litellm) with streaming
  Coding tasks → /code <task> routes to mini-swe-agent with full context
  One-shot     → python main.py "question" prints one answer and exits

Configuration is layered (defaults < system < user < workspace < env < CLI),
modeled on Qwen Code / Claude Code but under CLI CODER's own name:
  ~/.cli-coder/settings.json        user settings (+ skills, agents, commands,
                                      hooks, themes, extensions, sessions)
  .cli-coder/settings.json          workspace settings, found by walking up
  CLI_CODER.md / AGENTS.md          project instructions each session
  .cli-coder/CLI_CODER.local.md     private per-project instructions
Slash commands, approval modes, MCP servers (mcpServers), themes, vim mode,
session resume/fork/rewind, checkpoints, and headless JSON output are all
available. See `python main.py --help` and the README for the full reference.
"""
import argparse
import datetime
import glob
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import litellm
from rich.console import Console, Group
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

import config
import extend as ext
import permissions as perms
import reasoning as reason_mod
import settings as settings_mod
import themes as themes_mod
import webtools
from config import (
    MODEL_ENV,
    PROVIDERS,
    choose_provider,
    ensure_setup,
    mask_key,
    provider_of,
)

__version__ = "1.4.0"

litellm.suppress_debug_info = True

BANNER = r"""
   ____ _     ___        ____ ___  ____  _____ ____
  / ___| |   |_ _|      / ___/ _ \|  _ \| ____|  _ \
 | |   | |    | | _____| |  | | | | | | |  _| | |_) |
 | |___| |___ | ||_____| |__| |_| | |_| | |___|  _ <
  \____|_____|___|      \____\___/|____/|_____|_| \_\

         Made by Kivitas : github.com/kivitas
"""


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ[name])
    except (KeyError, ValueError):
        return default


def _load_startup_settings(cli_overrides: dict | None = None):
    """Load effective settings once at startup. Returns None if anything fails —
    CLI CODER must still run with zero config files."""
    try:
        return settings_mod.Settings.load(cli_overrides)
    except Exception:
        return None


# Effective settings, loaded lazily (see get_settings). Tests construct Session
# objects directly, so Session() never triggers settings loading.
_SETTINGS = None


def get_settings():
    global _SETTINGS
    if _SETTINGS is None:
        _SETTINGS = _load_startup_settings()
    return _SETTINGS


def _session_settings(s: "Session | None"):
    return getattr(s, "settings", None) if s is not None else None


# Characters of history (plus the system prompt and the new message) sent per request.
# Older messages are left out of the request, but they stay in /history and /save.
# Default: settings context.maxContextChars (env CLI_CODER_CONTEXT_CHARS overrides),
# falling back to 120_000. Tests patch this module attribute directly.
CONTEXT_BUDGET_CHARS = _env_int("CLI_CODER_CONTEXT_CHARS", 120_000)
CHAT_TIMEOUT_SECONDS = 120
RUN_TIMEOUT_SECONDS = 120
MAX_READ_CHARS = 50_000
DEFAULT_WEB_RESULTS = 5
MAX_SNAPSHOT_FILES = 20_000
SKIP_DIRS = {"node_modules", "__pycache__", "venv"}
ANALYSIS_WORDS = ("analyse", "analyze", "summarize", "explain", "summary")

console = Console()


# ─── State ────────────────────────────────────────────────────

@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost: float = 0.0
    unpriced_replies: int = 0

    def record(self, prompt_tokens: int, completion_tokens: int, cost: float | None):
        self.prompt_tokens += prompt_tokens
        self.completion_tokens += completion_tokens
        if cost is None:
            self.unpriced_replies += 1
        else:
            self.cost += cost


@dataclass
class Session:
    model: str
    system_prompt: str | None = None
    history: list = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    last_prompt: str | None = None
    last_reply: str | None = None
    # --- extended state (v1.4) ---
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    name: str = ""
    title: str = ""
    created_at: str = field(default_factory=lambda: datetime.datetime.now().isoformat(timespec="seconds"))
    cwd: str = field(default_factory=os.getcwd)
    settings: object = None            # settings_mod.Settings or None
    approval_mode: str = "default"     # plan|default|auto-edit|auto|yolo
    output_style: str = "default"
    theme_name: str = "default"
    theme: dict = field(default_factory=lambda: dict(themes_mod.THEMES["default"]))
    vim_mode: bool = False
    tools_enabled: bool = False
    tools: list = field(default_factory=list)
    temperature: float | None = None
    max_tokens: int | None = None
    hooks: dict = field(default_factory=dict)
    skills: dict = field(default_factory=dict)
    custom_commands: dict = field(default_factory=dict)
    agents: dict = field(default_factory=dict)
    mcp_clients: dict = field(default_factory=dict)
    context_files: list = field(default_factory=list)   # [(label, content)]
    output_format: str = "text"        # text|json|stream-json (headless only)
    checkpoints: list = field(default_factory=list)     # [{id, label, files:[paths]}]
    checkpoint_counter: int = 0
    turns: int = 0
    started_at: float = field(default_factory=time.monotonic)
    stopped: bool = False
    effort: str | None = None
    recent_models: list = field(default_factory=list)
    web_search_count: int = 0
    show_thinking: bool = True
    think_before_answer: bool = False
    tasks: list = field(default_factory=list)   # [{id, text, status}] see /tasks
    task_counter: int = 0
    _flushed_ids: set = field(default_factory=set, repr=False)

    @property
    def user_home(self) -> Path:
        return settings_mod.user_home()

    @property
    def workspace(self) -> Path:
        return Path(self.cwd) if self.cwd else Path.cwd()


# ─── Output helpers ───────────────────────────────────────────

def show_error(message: str):
    console.print(Text(f"[Error] {message}", style="red"))


def print_panel(title: str, rows):
    table = Table.grid(padding=(0, 2))
    table.add_column(style="bold cyan", no_wrap=True)
    table.add_column(overflow="fold")
    for label, value in rows:
        table.add_row(Text(str(label)), Text(str(value)))
    console.print(Panel(table, title=title, title_align="left", border_style="dim", expand=False))


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "..."


def _format_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size // 1024} KB"
    return f"{size // (1024 * 1024)} MB"


# ─── Session helpers (settings, hooks, approvals, checkpoints) ──

BUILTIN_OUTPUT_STYLES = {
    "default": "",
    "Concise": "Lead with the answer. Be terse, drop preamble and narration, use bullets where helpful.",
    "Proactive": "Start working on the task instead of proposing steps. Make reasonable assumptions and proceed.",
    "Explanatory": "Add short explanatory notes about the codebase alongside your work.",
    "Learning": "Teach as you go: explain concepts briefly, and ask the user to write small parts when it helps learning.",
}


def style_text(s: Session) -> str:
    """The instruction block for the active output style (built-in or custom file)."""
    name = (getattr(s, "output_style", "default") or "default").lower()
    if name in ("default", ""):
        return ""
    for key, text in BUILTIN_OUTPUT_STYLES.items():
        if key.lower() == name:
            return text
    # Custom style: ~/.cli-coder/output-styles/<name>.md or workspace equivalent.
    for directory in (s.user_home, settings_mod.workspace_dir()):
        path = directory / "output-styles" / f"{name}.md"
        if path.is_file():
            try:
                _meta, body = ext._parse_frontmatter(path.read_text(encoding="utf-8", errors="ignore"))
                return body.strip()
            except OSError:
                return ""
    return ""


def effective_system_prompt(s: Session) -> str | None:
    """Assemble the system prompt actually sent: user override (or --system-prompt)
    + memory/context files + output style + output language. Returns None when
    nothing applies, so plain chat sends no system message (unchanged behavior)."""
    parts = []
    base = s.system_prompt or ""
    if base:
        parts.append(base)
    ctx = ext.build_context_prompt(getattr(s, "context_files", []) or [])
    if ctx:
        parts.append(ctx)
    styled = style_text(s)
    if styled:
        parts.append(styled)
    settings = _session_settings(s)
    language = settings.get("general.language.output", "") if settings else ""
    if language:
        parts.append(f"Always respond in this language: {language}.")
    # v4: plan-mode and think-before-answer instructions only apply to
    # settings-aware sessions; bare sessions stay exactly as before.
    if settings is not None:
        if getattr(s, "approval_mode", "default") == "plan":
            parts.append(reason_mod.PLAN_SYSTEM_PROMPT)
        think_setting = settings.get("reasoning.thinkBeforeAnswer", False)
        if think_setting or getattr(s, "think_before_answer", False):
            parts.append(reason_mod.THINK_SYSTEM_PROMPT)
    joined = "\n\n".join(p for p in parts if p and p.strip())
    return joined or None


def run_session_hook(s: Session, event: str, payload: dict | None = None) -> bool:
    hooks = getattr(s, "hooks", None) or {}
    if not hooks:
        return True
    return ext.run_hook(event, hooks, payload or {})


def _approval_subject(tool: str, args: dict) -> str:
    normalized = perms.normalize_tool(tool)
    if normalized == "run_shell_command":
        return str(args.get("command", ""))
    if normalized == "web_fetch":
        return str(args.get("url") or "")
    if normalized == "web_search":
        return str(args.get("query") or "")
    return str(args.get("path") or args.get("file") or args.get("content", "")[:200] or "")


def approve_tool_call(s: Session, tool: str, args: dict, *, prompt: bool = True) -> bool:
    """Gate a mutating tool call through permissions + approval mode.

    Read-only tools always pass. Deny rules and plan mode block (with a printed
    reason). In every other non-approved case we ask the user interactively;
    non-interactive sessions (headless) deny instead of hanging."""
    kind = perms.classify_tool(tool)
    if kind == "read_only":
        return True
    subject = _approval_subject(tool, args)
    allowed, reason = perms.decide(tool, subject, getattr(s, "approval_mode", "default"), _session_settings(s))
    if allowed:
        return True
    if "denied by" in reason or "plan mode" in reason or "blocked by" in reason:
        print(f"  [Blocked] {tool}: {reason}\n")
        return False
    if not prompt or getattr(s, "output_format", "text") != "text" or not sys.stdin.isatty():
        print(f"  [Blocked] {tool} needs approval ({reason})\n")
        return False
    answer = input(f"  Allow {tool} ({_truncate(subject, 80)})? [y/N]: ").strip().lower()
    return answer == "y"


def create_checkpoint(s: Session, label: str = "") -> str:
    """Snapshot every file in the workspace (mbox skipped) so /restore can
    revert the tree. Returns the checkpoint id."""
    try:
        ws = settings_mod.workspace_dir()
    except Exception:
        return ""
    root = Path(os.getcwd())
    s.checkpoint_counter += 1
    cid = f"ckpt-{s.checkpoint_counter:03d}"
    backups: list[str] = []
    try:
        cp_dir = ws / "checkpoints" / cid
        cp_dir.mkdir(parents=True, exist_ok=True)
        base_files, _trunc = snapshot_files(str(root))
        for path in base_files:
            src = Path(path)
            rel = os.path.relpath(path, root)
            if not src.is_file():
                continue
            dest = cp_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(src, dest)
            except OSError:
                continue
            backups.append(rel)
        meta = {"id": cid, "label": label or cid, "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "files": backups, "cwd": str(root)}
        (cp_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        s.checkpoints.append({**meta, "dir": str(cp_dir)})
    except OSError:
        pass
    return cid


def restore_checkpoint(s: Session, cid: str) -> bool:
    """Restore workspace files from a checkpoint snapshot."""
    entry = next((c for c in s.checkpoints if c.get("id") == cid), None)
    if entry is None:
        # Try to load from disk (sessions resumed in a new process).
        try:
            ws = settings_mod.workspace_dir()
        except Exception:
            return False
        cp_dir = ws / "checkpoints" / cid
        meta_path = cp_dir / "meta.json"
        if not meta_path.is_file():
            return False
        try:
            entry = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        entry = {**entry, "dir": str(cp_dir)}
    root = Path(os.getcwd())
    cp_dir = Path(entry.get("dir", ""))
    restored = 0
    for rel in entry.get("files", []):
        src = cp_dir / rel
        if not src.is_file():
            continue
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(src, dest)
            restored += 1
        except OSError:
            continue
    print(f"  Restored {restored} file(s) from checkpoint {cid}.\n")
    return True


def save_session_now(s: Session) -> Path | None:
    """Persist the session to ~/.cli-coder/projects/<cwd>/sessions/<id>.jsonl."""
    try:
        return ext.save_session(s.session_id, s.user_home, os.getcwd(), s)
    except OSError:
        return None


def _history_messages(s: Session, limit: int = 12) -> list[dict]:
    return list(s.history[-limit:])


def mcp_tools_for_prompt(s: Session) -> list[dict]:
    """LiteLLM function-tools describing connected MCP servers' tools."""
    tools = []
    for server_name, client in (getattr(s, "mcp_clients", {}) or {}).items():
        try:
            server_tools = client.list_tools()
        except Exception:
            continue
        for tool in server_tools:
            tools.append({
                "type": "function",
                "function": {
                    "name": f"mcp__{server_name}__{tool.get('name', 'tool')}",
                    "description": (tool.get("description") or "")[:500],
                    "parameters": tool.get("inputSchema") or {"type": "object", "properties": {}},
                },
            })
    return tools


def execute_tool_call(s: Session, name: str, arguments: dict) -> str:
    """Execute one tool the model asked for; returns a text result for the model."""
    normalized = perms.normalize_tool(name)
    if normalized == "run_shell_command":
        if not approve_tool_call(s, "run_shell_command", arguments):
            return "Blocked: not approved."
        cmd = str(arguments.get("command", ""))
        create_checkpoint(s, f"before: {cmd[:40]}")
        runner = getattr(s, "_run_shell_subprocess", None)
        timeout = int(arguments.get("timeout") or RUN_TIMEOUT_SECONDS)
        try:
            if runner is not None:
                result = runner(cmd, timeout=timeout)
                output = getattr(result, "stdout", "") or ""
                code = getattr(result, "returncode", 0)
                return (output or f"(exit code {code})")[:8000]
            completed = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                                       timeout=timeout, cwd=os.getcwd())
            out = (completed.stdout or "") + (completed.stderr or "")
            return out[:8000] or f"(exit code {completed.returncode})"
        except subprocess.TimeoutExpired:
            return f"Command timed out after {timeout}s."
        except OSError as exc:
            return f"Error running command: {exc}"
    if normalized in ("edit", "write_file", "notebook_edit"):
        if not approve_tool_call(s, name, arguments):
            return "Blocked: not approved."
        path = Path(str(arguments.get("path") or arguments.get("file_path") or arguments.get("file") or ""))
        if not str(path):
            return "Error: no file path given."
        create_checkpoint(s, f"before edit {path.name}")
        try:
            if normalized == "edit":
                old = str(arguments.get("old_string", ""))
                new = str(arguments.get("new_string", ""))
                content = path.read_text(encoding="utf-8", errors="ignore")
                if old and old not in content:
                    return "Error: old_string not found in file."
                content = content.replace(old, new, 1) if old else new
                path.write_text(content, encoding="utf-8")
            else:
                content = str(arguments.get("content", ""))
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
        except OSError as exc:
            return f"Error writing file: {exc}"
        run_session_hook(s, "PostToolUse", {"tool": name, "path": str(path)})
        return f"Wrote {path}."
    if normalized == "read_file":
        path = Path(str(arguments.get("path") or arguments.get("file_path") or arguments.get("file") or ""))
        try:
            return path.read_text(encoding="utf-8", errors="ignore")[:MAX_READ_CHARS]
        except OSError as exc:
            return f"Error reading file: {exc}"
    if normalized == "web_search":
        if getattr(s, "approval_mode", "default") == "plan":
            return "Blocked: web_search is unavailable in plan mode."
        settings = _session_settings(s)
        query = str(arguments.get("query", "") or "").strip()
        allowed, reason = perms.decide("web_search", query, getattr(s, "approval_mode", "default"), settings)
        if not allowed:
            return f"Blocked: {reason}"
        cap = webtools.resolve_max_per_session(settings.get("webSearch.maxPerSession") if settings else None)
        used = int(getattr(s, "web_search_count", 0) or 0)
        if used >= cap:
            return (
                f"Web search limit reached for this session ({used}/{cap}). "
                "Answer from what you already have; do not call web_search again."
            )
        s.web_search_count = used + 1
        getter = getattr(s, "_web_http_get", None)
        try:
            backend = webtools.resolve_backend(settings, http_get=getter)
        except webtools.WebSearchError as exc:
            return webtools.format_search_error(exc)
        request = webtools.SearchRequest(
            query=query,
            num_results=arguments.get("num_results") or arguments.get("numResults") or DEFAULT_WEB_RESULTS,
            include_domains=arguments.get("include_domains") or arguments.get("includeDomains") or [],
            exclude_domains=arguments.get("exclude_domains") or arguments.get("excludeDomains") or [],
            search_depth=str(arguments.get("search_depth") or "basic"),
            topic=str(arguments.get("topic") or ""),
            time_range=str(arguments.get("time_range") or arguments.get("timeRange") or ""),
        )
        return webtools.execute_search(request, settings, backend=backend)
    if normalized == "web_fetch":
        if getattr(s, "approval_mode", "default") == "plan":
            return "Blocked: web_fetch is unavailable in plan mode."
        settings = _session_settings(s)
        url = str(arguments.get("url", "") or "")
        allowed, reason = perms.decide("web_fetch", url, getattr(s, "approval_mode", "default"), settings)
        if not allowed:
            return f"Blocked: {reason}"
        timeout = settings.get("webFetch.timeoutSeconds", 30) if settings else 30
        max_chars = settings.get("webFetch.maxChars", webtools.DEFAULT_FETCH_MAX_CHARS) if settings else webtools.DEFAULT_FETCH_MAX_CHARS
        if isinstance(arguments.get("maxChars"), int) and arguments["maxChars"] > 0:
            max_chars = min(int(arguments["maxChars"]), 100_000)
        if isinstance(arguments.get("timeout"), int) and arguments["timeout"] > 0:
            timeout = min(int(arguments["timeout"]), 120)
        try:
            text = webtools.fetch_url(
                url, timeout=timeout, max_chars=max_chars,
                fetcher=getattr(s, "_web_http_get", None),
            )
        except webtools.WebToolsError as exc:
            return f"Error fetching {url}: {exc}"
        run_session_hook(s, "PostToolUse", {"tool": "web_fetch", "url": url})
        return text
    if name.startswith("mcp__"):
        parts = name.split("__", 2)
        server_name = parts[1] if len(parts) > 1 else ""
        tool_name = parts[2] if len(parts) > 2 else ""
        client = (getattr(s, "mcp_clients", {}) or {}).get(server_name)
        if client is None:
            return f"Error: MCP server {server_name!r} is not connected."
        if not approve_tool_call(s, name, arguments):
            return "Blocked: not approved."
        try:
            result = client.call_tool(tool_name, arguments)
        except Exception as exc:
            return f"Error calling MCP tool: {exc}"
        return json.dumps(result, default=str)[:8000]
    return f"Unknown tool: {name}"


# ─── Chat (streaming) ─────────────────────────────────────────

def estimate_tokens(text: str) -> int:
    """Rough token count (about 4 characters per token), used when the provider reports no usage."""
    return len(text) // 4 if text else 0


def build_messages(s: Session, user_msg: str) -> tuple[list, int]:
    """Build the request messages. Returns (messages, number of history messages left out).

    The system prompt sent is ``effective_system_prompt(s)``: the user's own
    ``/system`` text (or ``--system-prompt``) plus memory/context files, output
    style and output language. With no settings loaded this reduces to the
    plain ``s.system_prompt`` (or nothing), exactly as before.
    """
    system_prompt = effective_system_prompt(s)
    reserved = len(user_msg) + (len(system_prompt) if system_prompt else 0)
    budget_chars = CONTEXT_BUDGET_CHARS
    settings = _session_settings(s)
    if settings is not None:
        configured = settings.get("context.maxContextChars")
        if isinstance(configured, int) and configured > 0:
            budget_chars = configured
    budget = budget_chars - reserved

    kept = []
    used = 0
    for msg in reversed(s.history):
        size = len(msg["content"])
        if used + size > budget:
            break
        kept.append(msg)
        used += size
    kept.reverse()

    dropped = len(s.history) - len(kept)
    # Most providers expect the conversation to start with a user turn.
    while kept and kept[0]["role"] != "user":
        kept.pop(0)
        dropped += 1

    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.extend(kept)
    messages.append({"role": "user", "content": user_msg})
    return messages, dropped


BUILTIN_TOOLS = [
    {"type": "function", "function": {
        "name": "run_shell_command",
        "description": "Run a shell command in the workspace and return its output.",
        "parameters": {"type": "object", "properties": {
            "command": {"type": "string", "description": "The command to run."},
            "timeout": {"type": "integer", "description": "Timeout in seconds (default 120)."},
        }, "required": ["command"]}}},
    {"type": "function", "function": {
        "name": "read_file",
        "description": "Read a file's contents.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "Path to the file."},
        }, "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "write_file",
        "description": "Create or overwrite a file with the given content.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "Path to the file."},
            "content": {"type": "string", "description": "Full file content."},
        }, "required": ["path", "content"]}}},
    {"type": "function", "function": {
        "name": "edit",
        "description": "Replace old_string with new_string in a file (first occurrence).",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "Path to the file."},
            "old_string": {"type": "string"},
            "new_string": {"type": "string"},
        }, "required": ["path", "old_string", "new_string"]}}},
    {"type": "function", "function": {
        "name": "web_search",
        "description": (
            "Search the web for current information (docs, news, releases, prices). "
            "Use this before answering anything time-sensitive; cite the returned titles and URLs. "
            "If it fails, say search is unavailable instead of inventing sources."
        ),
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "Search query."},
            "num_results": {"type": "integer", "description": "Results to return (1-10, default 5)."},
            "include_domains": {"type": "array", "items": {"type": "string"},
                                "description": "Only return results from these domains."},
            "exclude_domains": {"type": "array", "items": {"type": "string"},
                                "description": "Never return results from these domains."},
            "search_depth": {"type": "string", "enum": ["basic", "advanced"],
                             "description": "Quality/depth hint for backends that support it."},
            "topic": {"type": "string", "enum": ["general", "news", "finance"]},
            "time_range": {"type": "string", "enum": ["day", "week", "month", "year"],
                           "description": "Recency filter where supported."},
        }, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "web_fetch",
        "description": (
            "Fetch a URL and return its readable text (HTML is converted to plain text). "
            "Use web_search results or user-supplied URLs; refuse private/local addresses."
        ),
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string", "description": "http(s) URL to fetch."},
            "maxChars": {"type": "integer", "description": "Character cap for the returned text."},
            "timeout": {"type": "integer", "description": "Timeout in seconds."},
        }, "required": ["url"]}}},
]


def _tool_definitions(s: Session) -> list[dict]:
    """Function tools offered to the model: built-in file/shell tools + MCP tools.

    Tools are offered only when the session opted in (``tools_enabled``, set by
    the interactive REPL or ``--yolo``) or when MCP servers are connected.
    Plain one-shot chat and bare test sessions keep the original tool-less
    request, which keeps every existing fake-completion test passing.
    """
    enabled = getattr(s, "tools_enabled", False) is True or bool(getattr(s, "mcp_clients", None))
    if not enabled:
        return []
    settings = _session_settings(s)
    tools = []
    for tool in list(getattr(s, "tools", []) or BUILTIN_TOOLS):
        name = (tool.get("function") or {}).get("name", "")
        if name == "web_search" and settings is not None and settings.get("webSearch.enabled", True) is False:
            continue
        if name == "web_fetch" and settings is not None and settings.get("webFetch.enabled", True) is False:
            continue
        if name in ("web_search", "web_fetch") and getattr(s, "approval_mode", "default") == "plan":
            continue
        tools.append(tool)
    tools.extend(mcp_tools_for_prompt(s))
    return tools


def _parse_tool_call_args(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def _chunk_tool_calls(chunk) -> list:
    choices = getattr(chunk, "choices", None) or []
    if not choices:
        return []
    delta = getattr(choices[0], "delta", None)
    return list(getattr(delta, "tool_calls", None) or [])


def stream_reply(messages: list, model: str, *, session: Session | None = None) -> tuple[str, list]:
    """Stream a reply, rendering the Markdown as it arrives. Returns (reply text, raw chunks).

    Pure-text sessions (no tools) take the original path unchanged. When tools
    are offered, tool calls are collected and executed in ``chat()``.
    """
    tools = _tool_definitions(session) if session is not None else []
    kwargs = {"model": model, "messages": messages, "stream": True, "timeout": CHAT_TIMEOUT_SECONDS}
    if session is not None:
        gen_kwargs = _generation_kwargs(session, model)
        # One-shot/headless sessions (no tools offered) must keep the original
        # request shape; interactive sessions get temperature/reasoning kwargs.
        if tools or getattr(session, "effort", None) or getattr(session, "temperature", None) is not None \
                or getattr(session, "max_tokens", None) is not None:
            kwargs.update(gen_kwargs)
    if tools:
        kwargs["tools"] = tools
    chunks = []
    parts = []
    if getattr(session, "output_format", "text") in ("json", "stream-json"):
        # Headless: collect silently; the caller prints structured output.
        for chunk in litellm.completion(**kwargs):
            chunks.append(chunk)
        try:
            response = litellm.stream_chunk_builder(chunks, messages=messages)
        except Exception:
            response = None
        choice = (getattr(response, "choices", None) or [None])[0] if response else None
        message = getattr(choice, "message", None) if choice else None
        text = (getattr(message, "content", None) or "") if message else ""
        if not text:
            text = "".join(
                getattr((c.choices[0].delta if c.choices else None), "content", "") or ""
                for c in chunks if getattr(c, "choices", None)
            )
        return text, chunks
    with Live(Markdown(""), console=console, refresh_per_second=10, vertical_overflow="visible") as live:
        for chunk in litellm.completion(**kwargs):
            chunks.append(chunk)
            if not chunk.choices:
                continue
            content = getattr(chunk.choices[0].delta, "content", None)
            if content:
                parts.append(content)
                live.update(Markdown("".join(parts)))
    return "".join(parts), chunks


def measure_reply(chunks: list, messages: list, reply: str):
    """Return (prompt_tokens, completion_tokens, cost or None, estimated) for one reply."""
    response = None
    try:
        response = litellm.stream_chunk_builder(chunks, messages=messages)
    except Exception:
        response = None

    usage = getattr(response, "usage", None)
    if usage is not None and (usage.total_tokens or 0) > 0:
        prompt_tokens, completion_tokens, estimated = usage.prompt_tokens or 0, usage.completion_tokens or 0, False
    else:
        prompt_tokens = estimate_tokens("".join(m["content"] for m in messages))
        completion_tokens = estimate_tokens(reply)
        estimated = True

    cost = None
    if response is not None:
        try:
            cost = litellm.completion_cost(completion_response=response)
        except Exception:
            cost = None
    return prompt_tokens, completion_tokens, cost, estimated


def _resolve_effort(s: Session, model: str | None = None) -> str | None:
    """Effective reasoning effort for *model*: explicit /effort or
    reasoning.effort wins; otherwise small models auto-scale up."""
    settings = _session_settings(s)
    explicit = getattr(s, "effort", None)
    if not explicit and settings is not None:
        explicit = settings.get("reasoning.effort", "") or None
    if explicit:
        level = str(explicit).strip().lower()
        return level if level in reason_mod.EFFORT_LEVELS else None
    if settings is not None and settings.get("reasoning.autoScaleForSmallModels", True) is False:
        return None
    return reason_mod.effort_for_model(model or getattr(s, "model", ""))


def _generation_kwargs(s: Session, model: str | None = None) -> dict:
    """temperature / maxTokens / topP / reasoning kwargs for one request.

    Returns {} for bare sessions (no settings and no explicit session
    overrides), keeping the original tool-less request shape byte-for-byte.
    """
    kwargs = {}
    settings = _session_settings(s)
    if settings is None and getattr(s, "temperature", None) is None \
            and getattr(s, "max_tokens", None) is None \
            and not getattr(s, "effort", None):
        return kwargs
    gen = {}
    if settings is not None:
        gen = settings.get("model.generationConfig", {}) or {}
    temperature = gen.get("temperature")
    if temperature is None:
        temperature = getattr(s, "temperature", None)
    if temperature is not None:
        kwargs["temperature"] = temperature
    max_tokens = gen.get("maxTokens")
    if max_tokens is None:
        max_tokens = getattr(s, "max_tokens", None)
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens
    top_p = gen.get("topP")
    if top_p is not None:
        kwargs["top_p"] = top_p
    effort = _resolve_effort(s, model or getattr(s, "model", ""))
    if effort:
        kwargs.update(reason_mod.reasoning_kwargs(model or getattr(s, "model", ""), effort))
    # Cache control is a provider-specific hint; LiteLLM handles it when the
    # user has wrapped content blocks. Nothing to send by default.
    return kwargs


def _emit_headless(s: Session, reply: str, messages: list, chunks: list) -> None:
    """Print a headless reply in the requested --output-format (json/stream-json)."""
    prompt_tokens = completion_tokens = 0
    cost = None
    try:
        pt, ct, c, _est = measure_reply(chunks, messages, reply)
        prompt_tokens, completion_tokens, cost = pt, ct, c
    except Exception:
        pass
    result = {
        "type": "result",
        "subtype": "success",
        "session_id": s.session_id,
        "model": s.model,
        "result": reply,
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                  "total_tokens": prompt_tokens + completion_tokens, "cost": cost},
    }
    sys.stdout.write(json.dumps(result) + "\n")
    sys.stdout.flush()


def chat(user_msg: str, s: Session) -> bool:
    """Send a message to the LLM, stream the reply and record it. Returns True on success."""
    settings = _session_settings(s)

    # SessionStart hooks fire once, on the first message of a session.
    if getattr(s, "turns", 0) == 0:
        run_session_hook(s, "SessionStart", {"model": s.model, "cwd": os.getcwd()})
    if not run_session_hook(s, "UserPromptSubmit", {"prompt": user_msg}):
        print("  [Blocked] UserPromptSubmit hook rejected this prompt.\n")
        return False

    # @file mentions are expanded before sending (settings-aware sessions only;
    # plain sessions without settings keep the text exactly as typed).
    send_msg = user_msg
    if settings is not None or getattr(s, "context_files", None):
        try:
            expanded, _loaded = ext.expand_at_mentions(user_msg, os.getcwd())
            send_msg = expanded
        except Exception:
            send_msg = user_msg

    messages, dropped = build_messages(s, send_msg)
    if dropped:
        console.print(Text(f"  ({dropped} older message(s) left out to fit the context budget)", style="dim"))
    console.print("\n[bold cyan]AI >[/bold cyan]")

    # Tool loop: when tools are available, the model may call them; results are
    # fed back and the loop continues until the model answers in plain text.
    tools = _tool_definitions(s)
    transcript: list[dict] = []
    reply, chunks = "", []
    try:
        for _round in range(5):
            round_reply, chunks = stream_reply(messages, s.model, session=s)
            reply = round_reply
            if not tools:
                break
            tool_calls = _collect_tool_calls(chunks)
            if not tool_calls:
                break
            # Append the assistant tool-call message, then one tool-result
            # message per call, then continue with the updated transcript.
            assistant_msg = {"role": "assistant", "content": reply or None, "tool_calls": tool_calls}
            messages.append(assistant_msg)
            transcript.append(assistant_msg)
            for call in tool_calls:
                fname = call.get("function", {}).get("name", "")
                fargs = _parse_tool_call_args(call.get("function", {}).get("arguments"))
                run_session_hook(s, "PreToolUse", {"tool": fname, "arguments": fargs})
                create_checkpoint(s, f"before {fname}")
                result_text = execute_tool_call(s, fname, fargs)
                run_session_hook(s, "PostToolUse", {"tool": fname, "result": result_text[:500]})
                tool_msg = {"role": "tool", "tool_call_id": call.get("id", ""), "content": result_text}
                messages.append(tool_msg)
                transcript.append(tool_msg)
    except KeyboardInterrupt:
        print("\n  [Interrupted]\n")
        return False
    except Exception as e:
        show_error(str(e))
        print()
        return False

    prompt_tokens, completion_tokens, cost, estimated = measure_reply(chunks, messages, reply)
    s.usage.record(prompt_tokens, completion_tokens, cost)

    s.history.append({"role": "user", "content": send_msg})
    if reply or transcript:
        s.history.append({"role": "assistant", "content": reply})
    s.last_prompt = send_msg
    s.last_reply = reply
    s.turns = getattr(s, "turns", 0) + 1

    if getattr(s, "output_format", "text") in ("json", "stream-json"):
        _emit_headless(s, reply, messages, chunks)
        return True

    prefix = "~" if estimated else ""
    footer = f"tokens {prefix}{prompt_tokens:,} in | {prefix}{completion_tokens:,} out"
    if cost is None:
        footer += " | cost n/a"
    elif cost:
        footer += f" | ${cost:.4f}"
    console.print()  # the live Markdown view does not end its own line
    console.print(Text(f"  {footer}", style="dim"))
    console.print()
    run_session_hook(s, "Stop", {"reply": reply[:500]})
    return True


def _collect_tool_calls(chunks: list) -> list[dict]:
    """Rebuild tool calls from streamed chunks (arguments arrive in pieces)."""
    calls: dict[int, dict] = {}
    for chunk in chunks or []:
        for tc in _chunk_tool_calls(chunk):
            index = getattr(tc, "index", 0) or 0
            entry = calls.setdefault(index, {"id": "", "type": "function",
                                             "function": {"name": "", "arguments": ""}})
            if getattr(tc, "id", None):
                entry["id"] = tc.id
            fn = getattr(tc, "function", None)
            if fn is not None:
                if getattr(fn, "name", None):
                    entry["function"]["name"] += fn.name
                if getattr(fn, "arguments", None):
                    entry["function"]["arguments"] += fn.arguments
    return [calls[k] for k in sorted(calls) if calls[k]["function"]["name"]]


# ─── SWE Agent ────────────────────────────────────────────────

def build_agent_context(s: Session) -> str:
    """Build context from recent chat history to give the coding agent."""
    if not s.history:
        return ""
    lines = ["\n## Recent conversation context:"]
    for msg in s.history[-6:]:
        role = "User" if msg["role"] == "user" else "Assistant"
        lines.append(f"{role}: {_truncate(msg['content'], 500)}")
    return "\n".join(lines)


def snapshot_files(directory: str) -> tuple[dict, bool]:
    """Map each file path to its mtime. Returns (snapshot, truncated) where truncated means the tree was too big."""
    snap = {}
    for root, dirs, files in os.walk(directory):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS]
        for name in files:
            path = os.path.join(root, name)
            try:
                snap[path] = os.path.getmtime(path)
            except OSError:
                continue
            if len(snap) > MAX_SNAPSHOT_FILES:
                return snap, True
    return snap, False


def diff_snapshots(before: dict, after: dict, directory: str) -> tuple[list, list, list]:
    """Compare two snapshots and return (created, modified, deleted) as relative paths."""
    created = []
    modified = []
    deleted = []
    for path, mtime in after.items():
        if path not in before:
            created.append(os.path.relpath(path, directory))
        elif mtime != before[path]:
            modified.append(os.path.relpath(path, directory))
    for path in before:
        if path not in after:
            deleted.append(os.path.relpath(path, directory))
    return created, modified, deleted


def run_with_tracking(agent_name: str, cmd: list, task: str, s: Session):
    """Run an agent command, then show which files it created, changed or deleted."""
    cwd = os.getcwd()
    rows = [("Task", _truncate(task, 60))] if task else []
    rows.append(("CWD", cwd))
    print_panel(agent_name, rows)

    before, before_truncated = snapshot_files(cwd)
    try:
        subprocess.run(cmd, env=os.environ, cwd=cwd)
    except KeyboardInterrupt:
        print("\n  [Interrupted]")
    except Exception as e:
        show_error(str(e))
    after, after_truncated = snapshot_files(cwd)

    if before_truncated or after_truncated:
        print("  (Too many files to track changes in this folder; skipping the change summary.)\n")
        return

    created, modified, deleted = diff_snapshots(before, after, cwd)
    if not (created or modified or deleted):
        print("  No file changes detected.\n")
        return

    lines = [Text(f"+ {f}", style="green") for f in created]
    lines += [Text(f"~ {f}", style="yellow") for f in modified]
    lines += [Text(f"- {f}", style="red") for f in deleted]
    console.print(Panel(Group(*lines), title="Changes", title_align="left", border_style="dim", expand=False))

    summary = []
    if created:
        summary.append(f"Created: {', '.join(created)}")
    if modified:
        summary.append(f"Modified: {', '.join(modified)}")
    if deleted:
        summary.append(f"Deleted: {', '.join(deleted)}")
    if task:
        s.history.append({"role": "user", "content": f"[{agent_name} completed task: {task}]"})
    s.history.append({"role": "assistant", "content": f"{agent_name} finished. {'; '.join(summary)}"})
    print()


def find_mini_exe() -> str | None:
    """Find the mini-swe-agent entry point: next to this Python, in the launcher venv, or on PATH."""
    script_dir = os.path.dirname(os.path.abspath(__file__))
    candidate_dirs = [
        os.path.dirname(sys.executable),
        os.path.join(script_dir, ".env_cli", "Scripts"),
        os.path.join(script_dir, ".env_cli", "bin"),
    ]
    for directory in candidate_dirs:
        found = shutil.which("mini", path=directory)
        if found:
            return found
    return shutil.which("mini")


def run_code_agent(task: str, s: Session):
    """Launch mini-swe-agent for a coding task with context and change tracking."""
    mini = find_mini_exe()
    if not mini:
        show_error("mini-swe-agent not found. Re-run cli_coder.cmd, or run: pip install -r requirements.txt\n")
        return

    cwd = os.getcwd()
    full_task = f"{task}\n\nWorking directory: {cwd}{build_agent_context(s)}"
    # --exit-immediately: the agent exits when it finishes instead of waiting for follow-up input,
    # so the change summary below appears right away.
    cmd = [mini, "-t", full_task, "-y", "--exit-immediately", "--model", s.model]
    run_with_tracking("Coding Agent", cmd, task, s)


def install_hermes(hermes_exe: str) -> bool:
    install_cmd = "powershell -Command \"iex (irm https://hermes-agent.nousresearch.com/install.ps1)\""
    try:
        subprocess.run(install_cmd, shell=True, check=True)
    except subprocess.CalledProcessError:
        return False
    return os.path.isfile(hermes_exe)


def run_hermes(task: str, s: Session):
    """Launch Hermes Agent, installing it first (after confirmation) if it is missing."""
    if platform.system() != "Windows":
        print("  [Error] /hermes auto-install is currently only supported on Windows.\n")
        return

    localappdata = os.environ.get("LOCALAPPDATA")
    if not localappdata:
        print("  [Error] LOCALAPPDATA environment variable not found.\n")
        return

    hermes_exe = os.path.join(localappdata, "hermes", "bin", "hermes.exe")
    if not os.path.isfile(hermes_exe):
        print("  [Info] Hermes Agent is not installed.")
        print("  Installing it runs the install script from https://hermes-agent.nousresearch.com/install.ps1")
        answer = input("  Download and run it now? [y/N]: ").strip().lower()
        if answer != "y":
            print("  Cancelled.\n")
            return
        print("  Installing Hermes Agent (this may take a few minutes)...")
        if not install_hermes(hermes_exe):
            print(f"  [Error] Hermes Agent install failed, or hermes.exe was not found at {hermes_exe}.\n")
            return
        print("  [Success] Hermes Agent installed!")

    cwd = os.getcwd()
    full_task = f"{task}\n\nWorking directory: {cwd}{build_agent_context(s)}" if task else ""
    cmd = [hermes_exe]
    if full_task:
        cmd.append(full_task)
    run_with_tracking("Hermes Agent", cmd, task, s)


# ─── Process helpers ──────────────────────────────────────────

def _kill_process_tree(proc: subprocess.Popen):
    """Kill a shell command and everything it started (taskkill /T on Windows, the process group elsewhere)."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()


def copy_to_clipboard(text: str) -> bool:
    """Copy text to the system clipboard. Returns False if no clipboard tool is available."""
    if os.name == "nt":
        # clip.exe reads UTF-16 with a byte-order mark correctly, which keeps non-ASCII text intact.
        cmd, data = ["clip"], text.encode("utf-16")
    elif sys.platform == "darwin":
        cmd, data = ["pbcopy"], text.encode("utf-8")
    else:
        candidates = [["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]]
        cmd = next((c for c in candidates if shutil.which(c[0])), None)
        if cmd is None:
            return False
        data = text.encode("utf-8")
    try:
        subprocess.run(cmd, input=data, check=True)
    except (OSError, subprocess.CalledProcessError):
        return False
    return True


# ─── Command table ────────────────────────────────────────────

COMMANDS = {}

HELP_SECTIONS = [
    ("Coding", [
        ("/code <task>", "Start the coding agent"),
        ("/hermes [task]", "Start Hermes Agent"),
        ("/run <cmd>", "Run a shell command (output goes to chat)"),
        ("! <cmd>", "Run a shell command without leaving chat"),
        ("@agent <task>", "Delegate to a sub-agent (@Explore, @Plan, @general-purpose)"),
    ]),
    ("Files", [
        ("/ls [pattern]", "List files (supports glob)"),
        ("/read <file>", "Read file(s) into chat"),
        ("/cwd <path>", "Change working directory"),
        ("/cd [path|show]", "Move session to a directory / show directories"),
        ("/tree", "Show directory tree"),
        ("/analyze", "Summarize the project"),
        ("@<file>", "Inline a file's contents into your next message"),
    ]),
    ("Chat", [
        ("/system <text>", "Set system prompt ('/system clear' removes it)"),
        ("/retry", "Regenerate the last reply"),
        ("/copy", "Copy the last reply to the clipboard"),
        ("/history", "Show conversation log"),
        ("/save", "Save chat to a .md file"),
        ("/clear", "Clear chat history"),
        ("/compress", "Compress history into a summary (frees context)"),
        ("/compress-fast", "Truncate long tool outputs (no model call)"),
        ("/summary [path]", "Write a project/conversation summary to a file"),
        ("/export [md|json|jsonl]", "Export the session"),
        ("/context", "Show context-window usage (%)"),
        ("/cost", "Session token & cost summary"),
        ("/tasks [add|done|doing|pending|clear]", "Task board (Claude Code-style)"),
    ]),
    ("Sessions", [
        ("/resume [id]", "List or resume saved sessions"),
        ("/rename <name>", "Name/tag the current session"),
        ("/branch", "Fork this conversation into a new session"),
        ("/rewind [N]", "Rewind conversation N turns"),
        ("/restore [id]", "List checkpoints or restore files from one"),
        ("/delete <id>", "Delete a saved session"),
        ("/fork <directive>", "Spawn a background agent with full context"),
    ]),
    ("Config", [
        ("/model [name|recent|search <text>|fast|advisor|vision|image|compaction [name]]", "Pick, search, or change the AI model / per-role models"),
        ("/models [text]", "Providers and models (grouped, with ready status)"),
        ("/key", "Set up or switch provider (API key or address)"),
        ("/info", "Show settings and token usage"),
        ("/settings [key [value]]", "View or change settings (saved to ~/.cli-coder/settings.json)"),
        ("/options", "Alias of /settings; /options-ui opens the interactive options browser"),
        ("/search <query>", "Search the web (same backend/config as the web_search tool)"),
        ("/fetch <url>", "Fetch a URL as readable text"),
        ("/theme [name]", "List or change the color theme"),
        ("/vim", "Toggle vim keybindings in the prompt"),
        ("/language ui|output [lang]", "Set UI / output language"),
        ("/output-style [name]", "Set response style (Concise, Proactive, …)"),
        ("/effort <level|auto>", "Reasoning effort (auto-scale for small models)"),
        ("/think <task|on|off>", "Deep-think a task, or toggle think-before-answer"),
        ("/doctor", "Diagnostics: providers, web, MCP, memory"),
        ("/approval-mode [mode]", "Approval mode: plan|default|auto-edit|auto|yolo"),
        ("/plan [task|exit]", "Toggle plan mode or plan a task"),
        ("/permissions", "Show permission allow/ask/deny rules"),
        ("/reset", "Wipe config and start fresh"),
    ]),
    ("Memory & Extending", [
        ("/init", "Create a starter CLI_CODER.md for this project"),
        ("/memory [refresh]", "Show loaded instruction files / reload them"),
        ("/remember <text>", "Save a durable instruction to your personal memory"),
        ("/forget <text>", "Remove matching lines from your personal memory"),
        ("/mcp", "List MCP servers and their tools"),
        ("/tools", "List available tools (built-in + MCP)"),
        ("/skills", "List installed skills (run as /<name>)"),
        ("/agents", "List sub-agent definitions"),
        ("/extensions", "List installed extensions"),
        ("/hooks", "List lifecycle hooks"),
        ("/editor [file]", "Open a file in your preferred editor"),
        ("/diff", "Show git diff --stat"),
        ("/statusline [preset|on|off|<template>]", "Status line preset, visibility, or custom template"),
        ("/terminal-setup", "Show multiline / keybinding help"),
    ]),
    ("General", [
        ("/help", "Show this help"),
        ("exit / /exit", "Quit"),
    ]),
]


def command(*names):
    """Register a handler for one or more slash commands. Handlers take (args, session)."""
    def register(fn):
        for name in names:
            COMMANDS[name] = fn
        return fn
    return register


def handle_command(line: str, s: Session):
    global CURRENT_COMMAND
    parts = line.split(maxsplit=1)
    name = parts[0].lower()
    args = parts[1].strip() if len(parts) > 1 else ""
    CURRENT_COMMAND = name
    handler = COMMANDS.get(name)
    if handler is not None:
        handler(args, s)
        return
    # Custom commands (.cli-coder/commands/<name>.md) and skills
    # (.cli-coder/skills/<name>/SKILL.md) are slash commands too.
    short = name[1:] if name.startswith("/") else name
    custom = (getattr(s, "custom_commands", {}) or {}).get(short)
    if custom is not None:
        chat(custom.render(args), s)
        return
    skill = ext.find_skill(short, getattr(s, "skills", {}) or {})
    if skill is not None:
        chat(ext.get_skill_prompt(skill, args), s)
        return
    print(f"  Unknown command: {name}. Type /help\n")


@command("/help")
def cmd_help(args, s):
    table = Table.grid(padding=(0, 2))
    table.add_column(no_wrap=True)
    table.add_column()
    for title, items in HELP_SECTIONS:
        table.add_row(Text(title, style="bold yellow"), "")
        for usage, desc in items:
            table.add_row(Text(f"  {usage}", style="bold cyan"), Text(desc))
        table.add_row("", "")
    console.print(Panel(table, title="CLI CODER commands", title_align="left", border_style="dim", expand=False))


@command("/clear")
def cmd_clear(args, s):
    s.history.clear()
    s.system_prompt = None
    s.last_prompt = None
    s.last_reply = None
    os.system("cls" if os.name == "nt" else "clear")
    print(BANNER)
    print("  Conversation and system prompt cleared.\n")


@command("/model")
def cmd_model(args, s):
    text = (args or "").strip()
    recent = list(getattr(s, "recent_models", []) or [])
    if text.lower() in ("recent", "last"):
        if not recent:
            print("  No recent models yet. Use /model <name> or bare /model to pick one.\n")
            return
        for index, model in enumerate(recent, start=1):
            marker = "*" if model == s.model else " "
            print(f"   {marker} {index}. {model}")
        print("  Switch back with /model <name>.\n")
        return
    if text.lower().startswith("search "):
        query = text[7:].strip()
        entries = config.search_models(query, current_model=s.model, recent=recent)
        if not entries:
            print(f"  No models match {query!r}. Any LiteLLM model string works with /model <provider/name>.\n")
            return
        print(f"  Models matching {query!r} (* = current):")
        for entry in entries:
            marker = "*" if entry["current"] else " "
            print(f"   {marker} {entry['model']:<52} [{entry['tag']}]")
        print("  Switch with /model <name>.\n")
        return
    # Qwen Code-style model roles: /model fast|advisor|vision|image|compaction
    # lists the role; /model <role> <name> sets it (saved to settings).
    parts = text.split()
    if parts and parts[0].lower() in config.MODEL_ROLES and parts[0].lower() != "main":
        role = parts[0].lower()
        settings = _ensure_session_settings(s)
        current_role_model = config.model_for_role(role, settings, s.model) if settings else s.model
        if len(parts) == 1:
            print(f"  {role} model: {current_role_model}")
            print(f"  Set it with /model {role} <provider/name>.\n")
            return
        new_model = " ".join(parts[1:])
        if settings is not None:
            key = config.set_model_for_role(role, new_model, settings)
            try:
                path = settings.save(scope="user")
                print(f"  {role} model set to: {new_model} (model.{key}, saved to {path})\n")
            except OSError as exc:
                print(f"  [Error] {exc}\n")
        else:
            print(f"  {role} model set to: {new_model} (no settings loaded - not saved)\n")
        return
    if text:
        _set_model(s, text)
        return
    use_picker = sys.stdin.isatty() and sys.stdout.isatty()
    if use_picker:
        try:
            chosen = config.choose_model(s.model, recent=recent)
        except (KeyboardInterrupt, EOFError):
            print("\n  Model unchanged.\n")
            return
        if chosen is None:
            print("  Model unchanged.\n")
            return
        if chosen == s.model:
            print(f"  Current model: {s.model}\n")
            return
        _set_model(s, chosen)
        return
    print(f"  Current model: {s.model}")
    print("  Pick one interactively on a terminal, or run /model <provider/name>.")
    print("  Recent: /model recent · Search: /model search <text> · All: /models\n")


def _set_model(s, model: str):
    s.model = model
    try:
        config.save(MODEL_ENV, model)
    except OSError:
        pass
    recent = [m for m in (getattr(s, "recent_models", []) or []) if m != model]
    s.recent_models = [model, *recent][:5]
    settings = _session_settings(s)
    if settings is not None:
        settings.set("model.name", model)
    owner = config.model_provider(model)
    if owner is not None and owner.family != config.provider_of(model):
        print(f"  Model changed to: {model}\n")
    elif owner is not None and not os.environ.get(owner.setup_env):
        hint = owner.setup_hint or "run /key to add its key"
        print(f"  Model changed to: {model} ({owner.name} is not set up yet - {hint})\n")
    else:
        print(f"  Model changed to: {model}\n")


@command("/models")
def cmd_models(args, s):
    ready = {p.family for p in config.configured_providers()}
    current_family = config.provider_of(s.model)
    print("  Providers (* = current provider):")
    for p in PROVIDERS:
        marker = "*" if p.family == current_family else " "
        status = "ready" if p.family in ready else "not set up"
        print(f"   {marker} {p.default_model:<34} {p.name} ({status})")
    if args.strip():
        entries = config.search_models(args.strip(), current_model=s.model,
                                        recent=list(getattr(s, "recent_models", []) or []))
        if not entries:
            print(f"  No models match {args.strip()!r}.\n")
            return
        print(f"  Models matching {args.strip()!r} (* = current):")
        for entry in entries:
            marker = "*" if entry["current"] else " "
            print(f"   {marker} {entry['model']:<52} [{entry['tag']}]")
        print()
        return
    print("  Set one up with /key. Any LiteLLM model string works with /model.")
    print("  Search the catalog with /models <text> or /model search <text>.")
    print("  See docs.litellm.ai/docs/providers\n")


@command("/cwd")
def cmd_cwd(args, s):
    if not args:
        print(f"  {os.getcwd()}\n")
    elif os.path.isdir(args):
        os.chdir(args)
        print(f"  Changed to: {os.getcwd()}\n")
    else:
        print(f"  [Error] Not a valid directory: {args}\n")


@command("/ls")
def cmd_ls(args, s):
    cwd = os.getcwd()
    print(f"\n  {cwd}\n")
    try:
        if args:
            safe_args = os.path.normpath(args)
            if safe_args == ".." or safe_args.startswith(".." + os.sep) or os.path.isabs(safe_args):
                print("  [Error] Path must be relative and within the current directory.\n")
                return
            entries = sorted(os.path.basename(e) for e in glob.glob(os.path.join(cwd, safe_args)))
        else:
            entries = sorted(os.listdir(cwd))

        for entry in entries:
            full = os.path.join(cwd, entry)
            if os.path.isdir(full):
                print(f"    [DIR]  {entry}/")
            else:
                try:
                    size = os.path.getsize(full)
                except OSError:
                    size = 0
                print(f"    {_format_size(size):>8}  {entry}")
        if not entries:
            print("    (empty)")
        print()
    except OSError as e:
        print(f"  [Error] {e}\n")


@command("/tree")
def cmd_tree(args, s, max_depth=3):
    cwd = os.getcwd()
    print(f"\n  {cwd}\n")
    skip = {".git", "__pycache__", "node_modules", ".env_cli", "venv", ".venv"}

    def _tree(path, prefix, depth):
        if depth > max_depth:
            return
        try:
            entries = sorted(os.listdir(path))
        except OSError:
            return
        entries = [e for e in entries if e not in skip and not e.startswith(".")]
        for i, entry in enumerate(entries):
            full = os.path.join(path, entry)
            last = i == len(entries) - 1
            connector = "└── " if last else "├── "
            if os.path.isdir(full):
                print(f"  {prefix}{connector}{entry}/")
                _tree(full, prefix + ("    " if last else "│   "), depth + 1)
            else:
                print(f"  {prefix}{connector}{entry}")

    _tree(cwd, "", 0)
    print()


def read_file_text(path: str, limit: int) -> str:
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        return f.read(limit)


@command("/read")
def cmd_read(args, s):
    if not args:
        print("  Usage: /read <filename>\n")
        return
    cwd = os.getcwd()
    if "*" in args or "?" in args:
        matches = glob.glob(os.path.join(cwd, args))
    else:
        target = os.path.join(cwd, args) if not os.path.isabs(args) else args
        matches = [target]
    matches = [m for m in matches if os.path.isfile(m)]

    if not matches:
        print(f"  [Error] No files found: {args}\n")
        return

    loaded = 0
    for path in matches:
        name = os.path.relpath(path, cwd)
        try:
            with open(path, "rb") as f:
                if b"\x00" in f.read(1024):
                    print(f"  [Error] Skipping binary file: {name}\n")
                    continue
            content = read_file_text(path, MAX_READ_CHARS)
        except OSError as e:
            print(f"  [Error reading {name}] {e}")
            continue
        print(f"\n  ── {name} ──\n")
        print(content)
        s.history.append({"role": "user", "content": f"[File: {name}]\n```\n{content}\n```"})
        s.history.append({"role": "assistant", "content": f"I've read `{name}`. Ask me anything about it."})
        loaded += 1

    print(f"\n  ({loaded} file(s) loaded into chat context.)\n")


@command("/run")
def cmd_run(args, s):
    if not args:
        print("  Usage: /run <command>\n")
        return
    print()
    timed_out = threading.Event()
    try:
        proc = subprocess.Popen(
            args, shell=True, cwd=os.getcwd(),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", bufsize=1,
            start_new_session=os.name != "nt",  # own process group, so the whole command can be killed
        )
    except OSError as e:
        print(f"  [Error] {e}\n")
        return

    def on_timeout():
        timed_out.set()
        _kill_process_tree(proc)

    # The timer enforces the limit even while output is still streaming.
    timer = threading.Timer(RUN_TIMEOUT_SECONDS, on_timeout)
    timer.daemon = True
    timer.start()

    output_lines = []
    try:
        for line in proc.stdout:
            print(line, end="")
            output_lines.append(line)
        proc.wait()
    except KeyboardInterrupt:
        _kill_process_tree(proc)
        print("\n  [Interrupted]")
    finally:
        timer.cancel()
        proc.stdout.close()

    if timed_out.is_set():
        print(f"  [Error] Command timed out ({RUN_TIMEOUT_SECONDS}s limit).\n")
    elif proc.returncode:
        print(f"\n  Exit code: {proc.returncode}")

    # Feed the last 50 lines of output into the chat context.
    output = "".join(output_lines[-50:])
    if output.strip():
        s.history.append({"role": "user", "content": f"[Ran: {args}]\n```\n{output}\n```"})
        s.history.append({"role": "assistant", "content": f"Command `{args}` completed. I can see the output."})
    print()


@command("/system")
def cmd_system(args, s):
    if not args:
        if s.system_prompt:
            print(f"  Current system prompt: {s.system_prompt}\n")
        else:
            print("  No system prompt set. Usage: /system <prompt>\n")
        return
    if args.lower() == "clear":
        s.system_prompt = None
        print("  System prompt cleared.\n")
        return
    s.system_prompt = args
    print("  System prompt set.\n")


@command("/history")
def cmd_history(args, s):
    if not s.history:
        print("  No conversation history.\n")
        return
    print()
    for i, msg in enumerate(s.history):
        role = "You" if msg["role"] == "user" else "AI "
        print(f"  [{i + 1:>2}] {role}: {_truncate(msg['content'], 200)}")
    print()


@command("/save")
def cmd_save(args, s):
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"chat_{ts}.md"
    filepath = os.path.join(os.getcwd(), filename)
    try:
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(f"# CLI CODER Chat — {ts}\n\n")
            f.write(f"**Model:** {s.model}\n\n")
            if s.system_prompt:
                f.write(f"**System:** {s.system_prompt}\n\n")
            f.write("---\n\n")
            for msg in s.history:
                role = "**You**" if msg["role"] == "user" else "**AI**"
                f.write(f"{role}:\n\n{msg['content']}\n\n---\n\n")
        print(f"  Saved to: {filename}\n")
    except OSError as e:
        print(f"  [Error] {e}\n")


@command("/copy")
def cmd_copy(args, s):
    if not s.last_reply:
        print("  Nothing to copy yet.\n")
        return
    if copy_to_clipboard(s.last_reply):
        print("  Copied the last reply to the clipboard.\n")
    else:
        print("  [Error] No clipboard tool found (Windows: clip, macOS: pbcopy, Linux: xclip or wl-copy).\n")


@command("/retry")
def cmd_retry(args, s):
    if s.last_prompt is None:
        print("  Nothing to retry yet.\n")
        return
    tail = s.history[-2:]
    is_last_exchange = (
        len(tail) == 2
        and tail[0] == {"role": "user", "content": s.last_prompt}
        and tail[1] == {"role": "assistant", "content": s.last_reply}
    )
    if is_last_exchange:
        del s.history[-2:]
    if not chat(s.last_prompt, s) and is_last_exchange:
        s.history.extend(tail)


@command("/key")
def cmd_key(args, s):
    provider = choose_provider()
    if provider.family != provider_of(s.model):
        s.model = provider.default_model
        config.save(MODEL_ENV, s.model)
        print(f"  Model auto-set to: {s.model}\n")
    else:
        print(f"  Keeping current model: {s.model}\n")


@command("/info")
def cmd_info(args, s):
    u = s.usage
    cost_text = f"${u.cost:.4f}"
    if u.unpriced_replies:
        cost_text += f" ({u.unpriced_replies} repl{'y' if u.unpriced_replies == 1 else 'ies'} without price data)"
    effort = _resolve_effort(s)
    rows = [
        ("Version", __version__),
        ("Model", s.model),
        ("Provider", config.provider_of(s.model)),
        ("Size hint", reason_mod.model_size_hint(s.model)),
        ("Reasoning effort", f"{effort or 'unset'} ({'explicit' if getattr(s, 'effort', None) else 'auto'})"),
        ("Approval mode", getattr(s, "approval_mode", "default")),
        ("CWD", os.getcwd()),
        ("System prompt", _truncate(s.system_prompt or "(none)", 60)),
        ("History", f"{len(s.history)} messages"),
        ("Context budget", f"{CONTEXT_BUDGET_CHARS:,} chars per request"),
        ("Tokens (session)", f"{u.prompt_tokens:,} in | {u.completion_tokens:,} out"),
        ("Cost (session)", cost_text),
        ("Web searches", f"{getattr(s, 'web_search_count', 0)} this session"),
    ]
    for p in PROVIDERS:
        key_value = os.environ.get(p.key_env) if p.key_env else None
        if key_value:
            rows.append((p.key_env, mask_key(key_value)))
        address = os.environ.get(p.endpoint_env) if p.endpoint_env else None
        if address:
            rows.append((p.endpoint_env, address))
    print_panel("Info", rows)


@command("/tasks")
def cmd_tasks(args, s):
    """Claude Code-style task board: /tasks add|done|doing|pending|clear."""
    text = (args or "").strip()
    tasks = getattr(s, "tasks", None)
    if tasks is None:
        s.tasks = tasks = []
    low = text.lower()
    if low.startswith("add "):
        task_text = text[4:].strip()
        if not task_text:
            print("  Usage: /tasks add <text>\n")
            return
        s.task_counter = int(getattr(s, "task_counter", 0) or 0) + 1
        tasks.append({"id": s.task_counter, "text": task_text, "status": "pending"})
        print(f"  Task #{s.task_counter} added: {task_text}\n")
        return
    if low == "clear":
        count = len(tasks)
        tasks.clear()
        print(f"  Cleared {count} task(s).\n")
        return
    parts = low.split()
    if len(parts) == 2 and parts[0] in ("done", "doing", "pending", "start", "complete"):
        try:
            task_id = int(parts[1])
        except ValueError:
            print("  Usage: /tasks done <id> | doing <id> | pending <id>\n")
            return
        status = {"done": "done", "complete": "done", "doing": "in_progress",
                  "start": "in_progress", "pending": "pending"}[parts[0]]
        for task in tasks:
            if task["id"] == task_id:
                task["status"] = status
                print(f"  Task #{task_id} -> {status}.\n")
                return
        print(f"  No task #{task_id}.\n")
        return
    if not tasks:
        print("  No tasks yet. /tasks add <text> to create one.\n")
        return
    marks = {"done": "[x]", "in_progress": "[~]", "pending": "[ ]"}
    for task in tasks:
        print(f"   {marks.get(task['status'], '[ ]')} #{task['id']} {task['text']}")
    done = sum(1 for t in tasks if t["status"] == "done")
    print(f"  {done}/{len(tasks)} done.\n")


@command("/cost")
def cmd_cost(args, s):
    """Claude Code-style cost summary for this session."""
    u = s.usage
    rows = [
        ("Model", s.model),
        ("Prompt tokens", f"{u.prompt_tokens:,}"),
        ("Completion tokens", f"{u.completion_tokens:,}"),
        ("Total tokens", f"{u.prompt_tokens + u.completion_tokens:,}"),
        ("Cost (session)", f"${u.cost:.4f}"),
        ("Unpriced replies", str(u.unpriced_replies)),
        ("Turns", str(getattr(s, "turns", 0))),
        ("Web searches", str(getattr(s, "web_search_count", 0))),
    ]
    print_panel("Session cost", rows)
    print()


@command("/doctor")
def cmd_doctor(args, s):
    """Claude Code-style diagnostics: config, providers, web, MCP, memory."""
    settings = _ensure_session_settings(s)
    rows = [("Version", __version__), ("Model", s.model), ("CWD", os.getcwd())]
    ready = config.configured_providers()
    rows.append(("Providers ready", ", ".join(p.name for p in ready) or "(none - run /key)"))
    if settings is None:
        rows.append(("Settings", "(none loaded)"))
    else:
        rows.append(("Settings (user)", str(settings_mod.user_settings_path())))
        rows.append(("Settings (workspace)", str(settings_mod.workspace_settings_path())))
        rows.append(("Web search backend", str(settings.get("webSearch.backend", "auto"))))
        rows.append(("Web search enabled", str(settings.get("webSearch.enabled", True))))
        rows.append(("Reasoning effort", _resolve_effort(s) or "unset"))
    rows.append(("MCP servers", str(len(getattr(s, "mcp_clients", {}) or {}) or 0)))
    rows.append(("Context files", str(len(getattr(s, "context_files", []) or []))))
    rows.append(("Tools offered", str(len(_tool_definitions(s)))))
    print_panel("Doctor", rows)
    print("  Checks: providers need a key (or Ollama address) in .env; web search falls back to DuckDuckGo keylessly.\n")


@command("/reset")
def cmd_reset(args, s):
    confirm = input("  Are you sure? This will delete your saved config. [y/N]: ").strip().lower()
    if confirm != "y":
        print("  Cancelled.\n")
        return
    if config.ENV_PATH.exists():
        os.remove(config.ENV_PATH)
    s.history.clear()
    print("  Config wiped. Restart cli_coder.cmd to set up again.\n")
    sys.exit(0)


@command("/analyze", "/analyse")
def cmd_analyze(args, s):
    cwd = os.getcwd()
    print("\n  Analyzing project... (reading context)")
    context = []

    readme_path = os.path.join(cwd, "README.md")
    if os.path.isfile(readme_path):
        context.append(f"README.md:\n{read_file_text(readme_path, 2000)}\n")

    # Prioritize core entrypoints, then read up to 3 python files for context
    py_files = glob.glob(os.path.join(cwd, "*.py"))
    py_files.sort(key=lambda x: 0 if os.path.basename(x).lower() in ("main.py", "app.py", "config.py") else 1)
    for path in py_files[:3]:
        context.append(f"{os.path.basename(path)}:\n{read_file_text(path, 2000)}\n")

    context_str = "\n".join(context)
    prompt = (
        "Based on the following files from my project, tell me what this project is about "
        "in a single short paragraph. Do not be overly verbose.\n\n" + context_str
    )
    chat(prompt, s)


@command("/code")
def cmd_code(args, s):
    if not args:
        print("  Usage: /code <describe what you want built, fixed, or analyzed>\n")
        return
    # Fast path for simple analysis requests, so they skip the slower agent loop
    if args.lower() in ANALYSIS_WORDS:
        cmd_analyze("", s)
        return
    run_code_agent(args, s)


@command("/hermes")
def cmd_hermes(args, s):
    run_hermes(args, s)


# ─── Settings, theme, approval (v1.4) ─────────────────────────

def _ensure_session_settings(s: Session):
    if _session_settings(s) is None:
        s.settings = get_settings()
    return _session_settings(s)


def _apply_theme(s: Session, name: str) -> None:
    theme = themes_mod.get_theme(
        name,
        user_dir=s.user_home,
        workspace_dir=settings_mod.workspace_dir(),
    )
    s.theme = theme
    s.theme_name = name
    try:
        themes_mod.apply_theme(console, theme)
    except Exception:
        pass


@command("/theme")
def cmd_theme(args, s):
    show_thinking = bool(getattr(s, "show_thinking", True))
    _ = show_thinking  # reserved for the thinking renderer
    if not args:
        try:
            available = themes_mod.available_theme_names(
                user_dir=s.user_home,
                workspace_dir=settings_mod.workspace_dir(),
            )
        except Exception:
            available = themes_mod.theme_names()
        current = getattr(s, "theme_name", "default")
        print("  Themes (* = current):")
        for name in available:
            marker = "*" if name == current else " "
            print(f"   {marker} {name}")
        print("  Switch with /theme <name> or /options. Custom themes: ~/.cli-coder/themes/<name>.json\n")
        return
    _apply_theme(s, args.strip())
    print(f"  Theme set to: {args.strip()}\n")


_APPROVAL_CYCLE = ("plan", "default", "auto-edit", "auto", "yolo")


@command("/approval-mode", "/plan")
def cmd_approval_mode(args, s):
    # /plan toggles plan mode; /plan <task> plans that task; /plan exit leaves it.
    low = args.strip().lower()
    if "plan" in CURRENT_COMMAND and low == "":
        # plain /plan toggles
        if getattr(s, "approval_mode", "default") == "plan":
            s.approval_mode = getattr(s, "_pre_plan_mode", "default")
            print(f"  Exited plan mode. Approval mode: {s.approval_mode}\n")
        else:
            s._pre_plan_mode = getattr(s, "approval_mode", "default")
            s.approval_mode = "plan"
            print("  Plan mode on (read-only). /plan exit to leave.\n")
        return
    if args.strip().lower() == "exit" and "plan" in CURRENT_COMMAND:
        s.approval_mode = getattr(s, "_pre_plan_mode", "default")
        print(f"  Exited plan mode. Approval mode: {s.approval_mode}\n")
        return
    if not args and "approval-mode" in CURRENT_COMMAND:
        print("  Approval mode (current session only):")
        for mode in _APPROVAL_CYCLE:
            marker = "*" if mode == getattr(s, "approval_mode", "default") else " "
            desc = {
                "plan": "read-only analysis, no execution",
                "default": "ask permission for edits and shell",
                "auto-edit": "edits auto-approved, shell asks",
                "auto": "classifier-evaluated (autonomous)",
                "yolo": "auto-approve everything",
            }[mode]
            print(f"   {marker} {mode:<10} {desc}")
        print("  Switch with /approval-mode <mode> or /approval-mode <mode> --project|--user\n")
        return
    # /plan <task>: plan the task now.
    if "plan" in CURRENT_COMMAND and args:
        s._pre_plan_mode = getattr(s, "approval_mode", "default")
        s.approval_mode = "plan"
        print("  Plan mode on (read-only). Analyzing...\n")
        chat(args, s)
        return
    # /approval-mode <mode> [--project|--user]
    tokens = args.split()
    if not tokens:
        return
    mode = tokens[0].lower()
    if mode not in perms.APPROVAL_MODES:
        print(f"  Unknown approval mode: {mode}. Choices: {', '.join(perms.APPROVAL_MODES)}\n")
        return
    s.approval_mode = mode
    settings = _ensure_session_settings(s)
    if settings is not None:
        settings.set("tools.approvalMode", mode)
        if "--project" in tokens:
            settings.save(scope="project")
            print(f"  Approval mode set to {mode} (project settings).\n")
        elif "--user" in tokens:
            settings.save(scope="user")
            print(f"  Approval mode set to {mode} (user settings).\n")
        else:
            print(f"  Approval mode set to {mode} (this session only).\n")
    else:
        print(f"  Approval mode set to {mode}.\n")


# Tracks which command name is currently dispatching (for /plan vs /approval-mode).
CURRENT_COMMAND = ""


@command("/vim")
def cmd_vim(args, s):
    if args.strip().lower() in ("off", "false", "0", "no"):
        s.vim_mode = False
    elif args.strip().lower() in ("on", "true", "1", "yes"):
        s.vim_mode = True
    else:
        s.vim_mode = not getattr(s, "vim_mode", False)
    state = "on" if s.vim_mode else "off"
    print(f"  Vim mode {state} (applies to the next prompt).\n")
    settings = _ensure_session_settings(s)
    if settings is not None:
        settings.set("general.vimMode", s.vim_mode)
        try:
            settings.save(scope="user")
        except OSError:
            pass


@command("/language")
def cmd_language(args, s):
    settings = _ensure_session_settings(s)
    parts = args.split(maxsplit=1)
    if not parts:
        ui = settings.get("general.language.ui", "") if settings else ""
        out = settings.get("general.language.output", "") if settings else ""
        print(f"  UI language: {ui or '(default)'}")
        print(f"  Output language: {out or '(default)'}\n")
        return
    kind = parts[0].lower()
    value = parts[1].strip() if len(parts) > 1 else ""
    if kind not in ("ui", "output"):
        print("  Usage: /language ui [lang] | /language output [lang]\n")
        return
    if settings is not None:
        settings.set(f"general.language.{kind}", value)
        try:
            settings.save(scope="user")
        except OSError:
            pass
    print(f"  {kind} language set to: {value or '(default)'}\n")


@command("/output-style")
def cmd_output_style(args, s):
    style = args.strip()
    if not style:
        names = ["default"] + list(BUILTIN_OUTPUT_STYLES.keys())[1:]
        print("  Output styles (* = current):")
        for name in names:
            marker = "*" if name.lower() == (getattr(s, "output_style", "default") or "default").lower() else " "
            print(f"   {marker} {name}")
        print("  Switch with /output-style <name>. Custom: ~/.cli-coder/output-styles/<name>.md\n")
        return
    s.output_style = style
    settings = _ensure_session_settings(s)
    if settings is not None:
        settings.set("general.outputStyle", style)
        try:
            settings.save(scope="user")
        except OSError:
            pass
    print(f"  Output style set to: {style}\n")


@command("/effort")
def cmd_effort(args, s):
    level = args.strip().lower()
    if not level:
        resolved = _resolve_effort(s)
        origin = "explicit" if getattr(s, "effort", None) else "auto (small models think harder)"
        print(f"  Reasoning effort: {resolved or 'unset'} ({origin})")
        print(f"  Model: {s.model} (size hint: {reason_mod.model_size_hint(s.model)})")
        print("  Set it with /effort low|medium|high|xhigh|max or /effort auto.\n")
        return
    if level == "auto":
        s.effort = None
        settings = _session_settings(s)
        if settings is not None:
            settings.set("reasoning.effort", "")
        print(f"  Reasoning effort: auto (effective {_resolve_effort(s) or 'unset'} for {s.model})\n")
        return
    if level not in reason_mod.EFFORT_LEVELS:
        print("  Usage: /effort low|medium|high|xhigh|max|auto\n")
        return
    s.effort = level
    settings = _ensure_session_settings(s)
    if settings is not None:
        settings.set("reasoning.effort", level)
        try:
            settings.save(scope="user")
        except OSError:
            pass
    print(f"  Reasoning effort set to: {level}\n")


@command("/think")
def cmd_think(args, s):
    """Deep-think one task: run a reasoning pre-pass, then answer with the
    plan folded in. Especially effective with smaller models."""
    task = (args or "").strip()
    if not task:
        print("  Usage: /think <task>  (or /think on|off to toggle think-before-answer)\n")
        return
    low = task.lower()
    if low in ("on", "off", "auto"):
        settings = _ensure_session_settings(s)
        if low == "auto":
            s.think_before_answer = False
            if settings is not None:
                settings.set("reasoning.thinkBeforeAnswer", False)
            print("  Think-before-answer: auto (settings default).\n")
        else:
            enabled = low == "on"
            s.think_before_answer = enabled
            if settings is not None:
                settings.set("reasoning.thinkBeforeAnswer", enabled)
                try:
                    settings.save(scope="user")
                except OSError:
                    pass
            print(f"  Think-before-answer: {'on' if enabled else 'off'}.\n")
        return
    effort = _resolve_effort(s) or reason_mod.effort_for_model(s.model) or "high"
    print(f"  Thinking ({effort} effort, {s.model})...\n")
    scratch = Session(model=s.model)
    scratch.settings = s.settings
    scratch.system_prompt = reason_mod.THINK_SYSTEM_PROMPT
    scratch.context_files = list(getattr(s, "context_files", []) or [])
    scratch.history = [dict(m) for m in s.history]
    scratch.effort = effort
    plan_prompt = (
        "Plan your approach to this task, step by step. Identify the goal, "
        "the files/facts involved, edge cases, and the verification steps. "
        "Output only the plan, briefly.\n\nTask:\n" + task
    )
    if not chat(plan_prompt, scratch) or not scratch.last_reply:
        print("  [Error] /think pre-pass failed; answering directly.\n")
        chat(task, s)
        return
    plan = scratch.last_reply.strip()
    follow_up = (
        f"Task:\n{task}\n\nA careful reasoning pass produced this plan — "
        f"follow it, adapt where needed, and give the final answer:\n\n{plan}"
    )
    chat(follow_up, s)


@command("/settings", "/config", "/options")
def cmd_settings(args, s):
    settings = _ensure_session_settings(s)
    if settings is None:
        print("  No settings loaded.\n")
        return
    parts = args.split(maxsplit=1)
    if not parts:
        rows = [(k, _truncate(str(v), 60)) for k, v in _flatten_settings(settings.as_dict())]
        print_panel("Settings (defaults < system < user < workspace < env < CLI)", rows)
        print(f"  User:      {settings_mod.user_settings_path()}")
        print(f"  Workspace: {settings_mod.workspace_settings_path()}\n")
        return
    key = parts[0]
    value = parts[1].strip() if len(parts) > 1 else ""
    if not value:
        current = settings.get(key)
        pretty = json.dumps(current, indent=2) if isinstance(current, (dict, list)) else current
        print(f"  {key} = {pretty}\n")
        return
    # Coerce common scalars so /settings tools.vimMode true works sensibly.
    if value.lower() in ("true", "false"):
        coerced = value.lower() == "true"
    else:
        try:
            coerced = int(value)
        except ValueError:
            try:
                coerced = float(value)
            except ValueError:
                coerced = value
    settings.set(key, coerced)
    try:
        path = settings.save(scope="user")
        print(f"  {key} = {coerced!r} (saved to {path})\n")
    except OSError as exc:
        print(f"  [Error] {exc}\n")


@command("/options-ui")
def cmd_options_ui(args, s):
    """Interactive options browser (Qwen Code Settings-dialog style):
    categorized, numbered switches for the friendly knobs. Falls back to a
    printed table anywhere input is not a TTY."""
    settings = _ensure_session_settings(s)
    if settings is None:
        print("  No settings loaded.\n")
        return
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    while True:
        print("\n  CLI CODER options (* = on/current):\n")
        for index, option in enumerate(OPTIONS_REGISTRY, start=1):
            current = _option_value(settings, option, s)
            if isinstance(current, bool):
                marker = "x" if current else " "
                state = "on" if current else "off"
            else:
                marker = "*"
                state = str(current)
            print(f"   {index:>2}. [{marker}] {option['label']:<34} {state}")
        print("\n  Type a number to change it, q to quit.\n")
        if not interactive:
            print("  (Non-interactive terminal - use /settings <key> <value> to change options.)\n")
            return
        try:
            choice = input("  Option number (q to quit): ").strip().lower()
        except (KeyboardInterrupt, EOFError):
            print("\n  Options closed.\n")
            return
        if choice in ("q", "quit", "exit", ""):
            print("  Options closed.\n")
            return
        if not choice.isdigit() or not (1 <= int(choice) <= len(OPTIONS_REGISTRY)):
            print(f"  Please enter a number from 1 to {len(OPTIONS_REGISTRY)}.")
            continue
        option = OPTIONS_REGISTRY[int(choice) - 1]
        _toggle_option(settings, option, s)


OPTIONS_REGISTRY = [
    {"label": "General: vim mode", "key": "general.vimMode", "kind": "bool"},
    {"label": "General: autosave sessions", "key": "general.autosave", "kind": "bool", "default": True},
    {"label": "UI: status line", "key": "ui.showStatusLine", "kind": "bool", "default": True},
    {"label": "UI: show thinking", "key": "ui.showThinking", "kind": "bool", "default": True, "apply": "_apply_show_thinking"},
    {"label": "UI: theme", "key": "ui.theme", "kind": "choice", "choices": ["default", "dark", "light", "mono", "solarized", "night", "ocean", "high-contrast"]},
    {"label": "UI: status-line preset", "key": "ui.statusLinePreset", "kind": "choice", "choices": ["default", "compact", "detailed", "minimal"]},
    {"label": "Model: temperature", "key": "model.generationConfig.temperature", "kind": "number", "default": None},
    {"label": "Model: max tokens", "key": "model.generationConfig.maxTokens", "kind": "number", "default": None},
    {"label": "Reasoning: effort", "key": "reasoning.effort", "kind": "choice", "choices": ["auto", "low", "medium", "high", "xhigh", "max"], "default": "auto", "apply": "_apply_reasoning_effort"},
    {"label": "Reasoning: auto-scale small models", "key": "reasoning.autoScaleForSmallModels", "kind": "bool", "default": True},
    {"label": "Reasoning: think before answer", "key": "reasoning.thinkBeforeAnswer", "kind": "bool", "default": False, "apply": "_apply_think_before_answer"},
    {"label": "Web: search enabled", "key": "webSearch.enabled", "kind": "bool", "default": True},
    {"label": "Web: search backend", "key": "webSearch.backend", "kind": "choice", "choices": ["auto", "duckduckgo", "brave", "tavily", "exa", "searxng", "custom"], "default": "auto"},
    {"label": "Web: results per search", "key": "webSearch.maxResults", "kind": "number", "default": 5},
    {"label": "Web: search cap/session", "key": "webSearch.maxPerSession", "kind": "number", "default": 200},
    {"label": "Web: fetch enabled", "key": "webFetch.enabled", "kind": "bool", "default": True},
    {"label": "Web: fetch max chars", "key": "webFetch.maxChars", "kind": "number", "default": 20000},
    {"label": "Tools: approval mode", "key": "tools.approvalMode", "kind": "choice", "choices": list(perms.APPROVAL_MODES), "default": "default", "apply": "_apply_approval_mode"},
    {"label": "Tools: backups (checkpoints)", "key": "tools.enableBackups", "kind": "bool", "default": True},
    {"label": "Context: max chars", "key": "context.maxContextChars", "kind": "number", "default": 120000},
    {"label": "Memory: auto memory", "key": "memory.enableManagedAutoMemory", "kind": "bool", "default": False},
    {"label": "Output: format", "key": "output.format", "kind": "choice", "choices": ["text", "json", "stream-json"], "default": "text"},
]


def _option_value(settings, option, s):
    value = settings.get(option["key"], option.get("default"))
    apply = option.get("apply")
    if apply:
        fn = globals().get(apply)
        if fn is not None:
            try:
                return fn(s, settings, value, dry_run=True)
            except Exception:
                return value
    return value


def _apply_show_thinking(s, settings, value=None, *, dry_run=False):
    if dry_run:
        return bool(getattr(s, "show_thinking", True))
    s.show_thinking = bool(value)
    return s.show_thinking


def _apply_approval_mode(s, settings, value=None, *, dry_run=False):
    if dry_run:
        return getattr(s, "approval_mode", "default")
    s.approval_mode = value
    return value


def _apply_reasoning_effort(s, settings, value=None, *, dry_run=False):
    if dry_run:
        return getattr(s, "effort", None) or "auto"
    s.effort = None if (value in (None, "", "auto")) else value
    return s.effort or "auto"


def _apply_think_before_answer(s, settings, value=None, *, dry_run=False):
    if dry_run:
        return bool(getattr(s, "think_before_answer", False))
    s.think_before_answer = bool(value)
    return s.think_before_answer


def _coerce_option_value(raw: str):
    text = raw.strip()
    lowered = text.lower()
    if lowered in ("true", "yes", "on", "1"):
        return True
    if lowered in ("false", "no", "off", "0"):
        return False
    if lowered in ("null", "none", "unset"):
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        return text


def _toggle_option(settings, option, s) -> object:
    """Flip/cycle one option in the browser: booleans toggle, choices cycle,
    numbers prompt. Saves to user settings and applies session side effects."""
    key = option["key"]
    kind = option["kind"]
    current = _option_value(settings, option, s)
    if kind == "bool":
        new_value = not bool(current)
    elif kind == "choice":
        choices = [str(c) for c in option.get("choices", [])]
        try:
            index = choices.index(str(current))
        except ValueError:
            index = -1
        new_value = choices[(index + 1) % len(choices)] if choices else current
    else:
        raw = input(f"  {option['label']} [{current}]: ").strip()
        if not raw:
            return current
        new_value = _coerce_option_value(raw)
    settings.set(key, new_value)
    apply_name = option.get("apply")
    if apply_name:
        fn = globals().get(apply_name)
        if fn is not None:
            fn(s, settings, new_value)
    _apply_option_side_effects(settings, option, new_value, s)
    try:
        settings.save(scope="user")
        print(f"  {option['label']} -> {new_value!r} (saved)\n")
    except OSError as exc:
        print(f"  [Error] {exc}\n")
    return new_value


def _apply_option_side_effects(settings, option, value, s):
    key = option["key"]
    if key == "ui.theme":
        _apply_theme(s, str(value))
    elif key == "general.vimMode":
        s.vim_mode = bool(value)
    elif key == "output.format" and value in ("text", "json", "stream-json"):
        s.output_format = str(value)


@command("/search")
def cmd_search(args, s):
    query = (args or "").strip()
    if not query:
        print("  Usage: /search <query>\n")
        return
    settings = _ensure_session_settings(s)
    if settings is not None and settings.get("webSearch.enabled", True) is False:
        print("  Web search is disabled (webSearch.enabled is false).\n")
        return
    cap = webtools.resolve_max_per_session(settings.get("webSearch.maxPerSession") if settings else None)
    used = int(getattr(s, "web_search_count", 0) or 0)
    if used >= cap:
        print(f"  Session search limit reached ({used}/{cap}).\n")
        return
    s.web_search_count = used + 1
    print(f"  Searching the web for {query!r}...\n")
    try:
        backend = webtools.resolve_backend(settings, http_get=getattr(s, "_web_http_get", None))
        text = webtools.execute_search(webtools.SearchRequest(query=query), settings, backend=backend)
    except webtools.WebSearchError as exc:
        print(f"  [Error] {exc}\n")
        return
    print(text)
    print()


@command("/fetch")
def cmd_fetch(args, s):
    url = (args or "").strip()
    if not url:
        print("  Usage: /fetch <url>\n")
        return
    settings = _ensure_session_settings(s)
    if settings is not None and settings.get("webFetch.enabled", True) is False:
        print("  Web fetch is disabled (webFetch.enabled is false).\n")
        return
    timeout = settings.get("webFetch.timeoutSeconds", 30) if settings else 30
    max_chars = settings.get("webFetch.maxChars", webtools.DEFAULT_FETCH_MAX_CHARS) if settings else webtools.DEFAULT_FETCH_MAX_CHARS
    print(f"  Fetching {url}...\n")
    try:
        text = webtools.fetch_url(url, timeout=timeout, max_chars=max_chars,
                                  fetcher=getattr(s, "_web_http_get", None))
    except webtools.WebToolsError as exc:
        print(f"  [Error] {exc}\n")
        return
    print(text)
    print()



def _flatten_settings(data: dict, prefix: str = "") -> list[tuple[str, object]]:
    rows = []
    for key in sorted(data):
        value = data[key]
        dotted = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict) and value:
            rows.extend(_flatten_settings(value, dotted))
        else:
            rows.append((dotted, value))
    return rows


@command("/memory")
def cmd_memory(args, s):
    low = args.strip().lower()
    settings = _ensure_session_settings(s)
    if low == "refresh":
        ws = Path(os.getcwd())
        s.context_files = ext.load_context_files(ws, s.user_home, settings)
        print(f"  Memory refreshed ({len(s.context_files)} file(s) loaded).\n")
        return
    print("  Memory files loaded this session:")
    if not s.context_files:
        print("    (none — add CLI_CODER.md, AGENTS.md, ~/.cli-coder/personal/CLI_CODER.md,")
        print("     or .cli-coder/CLI_CODER.local.md)\n")
        return
    for label, content in s.context_files:
        print(f"    {label} ({len(content):,} chars)")
    print("  /memory refresh reloads them. /init creates a starter CLI_CODER.md.\n")


@command("/remember")
def cmd_remember(args, s):
    if not args.strip():
        print("  Usage: /remember <text to remember>\n")
        return
    personal = s.user_home / "personal" / "CLI_CODER.md"
    personal.parent.mkdir(parents=True, exist_ok=True)
    line = f"- {args.strip()}"
    try:
        if personal.is_file():
            existing = personal.read_text(encoding="utf-8", errors="ignore")
            if line not in existing:
                personal.write_text(existing.rstrip() + "\n" + line + "\n", encoding="utf-8")
        else:
            personal.write_text(f"# Personal instructions\n\n{line}\n", encoding="utf-8")
    except OSError as exc:
        print(f"  [Error] {exc}\n")
        return
    # Reload so the next message includes it.
    settings = _ensure_session_settings(s)
    s.context_files = ext.load_context_files(Path(os.getcwd()), s.user_home, settings)
    print(f"  Remembered. ({personal})\n")


@command("/forget")
def cmd_forget(args, s):
    query = args.strip().lower()
    if not query:
        print("  Usage: /forget <text to remove>\n")
        return
    personal = s.user_home / "personal" / "CLI_CODER.md"
    if not personal.is_file():
        print("  Nothing to forget.\n")
        return
    try:
        lines = personal.read_text(encoding="utf-8", errors="ignore").splitlines()
        kept = [ln for ln in lines if query not in ln.lower()]
        removed = len(lines) - len(kept)
        personal.write_text("\n".join(kept) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"  [Error] {exc}\n")
        return
    settings = _ensure_session_settings(s)
    s.context_files = ext.load_context_files(Path(os.getcwd()), s.user_home, settings)
    print(f"  Removed {removed} line(s) matching {query!r}.\n")


@command("/hooks")
def cmd_hooks(args, s):
    hooks = getattr(s, "hooks", {}) or {}
    if not hooks:
        print("  No hooks configured. Add hooks.json to ~/.cli-coder or .cli-coder/.\n")
        return
    print("  Hooks:")
    for event in ext.HOOK_EVENTS:
        entries = hooks.get(event) or []
        if entries:
            commands = [e.get("command", "") if isinstance(e, dict) else str(e) for e in entries]
            print(f"    {event}: {'; '.join(commands)}")
    print()


@command("/mcp")
def cmd_mcp(args, s):
    clients = getattr(s, "mcp_clients", {}) or {}
    if not clients:
        print("  No MCP servers connected.")
        print("  Add them under \"mcpServers\" in ~/.cli-coder/settings.json or .cli-coder/settings.json.\n")
        return
    print("  MCP servers:")
    for name, client in clients.items():
        try:
            tools = client.list_tools()
        except Exception as exc:
            print(f"   {name} (error: {exc})")
            continue
        print(f"   {name} ({len(tools)} tool(s))")
        for tool in tools:
            desc = (tool.get("description") or "").strip().splitlines()
            suffix = f" — {desc[0][:120]}" if desc else ""
            print(f"     {tool.get('name', '?')}{suffix}")
    print()


@command("/tools")
def cmd_tools(args, s):
    print("  Available tools:")
    for tool in BUILTIN_TOOLS:
        fn = tool.get("function", {})
        print(f"    {fn.get('name')} — {fn.get('description', '')}")
    clients = getattr(s, "mcp_clients", {}) or {}
    for name, client in clients.items():
        try:
            for tool in client.list_tools():
                print(f"    mcp__{name}__{tool.get('name', '?')} — {(tool.get('description') or '')[:80]}")
        except Exception as exc:
            print(f"    mcp__{name} (error: {exc})")
    print()


@command("/skills")
def cmd_skills(args, s):
    skills = getattr(s, "skills", {}) or {}
    if not skills:
        print("  No skills found. Add ~/.cli-coder/skills/<name>/SKILL.md or .cli-coder/skills/<name>/SKILL.md.\n")
        return
    print("  Skills (run with /<name>):")
    for skill in sorted(skills.values(), key=lambda sk: sk.name):
        desc = (skill.description or "").strip()
        print(f"    /{skill.name:<20} {desc[:100]}")
    print()


@command("/agents")
def cmd_agents(args, s):
    agents = getattr(s, "agents", {}) or {}
    if not agents:
        print("  No agents.\n")
        return
    print("  Sub-agents (run with @<name> <task>):")
    for agent in sorted(agents.values(), key=lambda a: a.name):
        desc = (agent.description or "").strip()
        print(f"    @{agent.name:<20} {desc[:100]}")
    print("  Built-ins: @general-purpose, @Explore (read-only), @Plan (read-only).")
    print("  Custom: ~/.cli-coder/agents/<name>.md or .cli-coder/agents/<name>.md\n")


@command("/extensions")
def cmd_extensions(args, s):
    exts = ext.installed_extensions(s.user_home, Path(os.getcwd()))
    if not exts:
        print("  No extensions installed.")
        print("  Drop a directory with extension.json (and skills/, commands/, agents/)")
        print("  into ~/.cli-coder/extensions/ or .cli-coder/extensions/.\n")
        return
    print("  Extensions:")
    for e in exts:
        ver = f" v{e['version']}" if e.get("version") else ""
        print(f"    {e['name']}{ver} — {e.get('description', '')}")
        print(f"      {e.get('path', '')}")
    print()


@command("/permissions")
def cmd_permissions(args, s):
    settings = _ensure_session_settings(s)
    if settings is None:
        print("  No settings loaded.\n")
        return
    print("  Permission rules (deny > ask > allow, then approval mode):")
    for kind in ("allow", "ask", "deny"):
        rules = settings.get(f"permissions.{kind}", []) or []
        print(f"    {kind}: {', '.join(rules) if rules else '(none)'}")
    print(f"    additionalDirectories: {settings.get('permissions.additionalDirectories', [])}")
    print("  Edit permissions.allow/ask/deny in settings.json, e.g. \"Bash(git status*)\", \"Edit(src/**)\".\n")


@command("/context")
def cmd_context(args, s):
    settings = _ensure_session_settings(s)
    budget = CONTEXT_BUDGET_CHARS
    if settings is not None:
        configured = settings.get("context.maxContextChars")
        if isinstance(configured, int) and configured > 0:
            budget = configured
    hist_chars = sum(len(m.get("content", "")) for m in s.history)
    messages, dropped = build_messages(s, "")
    sent_chars = sum(len(m.get("content", "")) for m in messages)
    percent = int(100 * min(sent_chars, budget) / budget) if budget else 0
    rows = [
        ("History", f"{len(s.history)} messages ({hist_chars:,} chars)"),
        ("Sent per request", f"{min(sent_chars, budget):,} / {budget:,} chars ({percent}%)"),
        ("Left out", f"{dropped} message(s)"),
        ("System prompt", _truncate(effective_system_prompt(s) or "(none)", 60)),
        ("Memory files", ", ".join(label for label, _c in (s.context_files or [])) or "(none)"),
        ("Tools", f"{len(_tool_definitions(s))} available"),
        ("MCP servers", ", ".join(s.mcp_clients.keys()) or "(none)"),
        ("Approval mode", getattr(s, "approval_mode", "default")),
        ("Reasoning effort", _resolve_effort(s) or "unset"),
        ("Tasks", f"{sum(1 for t in (getattr(s, 'tasks', []) or []) if t.get('status') == 'done')}/"
                  f"{len(getattr(s, 'tasks', []) or [])} done"),
    ]
    print_panel("Context", rows)
    print("  Tip: /compress frees budget; /cost shows spend; /doctor checks setup.\n")


@command("/init")
def cmd_init(args, s):
    target = Path(os.getcwd()) / "CLI_CODER.md"
    if target.is_file() and not args.strip().lower().startswith("force"):
        print("  CLI_CODER.md already exists. /init force overwrites it.\n")
        return
    # Gather quick facts without spending a model call's worth of output.
    facts = []
    for name in ("README.md", "pyproject.toml", "package.json", "requirements.txt", "Makefile"):
        p = Path(os.getcwd()) / name
        if p.is_file():
            try:
                facts.append(f"--- {name} ---\n{p.read_text(encoding='utf-8', errors='ignore')[:2000]}")
            except OSError:
                pass
    prompt = (
        "Write a concise CLI_CODER.md for this project: build/test commands, conventions, "
        "architecture notes, gotchas. Markdown only, no preamble.\n\n" + "\n\n".join(facts)
    )
    # Capture the reply by chatting into a scratch session, then write the file.
    scratch = Session(model=s.model)
    scratch.settings = s.settings
    scratch.output_format = "text"
    # Reuse s's history context read-only.
    scratch.history = list(s.history)
    if chat(prompt, scratch) and scratch.last_reply:
        try:
            target.write_text(scratch.last_reply.strip() + "\n", encoding="utf-8")
            # Reload context so the new file applies immediately.
            s.context_files = ext.load_context_files(Path(os.getcwd()), s.user_home, _ensure_session_settings(s))
            print(f"  Created {target}\n")
            return
        except OSError as exc:
            print(f"  [Error] {exc}\n")
            return
    print("  [Error] /init could not generate CLI_CODER.md.\n")


@command("/summary")
def cmd_summary(args, s):
    path_arg = args.strip()
    scratch = Session(model=s.model)
    scratch.settings = s.settings
    scratch.history = list(s.history)
    prompt = "Summarize this conversation and project state in a short markdown document. "
    if not s.history:
        prompt = "Summarize this project from the file listing below.\n\n" + "\n".join(sorted(os.listdir(os.getcwd()))[:50])
    if chat(prompt, scratch) and scratch.last_reply:
        dest = Path(path_arg) if path_arg else Path(os.getcwd()) / ".cli-coder" / "PROJECT_SUMMARY.md"
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(scratch.last_reply.strip() + "\n", encoding="utf-8")
            print(f"  Summary saved to: {dest}\n")
        except OSError as exc:
            print(f"  [Error] {exc}\n")
    else:
        print("  [Error] Could not generate a summary.\n")


@command("/compress", "/summarize")
def cmd_compress(args, s):
    if not s.history:
        print("  Nothing to compress.\n")
        return
    body = "\n\n".join(f"{m['role']}: {m.get('content', '')[:2000]}" for m in s.history[-12:])
    scratch = Session(model=s.model)
    scratch.settings = s.settings
    prompt = "Compress the following transcript into a concise summary that preserves every decision, fact and pending task. Keep it under 400 words.\n\n" + body
    if chat(prompt, scratch) and scratch.last_reply:
        s.history = [
            {"role": "user", "content": "[Compressed earlier conversation]"},
            {"role": "assistant", "content": scratch.last_reply},
        ]
        print("  Conversation compressed.\n")
    else:
        print("  [Error] Compression failed; history unchanged.\n")


@command("/compress-fast")
def cmd_compress_fast(args, s):
    before = len(s.history)
    kept = []
    for msg in s.history:
        content = msg.get("content", "")
        if len(content) > 2000:
            content = content[:2000] + "\n…[truncated]"
        kept.append({"role": msg.get("role", "user"), "content": content})
    s.history = kept
    print(f"  Fast-compressed: {before} message(s), long outputs truncated.\n")


@command("/export")
def cmd_export(args, s):
    fmt = (args.strip().lower() or "md")
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    names = {"md": f"chat_{ts}.md", "json": f"chat_{ts}.json", "jsonl": f"chat_{ts}.jsonl"}
    if fmt not in names:
        print("  Usage: /export [md|json|jsonl]\n")
        return
    path = Path(os.getcwd()) / names[fmt]
    try:
        if fmt == "md":
            lines = [f"# CLI CODER Chat — {ts}\n", f"**Model:** {s.model}\n"]
            if s.system_prompt:
                lines.append(f"**System:** {s.system_prompt}\n")
            lines.append("---\n")
            for msg in s.history:
                role = "**You**" if msg.get("role") == "user" else "**AI**"
                lines.append(f"{role}:\n\n{msg.get('content', '')}\n\n---\n")
            path.write_text("".join(lines), encoding="utf-8")
        elif fmt == "json":
            path.write_text(json.dumps({"model": s.model, "messages": s.history,
                                        "usage": vars(s.usage)}, indent=2), encoding="utf-8")
        else:
            rows = [{"role": m.get("role"), "content": m.get("content")} for m in s.history]
            path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"  [Error] {exc}\n")
        return
    print(f"  Exported to: {path.name}\n")


@command("/rename", "/tag")
def cmd_rename(args, s):
    name = args.strip()
    if not name:
        print(f"  Session name: {s.name or '(untitled)'}; title: {s.title or '(untitled)'}\n")
        return
    s.name = name
    s.title = name
    # Persist under the new name immediately (save_session_now writes the
    # header with name/title), so /resume shows it right away.
    save_session_now(s)
    print(f"  Session renamed to: {name}\n")


@command("/resume", "/continue")
def cmd_resume(args, s):
    target = args.strip()
    sessions = ext.list_sessions(s.user_home, os.getcwd())
    if not target:
        if not sessions:
            print("  No saved sessions for this project. Conversations save automatically.\n")
            return
        print("  Saved sessions (newest first):")
        for index, item in enumerate(sessions[:10], start=1):
            label = item.get("title") or item.get("name") or "(untitled)"
            when = datetime.datetime.fromtimestamp(item["updated"]).strftime("%Y-%m-%d %H:%M") if item.get("updated") else "?"
            print(f"   {index:>2}. {item['id']:<12} {when}  {label}  ({item.get('messages', 0)} msgs, {item.get('model', '')})")
        # Claude-style numbered pickup on a terminal; pipes just get the list.
        if sys.stdin.isatty() and sys.stdout.isatty():
            try:
                choice = input("  Resume which number? (Enter to cancel): ").strip()
            except (KeyboardInterrupt, EOFError):
                print("\n  Resume cancelled.\n")
                return
            if choice.isdigit() and 1 <= int(choice) <= min(10, len(sessions)):
                target = sessions[int(choice) - 1]["id"]
            elif choice:
                target = choice
            else:
                print("  Resume cancelled.\n")
                return
        else:
            print("  Resume one with /resume <id> or /resume <number>.\n")
            return
    elif target.isdigit():
        number = int(target)
        if 1 <= number <= len(sessions):
            target = sessions[number - 1]["id"]
        else:
            print(f"  No session #{number}.\n")
            return
    loaded = ext.load_session(target, s.user_home, os.getcwd())
    if loaded is None:
        print(f"  No session found matching: {target}\n")
        return
    header = loaded.get("header") or {}
    s.session_id = header.get("id") or s.session_id
    s.name = header.get("name") or s.name
    s.title = header.get("title") or s.title
    if header.get("system_prompt"):
        s.system_prompt = header["system_prompt"]
    s.history = list(loaded.get("messages") or [])
    s.last_prompt = None
    s.last_reply = None
    print(f"  Resumed session {s.session_id} ({len(s.history)} messages).\n")


@command("/delete")
def cmd_delete(args, s):
    target = args.strip()
    if not target:
        print("  Usage: /delete <session-id>\n")
        return
    if ext.delete_session(target, s.user_home, os.getcwd()):
        print(f"  Deleted session: {target}\n")
    else:
        print(f"  Could not delete session: {target}\n")


@command("/branch")
def cmd_branch(args, s):
    new_id = uuid.uuid4().hex[:8]
    fork = Session(model=s.model)
    fork.session_id = new_id
    fork.name = (args.strip() or f"{s.name or 'branch'} (branch)")
    fork.title = fork.name
    fork.system_prompt = s.system_prompt
    fork.history = [dict(m) for m in s.history]
    fork.usage = Usage(prompt_tokens=s.usage.prompt_tokens,
                       completion_tokens=s.usage.completion_tokens, cost=s.usage.cost)
    fork.settings = s.settings
    fork.approval_mode = s.approval_mode
    fork.output_style = s.output_style
    fork.theme_name = s.theme_name
    fork.vim_mode = s.vim_mode
    fork.context_files = list(s.context_files or [])
    fork.cwd = os.getcwd()
    save_session_now(fork)
    print(f"  Branched to new session {new_id}: {fork.name} ({len(fork.history)} messages)\n")


@command("/fork")
def cmd_fork(args, s):
    if not args.strip():
        print("  Usage: /fork <directive>\n")
        return
    run_subagent(s, "general-purpose", args.strip())


@command("/rewind", "/rollback")
def cmd_rewind(args, s):
    if not args.strip():
        if not s.history:
            print("  Nothing to rewind.\n")
            return
        # Rewind one exchange by default.
        n = 2
        if len(s.history) >= n:
            del s.history[-n:]
            s.last_prompt = None
            s.last_reply = None
            print("  Rewound one turn.\n")
        else:
            s.history.clear()
            print("  Rewound to the start.\n")
        return
    # /rewind <N>: rewind N user turns (each turn = user+assistant pair).
    try:
        turns_n = int(args.strip())
    except ValueError:
        print("  Usage: /rewind [N]\n")
        return
    removed = 0
    kept = list(s.history)
    while kept and removed < turns_n:
        # Drop trailing assistant then user message.
        if kept and kept[-1].get("role") == "assistant":
            kept.pop()
        if kept and kept[-1].get("role") == "user":
            kept.pop()
            removed += 1
        else:
            break
    s.history = kept
    s.last_prompt = None
    s.last_reply = None
    print(f"  Rewound {removed} turn(s).\n")


@command("/restore")
def cmd_restore(args, s):
    cid = args.strip()
    if not cid:
        if not s.checkpoints:
            print("  No checkpoints this session. Checkpoints are created automatically before edits.")
            print("  List on-disk ones in .cli-coder/checkpoints/\n")
            return
        print("  Checkpoints:")
        for cp in s.checkpoints:
            print(f"    {cp['id']:<10} {cp.get('created', '')}  {cp.get('label', '')}  ({len(cp.get('files', []))} files)")
        print("  Restore one with /restore <id>.\n")
        return
    if restore_checkpoint(s, cid):
        print()
    else:
        print(f"  Checkpoint not found: {cid}\n")


@command("/diff")
def cmd_diff(args, s):
    mode = args.strip().lower()
    try:
        if mode in ("staged", "--staged", "--cached"):
            argv = ["git", "diff", "--cached", "--stat"]
        elif mode in ("full", "--full", ""):
            argv = ["git", "diff", "HEAD", "--stat"]
        else:
            argv = ["git", "diff", "HEAD", "--stat"]
        result = subprocess.run(argv, capture_output=True, text=True, timeout=30, cwd=os.getcwd())
        out = (result.stdout or "").strip()
    except (OSError, subprocess.TimeoutExpired):
        out = ""
    if out:
        print(out + "\n")
    else:
        print("  No git changes (or not a git repository).\n")
    if mode in ("full", "--full"):
        return
    # Claude-style detail: file-by-file +/- counts under the stat summary.
    try:
        result = subprocess.run(["git", "diff", "HEAD", "--numstat"], capture_output=True,
                                text=True, timeout=30, cwd=os.getcwd())
        lines = [ln for ln in (result.stdout or "").splitlines() if ln.strip()]
    except (OSError, subprocess.TimeoutExpired):
        lines = []
    if lines:
        print("  Detail (+/- per file):")
        for line in lines[:25]:
            parts = line.split("\t")
            if len(parts) >= 3:
                print(f"    +{parts[0]} -{parts[1]}  {parts[2]}")
            else:
                print(f"    {line}")
        print()


@command("/cd", "/directory")
def cmd_cd(args, s):
    low = args.strip().lower()
    if low.startswith("add"):
        settings = _ensure_session_settings(s)
        dirs = [d.strip() for d in low[3:].strip().lstrip(":").split(",") if d.strip()]
        if settings is not None and dirs:
            current = list(settings.get("permissions.additionalDirectories", []) or [])
            for d in dirs:
                if d not in current:
                    current.append(d)
            settings.set("permissions.additionalDirectories", current)
            try:
                settings.save(scope="project")
            except OSError:
                pass
        print(f"  Additional directories: {settings.get('permissions.additionalDirectories', []) if settings else dirs}\n")
        return
    if low in ("show", ""):
        settings = _ensure_session_settings(s)
        extra = settings.get("permissions.additionalDirectories", []) if settings else []
        print(f"  Working directory: {os.getcwd()}")
        print(f"  Additional directories: {extra}\n")
        if not args:
            return
        return
    target = args.strip()
    expanded = os.path.expanduser(target)
    if os.path.isdir(expanded):
        os.chdir(expanded)
        s.cwd = os.getcwd()
        print(f"  Changed to: {os.getcwd()}\n")
    else:
        print(f"  [Error] Not a valid directory: {args}\n")


@command("/editor")
def cmd_editor(args, s):
    settings = _ensure_session_settings(s)
    editor = (settings.get("general.preferredEditor", "") if settings else "") or os.environ.get("EDITOR", "")
    path_arg = args.strip()
    if not path_arg:
        print(f"  Preferred editor: {editor or '(not set — set general.preferredEditor or $EDITOR)'}\n")
        choice = input("  File to open (blank to cancel): ").strip()
        if not choice:
            return
        path_arg = choice
    path = Path(os.path.expanduser(path_arg))
    if ext.open_editor(settings, path):
        print(f"  Opened {path} in {editor or 'your editor'}.\n")
    else:
        print("  [Error] No editor configured. Set general.preferredEditor or $EDITOR.\n")


@command("/statusline")
def cmd_statusline(args, s):
    settings = _ensure_session_settings(s)
    text = args.strip()
    low = text.lower()
    if low:
        if low in ("off", "hide", "false", "none", "disable"):
            if settings is not None:
                settings.set("ui.showStatusLine", False)
                try:
                    settings.save(scope="user")
                except OSError:
                    pass
            print("  Status line hidden (/statusline on to show).\n")
            return
        if low in ("on", "show", "true", "enable"):
            if settings is not None:
                settings.set("ui.showStatusLine", True)
                try:
                    settings.save(scope="user")
                except OSError:
                    pass
            print("  Status line shown.\n")
            return
        if low in ext.STATUS_LINE_PRESETS:
            if settings is not None:
                settings.set("ui.statusLinePreset", low)
                settings.set("ui.statusLine", "")
                try:
                    settings.save(scope="user")
                except OSError:
                    pass
            print(f"  Status line preset: {low}\n")
            return
        if settings is not None:
            settings.set("ui.statusLine", text)
            try:
                settings.save(scope="user")
            except OSError:
                pass
        print(f"  Status line set: {text}\n")
        return
    if settings is not None:
        print(f"  Status line: {ext.status_line_text(s, settings)}")
        print(f"  Preset: {settings.get('ui.statusLinePreset', 'default')} · "
              f"Visible: {settings.get('ui.showStatusLine', True)}")
        print("  Presets: " + " | ".join(ext.STATUS_LINE_PRESETS) + " · custom template with {model} {mode} {tokens} {cost} {cwd} {messages}\n")
    else:
        print(f"  Status line: {ext.status_line_text(s, None)}\n")


@command("/terminal-setup")
def cmd_terminal_setup(args, s):
    print("  Multiline input is always available in CLI CODER:")
    print("    Enter        submit")
    print("    Alt+Enter    newline (Windows Terminal / iTerm2)")
    print("    Ctrl+J       newline (every terminal)")
    print("    Ctrl+R       reverse history search")
    print("    Up/Down      history navigation")
    print("    Tab          complete /<command> or @file\n")


@command("/exit", "/quit")
def cmd_exit(args, s):
    s.stopped = True
    save_session_now(s)
    print("Goodbye!")


# ─── Sub-agents ───────────────────────────────────────────────

def run_subagent(s: Session, agent_name: str, task: str) -> bool:
    """Run a sub-agent definition as a one-shot chat with its own system prompt."""
    agents = getattr(s, "agents", {}) or {}
    agent = agents.get(agent_name)
    if agent is None:
        # Case-insensitive fallback (e.g. /fork explore).
        for key, value in agents.items():
            if key.lower() == agent_name.lower():
                agent = value
                break
    if agent is None:
        print(f"  Unknown agent: {agent_name}\n")
        return False
    sub = Session(model=getattr(agent, "model", None) or s.model)
    sub.system_prompt = agent.body
    sub.settings = s.settings
    sub.approval_mode = "plan" if agent_name.lower() in ("explore", "plan") else s.approval_mode
    sub.context_files = list(s.context_files or [])
    sub.history = [dict(m) for m in s.history]
    prompt = f"Task (from agent @{agent.name}):\n{task}"
    # Read-only agents must not edit: enforce plan mode for Explore/Plan.
    if agent_name.lower() in ("explore", "plan"):
        sub.approval_mode = "plan"
    ok = chat(prompt, sub)
    if ok and sub.last_reply:
        s.history.append({"role": "user", "content": f"[Sub-agent @{agent.name}: {task}]"})
        s.history.append({"role": "assistant", "content": sub.last_reply})
    return ok


def bootstrap_session(s: Session, *, interactive: bool = True, cli_overrides: dict | None = None) -> Session:
    """Load settings, memory/context files, skills, commands, agents, hooks,
    themes and MCP servers onto a fresh session. Best-effort: any failure
    leaves the session usable with defaults."""
    settings = _load_startup_settings(cli_overrides) if cli_overrides else get_settings()
    s.settings = settings
    ws = Path(os.getcwd())
    try:
        s.context_files = ext.load_context_files(ws, s.user_home, settings)
    except Exception:
        s.context_files = []
    try:
        s.skills = ext.discover_skills(s.user_home, ws)
    except Exception:
        s.skills = {}
    try:
        s.custom_commands = ext.discover_commands(s.user_home, ws)
    except Exception:
        s.custom_commands = {}
    try:
        s.agents = ext.discover_agents(s.user_home, ws)
    except Exception:
        s.agents = {}
    try:
        s.hooks = ext.load_hooks(s.user_home, ws)
    except Exception:
        s.hooks = {}
    if settings is not None:
        try:
            mode = settings.get("tools.approvalMode", "default")
            if isinstance(mode, str) and mode in perms.APPROVAL_MODES:
                s.approval_mode = mode
            style = settings.get("general.outputStyle", "default")
            if isinstance(style, str) and style:
                s.output_style = style
            theme_name = settings.get("ui.theme", "default") or "default"
            s.vim_mode = bool(settings.get("general.vimMode", False))
            _apply_theme(s, str(theme_name))
        except Exception:
            pass
    if interactive and settings is not None:
        try:
            s.mcp_clients = ext.connect_mcp_servers(settings)
        except Exception:
            s.mcp_clients = {}
        if s.mcp_clients:
            s.tools_enabled = True
    return s


# ─── Main loop ────────────────────────────────────────────────

def _command_completions(s: Session):
    from prompt_toolkit.completion import WordCompleter

    names = list(COMMANDS.keys())
    for custom in (getattr(s, "custom_commands", {}) or {}):
        names.append(f"/{custom}")
    for skill_name in (getattr(s, "skills", {}) or {}):
        names.append(f"/{skill_name}")
    return WordCompleter(sorted(set(names)), ignore_case=True)


def _file_completions():
    from prompt_toolkit.completion import PathCompleter

    return PathCompleter(expanduser=True, min_path_len=1)


def _make_prompt_session(s: Session):
    """Interactive prompt: history file, slash/@ completion, multiline, vim."""
    from prompt_toolkit import PromptSession
    from prompt_toolkit.history import FileHistory
    from prompt_toolkit.key_binding import KeyBindings

    history_path = s.user_home / "history"
    try:
        history_path.parent.mkdir(parents=True, exist_ok=True)
        history = FileHistory(str(history_path))
    except OSError:
        history = None

    kb = KeyBindings()

    @kb.add("escape", "enter")
    def _alt_enter(event):
        event.current_buffer.insert_text("\n")

    @kb.add("c-j")
    def _ctrl_j(event):
        event.current_buffer.insert_text("\n")

    def _completer(document, complete_event):
        text = document.text_before_cursor
        if text.startswith("/"):
            yield from _command_completions(s).get_completions(document, complete_event)
        elif "@" in text:
            yield from _file_completions().get_completions(document, complete_event)

    session_kwargs = {
        "completer": _completer,
        "complete_while_typing": True,
        "multiline": True,
        "key_bindings": kb,
        "enable_history_search": True,
        "vim_mode": bool(getattr(s, "vim_mode", False)),
    }
    if history is not None:
        session_kwargs["history"] = history
    return PromptSession(**session_kwargs)


def _print_status_line(s: Session) -> None:
    settings = _session_settings(s)
    if settings is not None and not settings.get("ui.showStatusLine", True):
        return
    try:
        line = ext.status_line_text(s, settings)
    except Exception:
        line = ""
    if line:
        print(f"  [{line}]")


def repl(s: Session):
    prompt_session = None
    use_prompt_toolkit = sys.stdin.isatty() and sys.stdout.isatty()
    if use_prompt_toolkit:
        try:
            prompt_session = _make_prompt_session(s)
        except Exception:
            prompt_session = None
    while True:
        try:
            if prompt_session is not None:
                user_input = prompt_session.prompt("You > ")
            else:
                user_input = input("You > ")
        except (KeyboardInterrupt, EOFError):
            print("\nGoodbye!")
            return
        user_input = (user_input or "").strip()

        if not user_input:
            continue
        if user_input.lower() in ("exit", "quit"):
            print("Goodbye!")
            return

        try:
            if user_input.startswith("!"):
                # Shell one-off: !cmd runs it and feeds output to the chat.
                shell_cmd = user_input[1:].strip()
                if shell_cmd:
                    handle_command(f"/run {shell_cmd}", s)
                continue
            if user_input.startswith("/"):
                handle_command(user_input, s)
                if getattr(s, "stopped", False):
                    return
            elif user_input.startswith("@"):
                # @agent <task> (or @general-purpose). @file mentions inside a
                # normal message are handled by chat()/expand_at_mentions.
                rest = user_input[1:].strip()
                parts = rest.split(maxsplit=1)
                agent_name = parts[0] if parts else ""
                task = parts[1] if len(parts) > 1 else ""
                agents = getattr(s, "agents", {}) or {}
                if task and (agent_name in agents or agent_name.lower() in {a.lower() for a in agents}):
                    run_subagent(s, agent_name, task)
                else:
                    chat(user_input, s)
            elif user_input.lower().startswith("think:") or user_input.lower().startswith("think "):
                task = user_input[6:].strip() if user_input.lower().startswith("think:") else user_input[6:].strip()
                cmd_think(task, s)
            else:
                chat(user_input, s)
        except KeyboardInterrupt:
            print("\n  [Interrupted]\n")
        finally:
            if prompt_session is not None:
                _print_status_line(s)


def _use_utf8_output():
    """Box-drawing and Markdown characters crash cp1252 when output is piped or redirected on Windows."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def _duration_seconds(value) -> int:
    """Parse '90', '30s', '5m', '1h', '1.5h' into seconds."""
    text = str(value).strip().lower()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smh])?", text)
    if not m:
        raise argparse.ArgumentTypeError(
            f"invalid duration {value!r} (use e.g. 30s, 5m, 1h)")
    number = float(m.group(1))
    unit = m.group(2) or "s"
    multiplier = {"s": 1, "m": 60, "h": 3600}[unit]
    return int(number * multiplier)


APPROVAL_CHOICES = ("plan", "default", "auto-edit", "auto", "yolo")


def main(argv=None) -> int:
    _use_utf8_output()
    parser = argparse.ArgumentParser(
        prog="main.py",
        description="CLI CODER: terminal AI assistant. Run with no arguments to start the chat.",
    )
    parser.add_argument("prompt", nargs="*", help="ask one question, print the answer and exit")
    parser.add_argument("--version", action="version", version=f"CLI CODER {__version__}")
    parser.add_argument("-p", "--prompt", dest="prompt_flag", default=None,
                        help="headless: run this prompt once and exit (same as a positional prompt)")
    parser.add_argument("-m", "--model", dest="model", default=None,
                        help="model to use for this run (overrides settings and .env)")
    parser.add_argument("--system-prompt", dest="system_prompt", default=None,
                        help="override the system prompt for this run")
    parser.add_argument("--append-system-prompt", dest="append_system_prompt", default=None,
                        help="append instructions to the system prompt for this run")
    parser.add_argument("--output-style", dest="output_style", default=None,
                        help="output style for this run: Concise, Proactive, Explanatory, Learning, a custom style name, or default")
    parser.add_argument("--output-format", "-o", dest="output_format", default=None,
                        choices=["text", "json", "stream-json"],
                        help="headless output format (text, json, stream-json)")
    parser.add_argument("--input-format", dest="input_format", default="text",
                        choices=["text"], help="headless input format (text only)")
    parser.add_argument("--include-partial-messages", dest="include_partial", action="store_true",
                        help="with stream-json, include partial message deltas")
    parser.add_argument("--approval-mode", dest="approval_mode", default=None,
                        choices=list(APPROVAL_CHOICES),
                        help="approval mode: plan, default, auto-edit, auto, yolo")
    parser.add_argument("-y", "--yolo", dest="yolo", action="store_true",
                        help="auto-approve everything (yolo mode)")
    parser.add_argument("--theme", dest="theme", default=None,
                        help="UI theme name (default, dark, light, mono, solarized, or a custom theme)")
    parser.add_argument("--vim", dest="vim", action="store_true",
                        help="enable vim keybindings in the prompt")
    parser.add_argument("--continue", dest="continue_", action="store_true",
                        help="resume the most recent session for this project")
    parser.add_argument("--resume", dest="resume", nargs="?", const="", default=None,
                        help="resume a session by id (or list sessions)")
    parser.add_argument("--max-session-turns", dest="max_session_turns", type=int, default=None,
                        help="cap the number of turns in this run")
    parser.add_argument("--max-wall-time", dest="max_wall_time", type=_duration_seconds, default=None,
                        help="wall-clock budget: 90, 30s, 5m, 1.5h")
    parser.add_argument("--include-directories", dest="include_directories", default=None,
                        help="comma-separated additional directories to include")
    parser.add_argument("--safe-mode", dest="safe_mode", action="store_true",
                        help="disable customizations (memory files, skills, hooks, MCP, settings) for troubleshooting")
    parser.add_argument("--bare", dest="bare", action="store_true",
                        help="minimal mode: no memory files, skills, hooks or MCP servers")
    parser.add_argument("--debug", "-d", dest="debug", action="store_true",
                        help="enable debug output")
    parser.add_argument("--effort", dest="effort", default=None,
                        choices=("low", "medium", "high", "xhigh", "max", "auto"),
                        help="reasoning effort for this run (auto = scale per model size)")
    parser.add_argument("--think", dest="think", action="store_true",
                        help="think before answering (structured reasoning pass)")
    parser.add_argument("--no-think", dest="no_think", action="store_true",
                        help="disable think-before-answer for this run")
    parser.add_argument("--allowed-tools", dest="allowed_tools", default=None,
                        help="comma-separated tool names to allow without approval")
    args = parser.parse_args(argv)

    cli_overrides: dict = {}
    if args.model:
        cli_overrides.setdefault("model", {})["name"] = args.model
    if args.approval_mode:
        cli_overrides.setdefault("tools", {})["approvalMode"] = args.approval_mode
    if args.yolo:
        cli_overrides.setdefault("tools", {})["approvalMode"] = "yolo"
    if args.theme:
        cli_overrides.setdefault("ui", {})["theme"] = args.theme
    if args.effort and args.effort != "auto":
        cli_overrides.setdefault("reasoning", {})["effort"] = args.effort
    if args.think:
        cli_overrides.setdefault("reasoning", {})["thinkBeforeAnswer"] = True
    if args.no_think:
        cli_overrides.setdefault("reasoning", {})["thinkBeforeAnswer"] = False
    if args.output_format:
        cli_overrides.setdefault("output", {})["format"] = args.output_format
    if args.include_directories:
        dirs = [d.strip() for d in args.include_directories.split(",") if d.strip()]
        cli_overrides.setdefault("permissions", {})["additionalDirectories"] = dirs
    if args.safe_mode or args.bare:
        cli_overrides["safeMode"] = True

    prompt_text = args.prompt_flag
    if prompt_text is None and args.prompt:
        prompt_text = " ".join(args.prompt)
    headless = prompt_text is not None

    banner_ok = not headless
    if banner_ok:
        os.system("cls" if os.name == "nt" else "clear")
        print(BANNER)

    try:
        model = ensure_setup()
    except (KeyboardInterrupt, EOFError):
        print("\n  Setup cancelled.")
        return 1
    if args.model:
        model = args.model

    s = Session(model=model)
    s.output_format = args.output_format or "text"

    minimal = args.safe_mode or args.bare or bool(cli_overrides.get("safeMode"))
    if minimal:
        # --safe-mode / --bare: no memory files, skills, hooks, MCP or settings.
        s.context_files = []
        s.skills = {}
        s.custom_commands = {}
        s.agents = dict(ext.BUILTIN_AGENTS)
        s.hooks = {}
        s.settings = None
        legacy_budget = _env_int("CLI_CODER_CONTEXT_CHARS", 120_000)
        if legacy_budget != CONTEXT_BUDGET_CHARS:
            globals()["CONTEXT_BUDGET_CHARS"] = legacy_budget
    else:
        bootstrap_session(s, interactive=not headless, cli_overrides=cli_overrides or None)
        if args.model:
            s.model = args.model
        elif s.settings is not None and s.settings.get("model.name"):
            s.model = str(s.settings.get("model.name"))

    if args.system_prompt:
        s.system_prompt = args.system_prompt
    if args.append_system_prompt:
        s.system_prompt = ((s.system_prompt + "\n\n") if s.system_prompt else "") + args.append_system_prompt
    if args.output_style:
        s.output_style = args.output_style
    if args.approval_mode:
        s.approval_mode = args.approval_mode
    if args.yolo:
        s.approval_mode = "yolo"
        s.tools_enabled = True
    if args.vim:
        s.vim_mode = True
    if args.effort:
        s.effort = None if args.effort == "auto" else args.effort
    if args.think:
        s.think_before_answer = True
    if args.no_think:
        s.think_before_answer = False
    if args.theme:
        _apply_theme(s, args.theme)
    if args.allowed_tools:
        names = [t.strip() for t in args.allowed_tools.split(",") if t.strip()]
        settings = _session_settings(s)
        if settings is not None:
            existing = list(settings.get("permissions.allow", []) or [])
            settings.set("permissions.allow", existing + names)

    # Wall-clock budget (headless runs at least).
    deadline = None
    if args.max_wall_time:
        deadline = time.monotonic() + args.max_wall_time
        s._wall_deadline = deadline

    # Resume/continue.
    if args.continue_ or args.resume is not None:
        target = (args.resume or "").strip()
        if args.continue_ and not target:
            sessions = ext.list_sessions(s.user_home, os.getcwd())
            target = sessions[0]["id"] if sessions else ""
        if target:
            loaded = ext.load_session(target, s.user_home, os.getcwd())
            if loaded is not None:
                header = loaded.get("header") or {}
                s.session_id = header.get("id") or s.session_id
                s.name = header.get("name") or s.name
                s.title = header.get("title") or s.title
                if header.get("system_prompt"):
                    s.system_prompt = header["system_prompt"]
                s.history = list(loaded.get("messages") or [])
                s.turns = len([m for m in s.history if m.get("role") == "user"])
            elif args.resume is not None and not args.continue_:
                sessions = ext.list_sessions(s.user_home, os.getcwd())
                print("  Saved sessions (newest first):")
                for item in sessions[:10]:
                    label = item.get("title") or item.get("name") or "(untitled)"
                    print(f"    {item['id']:<12} {label}")
                if headless:
                    return 0
        elif args.resume is not None and not headless:
            sessions = ext.list_sessions(s.user_home, os.getcwd())
            print("  Saved sessions (newest first):")
            for item in sessions[:10]:
                label = item.get("title") or item.get("name") or "(untitled)"
                print(f"    {item['id']:<12} {label}")

    if prompt_text is not None:
        # Headless one-shot. Turn/wall budgets are enforced best-effort.
        if deadline is not None and time.monotonic() > deadline:
            print("  [Error] Wall-clock budget exceeded before starting.", file=sys.stderr)
            return 1
        try:
            ok = chat(prompt_text, s)
        finally:
            save_session_now(s)
            _close_mcp(s)
        return 0 if ok else 1

    print(f"  Model : {s.model}")
    print(f"  CWD   : {os.getcwd()}\n")
    try:
        cmd_help("", s)
    except Exception:
        pass
    try:
        repl(s)
    finally:
        save_session_now(s)
        _close_mcp(s)
    return 0


def _close_mcp(s: Session) -> None:
    for client in (getattr(s, "mcp_clients", {}) or {}).values():
        try:
            client.close()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
