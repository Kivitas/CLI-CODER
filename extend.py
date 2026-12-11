"""Extensibility for CLI CODER: skills, custom commands, agents, hooks,
extensions, MCP servers, memory files, and input prefixes.

Everything lives under the CLI CODER home (``~/.cli-coder`` by default, or
``$CLI_CODER_HOME``) and workspace ``.cli-coder/`` directories:

  ~/.cli-coder/                       user scope
  .cli-coder/                         workspace (project) scope, wins on ties
    settings.json                     layered settings (see settings.py)
    skills/<name>/SKILL.md            Agent Skills (frontmatter + instructions)
    agents/<name>.md                  sub-agent definitions
    commands/<name>.md                custom slash commands (prompt templates)
    hooks.json                        lifecycle hooks
    extensions/                       installed extensions (<name>/extension.json)
    themes/                           theme JSON files
    checkpoints/                      file snapshots for /restore
    sessions/                         saved sessions (JSONL)
    CLI_CODER.local.md                private project instructions (gitignore it)
    personal/CLI_CODER.md             personal (user) instructions
    team-memory/                      opt-in shared memory
  CLI_CODER.md  (project root)        shared project instructions
  AGENTS.md     (project root)        also read, shared with other tools
  .cli-coderignore                    glob patterns excluded from @file and scans
"""
import fnmatch
import glob
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path


__all__ = [
    "load_context_files",
    "expand_at_mentions",
    "load_ignore_patterns",
    "is_ignored",
    "discover_skills",
    "discover_commands",
    "discover_agents",
    "find_skill",
    "get_skill_prompt",
    "load_hooks",
    "run_hook",
    "HOOK_EVENTS",
    "installed_extensions",
    "MCPClient",
    "save_session",
    "list_sessions",
    "load_session",
    "delete_session",
    "status_line_text",
    "STATUS_LINE_ITEMS",
    "STATUS_LINE_PRESETS",
    "status_segments",
    "render_status_template",
    "open_editor",
    "shlex_split_args",
]


# ─── Simple YAML-ish frontmatter ──────────────────────────────

def _parse_frontmatter(text: str) -> tuple[dict, str]:
    """Split a leading ```---``` frontmatter block into (dict, body)."""
    if not text.startswith("---"):
        return {}, text
    lines = text.splitlines()
    end = None
    for i, line in enumerate(lines[1:], start=1):
        if line.strip() in ("---", "..."):
            end = i
            break
    if end is None:
        return {}, text
    data = {}
    for line in lines[1:end]:
        if ":" in line and not line.startswith((" ", "\t")):
            key, _, value = line.partition(":")
            data[key.strip()] = value.strip().strip('"').strip("'")
    body = "\n".join(lines[end + 1:])
    return data, body


def _read_md(path: Path) -> tuple[dict, str] | None:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return _parse_frontmatter(text)


# ─── Memory / context files ───────────────────────────────────

def _team_memory_enabled(settings) -> bool:
    return bool(settings.get("memory.enableTeamMemory", False)) if settings else False


def load_context_files(workspace: Path, user_home: Path, settings=None) -> list[tuple[str, str]]:
    """Load instruction files in read order. Returns [(label, content), ...].

    Order: user personal, project root (CLI_CODER.md / AGENTS.md), workspace
    private, workspace shared, team memory index. ``@path`` references inside a
    file are expanded inline (relative to that file, depth-limited).
    """
    files = []
    candidates = [
        ("~/.cli-coder/personal/CLI_CODER.md", user_home / "personal" / "CLI_CODER.md"),
        ("CLI_CODER.md", workspace / "CLI_CODER.md"),
        ("AGENTS.md", workspace / "AGENTS.md"),
        (".cli-coder/CLI_CODER.local.md", workspace / ".cli-coder" / "CLI_CODER.local.md"),
        (".cli-coder/CLI_CODER.md", workspace / ".cli-coder" / "CLI_CODER.md"),
    ]
    for label, path in candidates:
        if path.is_file():
            try:
                content = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            files.append((label, _expand_file_refs(content, path, depth=0)))
    if _team_memory_enabled(settings):
        index = workspace / ".cli-coder" / "team-memory" / "MEMORY.md"
        if index.is_file():
            try:
                content = index.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                content = ""
            if content.strip():
                files.append((".cli-coder/team-memory/MEMORY.md", content))
    return files


_REF_RE = re.compile(r"@([\w./\\-]+)")


def _expand_file_refs(text: str, source: Path, depth: int, _seen=None) -> str:
    if depth > 2:
        return text
    seen = _seen or {source}
    base = source.parent

    def repl(match):
        ref = match.group(1)
        if "/" not in ref and "\\" not in ref and "." not in ref:
            return match.group(0)
        target = (base / ref).resolve()
        if target in seen or not target.is_file():
            return match.group(0)
        try:
            content = target.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return match.group(0)
        return _expand_file_refs(content, target, depth + 1, seen | {target})

    return _REF_RE.sub(repl, text)


def build_context_prompt(files: list[tuple[str, str]]) -> str:
    """Render loaded context files as one system-prompt block."""
    if not files:
        return ""
    parts = []
    for label, content in files:
        body = content.strip()
        if body:
            parts.append(f"# Instructions from {label}:\n{body}")
    return "\n\n".join(parts)


# ─── @file mentions ───────────────────────────────────────────

_MENTION_RE = re.compile(r"(?<![\w])@([\w./\\*?\[\]-]+)")


def expand_at_mentions(text: str, cwd: str, max_chars: int = 50_000) -> tuple[str, list[str]]:
    """Inline @file / @glob contents into *text*. Returns (new_text, loaded_names)."""
    loaded = []

    def repl(match):
        ref = match.group(1)
        if ref == "cwd" or ref == ".":
            cwd_files = sorted(glob.glob(os.path.join(cwd, "*")))[:20]
            return "\n".join(sorted(os.path.basename(p) for p in cwd_files))
        matches = sorted(glob.glob(os.path.join(cwd, ref)))
        matches = [m for m in matches if os.path.isfile(m)]
        if not matches:
            return match.group(0)
        blocks = []
        for path in matches:
            name = os.path.relpath(path, cwd)
            try:
                with open(path, "rb") as fh:
                    if b"\x00" in fh.read(1024):
                        continue
                content = Path(path).read_text(encoding="utf-8", errors="ignore")[:max_chars]
            except OSError:
                continue
            blocks.append(f"[File: {name}]\n```\n{content}\n```")
            loaded.append(name)
        return "\n\n".join(blocks) if blocks else match.group(0)

    return _MENTION_RE.sub(repl, text), loaded


# ─── Ignore filtering (.cli-coderignore + .gitignore) ─────────

def load_ignore_patterns(cwd: str | Path) -> list[str]:
    patterns = []
    for name in (".cli-coderignore", ".gitignore"):
        path = Path(cwd) / name
        if path.is_file():
            try:
                for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                    line = line.strip()
                    if line and not line.startswith("#"):
                        patterns.append(line)
            except OSError:
                pass
    return patterns


def is_ignored(path: str, patterns: list[str], cwd: str | Path = ".") -> bool:
    try:
        rel = os.path.relpath(path, cwd)
    except ValueError:
        rel = path
    rel = rel.replace(os.sep, "/")
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    for pattern in patterns or []:
        pat = pattern.strip().rstrip("/")
        if not pat:
            continue
        if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(rel, pat.lstrip("/")):
            return True
        if any(fnmatch.fnmatch(part, pat) for part in parts):
            return True
        if fnmatch.fnmatch(rel, "*/" + pat) or fnmatch.fnmatch(rel, pat + "/*"):
            return True
    return False


# ─── Skills ───────────────────────────────────────────────────

class Skill:
    def __init__(self, name, description, path, body, extra=None):
        self.name = name
        self.description = description
        self.path = path
        self.body = body
        self.extra = extra or {}

    def __repr__(self):
        return f"Skill({self.name!r})"


def _scan_skill_dirs(dirs) -> list[Skill]:
    skills = []
    for directory in dirs:
        if not directory or not Path(directory).is_dir():
            continue
        for skill_md in sorted(Path(directory).glob("*/SKILL.md")):
            parsed = _read_md(skill_md)
            if not parsed:
                continue
            meta, body = parsed
            name = meta.get("name") or skill_md.parent.name
            skills.append(Skill(name, meta.get("description", ""), skill_md, body, meta))
    return skills


def discover_skills(user_home: Path, workspace: Path) -> dict[str, Skill]:
    """Skills from user then workspace dirs; workspace wins on name clashes."""
    found = {}
    for skill in _scan_skill_dirs([user_home / "skills", workspace / ".cli-coder" / "skills"]):
        found[skill.name] = skill
    return found


def find_skill(name: str, skills: dict[str, Skill]) -> Skill | None:
    if name in skills:
        return skills[name]
    lowered = name.lower()
    for key, skill in skills.items():
        if key.lower() == lowered:
            return skill
    return None


def get_skill_prompt(skill: Skill, args: str = "") -> str:
    prompt = skill.body.strip()
    if args:
        prompt += f"\n\n## Skill arguments\n{args}"
    return prompt


# ─── Custom commands ──────────────────────────────────────────

class CustomCommand:
    def __init__(self, name, description, argument_hint, body, path, allowed_tools=None):
        self.name = name
        self.description = description
        self.argument_hint = argument_hint
        self.body = body
        self.path = path
        self.allowed_tools = allowed_tools

    def render(self, args: str) -> str:
        return self.body.replace("$ARGUMENTS", args)


def _scan_command_files(dirs) -> dict[str, CustomCommand]:
    commands = {}
    for directory in dirs:
        if not directory or not Path(directory).is_dir():
            continue
        for path in sorted(Path(directory).glob("*.md")):
            parsed = _read_md(path)
            if not parsed:
                continue
            meta, body = parsed
            name = path.stem
            commands[name] = CustomCommand(
                name=name,
                description=meta.get("description", ""),
                argument_hint=meta.get("argument-hint", ""),
                body=body.strip(),
                path=path,
                allowed_tools=meta.get("allowed-tools"),
            )
    return commands


def discover_commands(user_home: Path, workspace: Path) -> dict[str, CustomCommand]:
    commands = _scan_command_files([user_home / "commands"])
    commands.update(_scan_command_files([workspace / ".cli-coder" / "commands"]))
    return commands


# ─── Agents ───────────────────────────────────────────────────

class AgentDef:
    def __init__(self, name, description, body, path, tools=None, model=None):
        self.name = name
        self.description = description
        self.body = body
        self.path = path
        self.tools = tools
        self.model = model


BUILTIN_AGENTS = {
    "general-purpose": AgentDef(
        "general-purpose",
        "General-purpose agent for researching complex questions and executing multi-step tasks.",
        "You are a subagent with full tool access. Complete the task autonomously and report back concisely.",
        None,
    ),
    "Explore": AgentDef(
        "Explore",
        "Fast read-only agent for exploring codebases: finding files, reading code, answering questions about structure.",
        "You are a read-only exploration agent. Never modify files. Report findings concisely with file paths.",
        None,
    ),
    "Plan": AgentDef(
        "Plan",
        "Software architect agent for designing implementation plans. Read-only.",
        "You are a planning agent. Analyse the codebase and produce a step-by-step implementation plan. Do not edit files.",
        None,
    ),
}


def discover_agents(user_home: Path, workspace: Path) -> dict[str, AgentDef]:
    agents = dict(BUILTIN_AGENTS)
    for directory in (user_home / "agents", workspace / ".cli-coder" / "agents"):
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.md")):
            parsed = _read_md(path)
            if not parsed:
                continue
            meta, body = parsed
            name = meta.get("name") or path.stem
            agents[name] = AgentDef(
                name=name,
                description=meta.get("description", ""),
                body=body.strip(),
                path=path,
                tools=meta.get("tools"),
                model=meta.get("model"),
            )
    return agents


# ─── Hooks ────────────────────────────────────────────────────

HOOK_EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "Notification",
    "Stop",
    "PreCompact",
)


def load_hooks(user_home: Path, workspace: Path) -> dict[str, list[dict]]:
    """Hooks from user then workspace hooks.json; workspace entries append."""
    hooks = {}
    for path in (user_home / "hooks.json", workspace / ".cli-coder" / "hooks.json"):
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        if isinstance(data, dict):
            for event, entries in data.items():
                if isinstance(entries, list):
                    hooks.setdefault(event, []).extend(entries)
    return hooks


def run_hook(event: str, hooks: dict, payload: dict | None = None, timeout: int = 30) -> bool:
    """Run shell commands registered for *event*. Returns False if any hook
    exits non-zero (used to block PreToolUse / UserPromptSubmit)."""
    ok = True
    for entry in hooks.get(event, []) or []:
        command = entry.get("command") if isinstance(entry, dict) else entry
        if not command:
            continue
        try:
            result = subprocess.run(
                command,
                shell=True,
                input=json.dumps(payload or {}),
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            if result.returncode != 0:
                ok = False
                if result.stderr.strip():
                    print(f"  [hook {event}] {result.stderr.strip()[:300]}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            ok = False
            print(f"  [hook {event}] {exc}")
    return ok


# ─── Extensions ───────────────────────────────────────────────

def installed_extensions(user_home: Path, workspace: Path) -> list[dict]:
    """Extensions are directories under extensions/ with an extension.json."""
    exts = []
    for directory in (user_home / "extensions", workspace / ".cli-coder" / "extensions"):
        if not directory.is_dir():
            continue
        for child in sorted(directory.iterdir()):
            manifest = child / "extension.json"
            if child.is_dir() and manifest.is_file():
                try:
                    data = json.loads(manifest.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    data = {}
                exts.append({
                    "name": data.get("name") or child.name,
                    "version": data.get("version", ""),
                    "description": data.get("description", ""),
                    "path": str(child),
                })
    return exts


def extension_skill_dirs(user_home: Path, workspace: Path) -> tuple[list[Path], list[Path], list[Path]]:
    """(skills_dir, commands_dir, agents_dir) provided by installed extensions."""
    skill_dirs, command_dirs, agent_dirs = [], [], []
    for directory in (user_home / "extensions", workspace / ".cli-coder" / "extensions"):
        if not directory.is_dir():
            continue
        for child in sorted(directory.iterdir()):
            if not child.is_dir():
                continue
            for sub, bucket in (("skills", skill_dirs), ("commands", command_dirs), ("agents", agent_dirs)):
                candidate = child / sub
                if candidate.is_dir():
                    bucket.append(candidate)
    return skill_dirs, command_dirs, agent_dirs


# ─── Status line / editor ─────────────────────────────────────

def status_line_text(session, settings) -> str:
    """One-line status summary. A custom ``ui.statusLine`` template wins;
    otherwise segments come from the ``ui.statusLinePreset`` (compact,
    default, detailed, minimal) or ``ui.statusLineItems`` list."""
    preset = "default"
    items = None
    custom = ""
    if settings is not None:
        try:
            custom = str(settings.get("ui.statusLine", "") or "")
            preset = str(settings.get("ui.statusLinePreset", "default") or "default").lower()
            items = settings.get("ui.statusLineItems")
        except Exception:
            pass
    if custom:
        try:
            return render_status_template(custom, session, settings)
        except Exception:
            pass
    if items:
        segments = status_segments([str(i) for i in items], session, settings)
    elif preset == "compact":
        segments = status_segments(["model", "mode"], session, settings)
    elif preset == "minimal":
        segments = status_segments(["cwd", "model"], session, settings)
    elif preset == "detailed":
        segments = status_segments(
            ["model", "provider", "mode", "tokens", "cost", "cwd", "messages", "time", "turns", "session"],
            session, settings,
        )
    else:
        segments = status_segments(
            ["model", "mode", "cwd", "tokens", "cost", "messages", "session"], session, settings,
        )
    return " · ".join(str(p) for p in segments if p)


STATUS_LINE_ITEMS = (
    "model", "provider", "mode", "tokens", "cost", "cwd", "messages",
    "time", "turns", "session", "context", "theme",
)
STATUS_LINE_PRESETS = ("default", "compact", "detailed", "minimal")


def _status_value(item: str, session, settings) -> str:
    item = item.strip().lower()
    usage = getattr(session, "usage", None)
    if item == "model":
        return (getattr(session, "model", "") or "").strip()
    if item == "provider":
        model = getattr(session, "model", "") or ""
        return model.split("/", 1)[0] if "/" in model else ""
    if item == "mode":
        mode = getattr(session, "approval_mode", "") or (
            settings.get("tools.approvalMode", "default") if settings else "default")
        return f"mode:{mode}"
    if item == "tokens":
        total = (usage.prompt_tokens + usage.completion_tokens) if usage else 0
        return f"{total:,} tok" if total else ""
    if item == "cost":
        cost = usage.cost if usage else 0.0
        return f"${cost:.4f}" if cost else ""
    if item == "cwd":
        return (os.path.basename(os.getcwd().rstrip(os.sep)) or os.getcwd())
    if item == "messages":
        return f"{len(getattr(session, 'history', []) or [])} msgs"
    if item == "turns":
        turns = getattr(session, "turns", 0) or 0
        return f"{turns} turns" if turns else ""
    if item == "time":
        started = getattr(session, "started_at", None)
        if started:
            elapsed = max(0, int(time.monotonic() - started))
            minutes, seconds = divmod(elapsed, 60)
            return f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s"
        return ""
    if item == "session":
        title = getattr(session, "title", "") or getattr(session, "name", "")
        return f'"{title}"' if title else ""
    if item == "context":
        try:
            used = sum(len(str(m.get("content", ""))) for m in (getattr(session, "history", []) or []))
        except Exception:
            used = 0
        budget = None
        if settings is not None:
            try:
                budget = settings.get("context.maxContextChars")
            except Exception:
                budget = None
        if isinstance(budget, int) and budget > 0:
            return f"{used:,} chars ctx"
        return f"{used:,} chars" if used else ""
    if item == "theme":
        name = getattr(session, "theme_name", "") or ""
        return f"theme:{name}" if name else ""
    return ""


def status_segments(items, session, settings) -> list[str]:
    """Render the named status-line items that have values, in order."""
    return [value for value in (_status_value(i, session, settings) for i in items) if value]


def render_status_template(template: str, session, settings) -> str:
    """Expand ``{model}``-style placeholders in a custom status-line template."""
    result = template
    for item in STATUS_LINE_ITEMS:
        result = result.replace("{" + item + "}", _status_value(item, session, settings))
    return result.strip()


def open_editor(settings, path: Path) -> bool:
    """Open *path* in the preferred editor (general.preferredEditor or $EDITOR)."""
    editor = (settings.get("general.preferredEditor", "") if settings else "") or os.environ.get("EDITOR", "")
    if not editor:
        return False
    try:
        subprocess.run([editor, str(path)], check=False)
        return True
    except OSError:
        # Fall back to a shell string such as "code --wait".
        try:
            subprocess.run(f"{editor} {path}", shell=True, check=False)
            return True
        except OSError:
            return False


def shlex_split_args(text: str) -> list[str]:
    """shlex.split with a whitespace fallback for unbalanced quotes."""
    import shlex

    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


# ─── Sessions ─────────────────────────────────────────────────
# Sessions are JSONL files under ~/.cli-coder/projects/<encoded-cwd>/sessions/.
# Each line is one JSON object: a header line, then message lines.

def _projects_dir(user_home: Path) -> Path:
    return user_home / "projects"


def _encode_cwd(cwd: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", cwd).strip("-")


def _session_dir(user_home: Path, cwd: str) -> Path:
    # Resolve symlinks (e.g. macOS /var -> /private/var) so save/list/load agree
    # on the same project directory.
    try:
        resolved = str(Path(cwd).resolve())
    except OSError:
        resolved = cwd
    return _projects_dir(user_home) / _encode_cwd(resolved) / "sessions"


def list_sessions(user_home: Path, cwd: str) -> list[dict]:
    """Summaries of saved sessions for *cwd*, newest first."""
    directory = _session_dir(user_home, cwd)
    if not directory.is_dir():
        return []
    out = []
    for path in sorted(directory.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            first = path.read_text(encoding="utf-8", errors="ignore").splitlines()[:1]
            header = json.loads(first[0]) if first else {}
        except (OSError, ValueError):
            header = {}
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0
        out.append({
            "id": header.get("id") or path.stem,
            "name": header.get("name") or "",
            "title": header.get("title") or "",
            "model": header.get("model") or "",
            "updated": mtime,
            "path": str(path),
            "messages": header.get("messages", 0),
        })
    return out


def save_session(session_id: str, user_home: Path, cwd: str, session) -> Path:
    """Write *session* as JSONL; returns the file path."""
    directory = _session_dir(user_home, cwd)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{session_id}.jsonl"
    header = {
        "type": "header",
        "id": session_id,
        "name": getattr(session, "name", "") or "",
        "title": getattr(session, "title", "") or "",
        "model": getattr(session, "model", "") or "",
        "system_prompt": getattr(session, "system_prompt", None),
        "messages": len(getattr(session, "history", []) or []),
        "created": getattr(session, "created_at", "") or time.strftime("%Y-%m-%dT%H:%M:%S"),
        "cwd": cwd,
    }
    lines = [json.dumps(header)]
    for msg in getattr(session, "history", []) or []:
        lines.append(json.dumps({"role": msg.get("role", "user"), "content": msg.get("content", "")}))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def load_session(session_id_or_path: str, user_home: Path, cwd: str) -> dict | None:
    """Load a session by id/prefix or path. Returns {header, messages} or None."""
    candidate = Path(session_id_or_path)
    path = None
    if candidate.is_file():
        path = candidate
    else:
        directory = _session_dir(user_home, cwd)
        exact = directory / f"{session_id_or_path}.jsonl"
        if exact.is_file():
            path = exact
        elif directory.is_dir():
            matches = [p for p in directory.glob("*.jsonl") if p.stem.startswith(session_id_or_path)]
            if matches:
                path = sorted(matches, key=lambda p: p.stat().st_mtime)[-1]
    if path is None:
        return None
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return None
    header, messages = {}, []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if obj.get("type") == "header" and not header:
            header = obj
        elif "role" in obj:
            messages.append({"role": obj["role"], "content": obj.get("content", "")})
    return {"header": header, "messages": messages}


def delete_session(session_id: str, user_home: Path, cwd: str) -> bool:
    directory = _session_dir(user_home, cwd)
    path = directory / f"{session_id}.jsonl"
    if not path.is_file() and directory.is_dir():
        matches = [p for p in directory.glob("*.jsonl") if p.stem.startswith(session_id)]
        if matches:
            path = matches[0]
    try:
        path.unlink()
        return True
    except OSError:
        return False


# ─── MCP client ───────────────────────────────────────────────

class MCPClient:
    """Minimal Model Context Protocol client over stdio JSON-RPC.

    Speaks the newline-delimited JSON-RPC used by most stdio MCP servers:
    initialize handshake, then tools/list and tools/call. HTTP/SSE servers
    are not supported (configure a stdio proxy instead).
    """

    def __init__(self, name: str, config: dict):
        self.name = name
        self.config = config or {}
        self._proc = None
        self._next_id = 1
        self._lock = threading.Lock()
        self.tools_cache = None
        self._stderr_tail = []

    # -- lifecycle -------------------------------------------------
    def start(self):
        command = self.config.get("command")
        if not command:
            raise ValueError(f"MCP server {self.name!r} has no command")
        args = list(self.config.get("args") or [])
        env = dict(os.environ)
        env.update({str(k): str(v) for k, v in (self.config.get("env") or {}).items()})
        cwd = self.config.get("cwd")
        self._proc = subprocess.Popen(
            [command, *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
            cwd=cwd or None,
        )
        self._request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "cli-coder", "version": "1.4.0"},
        })
        self._notify("notifications/initialized", {})

    def close(self):
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    self._proc.kill()
                except OSError:
                    pass
            for stream in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except (OSError, ValueError):
                    pass
            self._proc = None

    # -- JSON-RPC --------------------------------------------------
    def _send(self, payload: dict):
        line = json.dumps(payload) + "\n"
        self._proc.stdin.write(line)
        self._proc.stdin.flush()

    def _read_response(self, want_id):
        deadline = time.time() + float(self.config.get("timeout", 30) or 30) / 1000.0 * 1000 / 1000
        # timeout config is in milliseconds in MCP convention; treat <1000 as seconds.
        timeout_s = self.config.get("timeout", 30)
        timeout_s = timeout_s / 1000.0 if isinstance(timeout_s, (int, float)) and timeout_s > 200 else float(timeout_s or 30)
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            line = self._proc.stdout.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if obj.get("id") == want_id:
                return obj
            # Server notifications/requests without our id are skipped.
        raise TimeoutError(f"MCP server {self.name!r} did not respond in time")

    def _request(self, method: str, params: dict):
        with self._lock:
            request_id = self._next_id
            self._next_id += 1
            self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            response = self._read_response(request_id)
        if "error" in response:
            raise RuntimeError(f"MCP {method} failed: {response['error']}")
        return response.get("result") or {}

    def _notify(self, method: str, params: dict):
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    # -- tools -----------------------------------------------------
    def list_tools(self) -> list[dict]:
        if self.tools_cache is not None:
            return self.tools_cache
        result = self._request("tools/list", {})
        tools = result.get("tools") or []
        self.tools_cache = tools
        return tools

    def call_tool(self, name: str, arguments: dict | None = None):
        return self._request("tools/call", {"name": name, "arguments": arguments or {}})

    def describe_tools(self) -> list[str]:
        lines = []
        for tool in self.list_tools():
            desc = (tool.get("description") or "").strip()
            line = f"  {self.name}__{tool.get('name', '?')}"
            if desc:
                line += f" — {desc.splitlines()[0][:120]}"
            lines.append(line)
        return lines


def connect_mcp_servers(settings) -> dict[str, MCPClient]:
    """Start every configured stdio MCP server. Failures are skipped silently
    (they surface in /mcp). Returns {name: client} for running servers."""
    servers = {}
    if not settings:
        return servers
    configured = settings.get("mcpServers", {}) or {}
    for name, cfg in configured.items():
        if not isinstance(cfg, dict):
            continue
        if cfg.get("type") == "http" or cfg.get("url"):
            continue  # stdio only in this implementation
        if cfg.get("disabled"):
            continue
        client = MCPClient(name, cfg)
        try:
            client.start()
            servers[name] = client
        except Exception:
            try:
                client.close()
            except Exception:
                pass
    return servers
