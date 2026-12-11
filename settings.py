"""Layered settings for CLI CODER.

Configuration is resolved from, lowest to highest precedence:
  defaults < system defaults < user < workspace < system < environment < CLI flags.

Files are JSONC (``//`` and ``/* */`` comments and trailing commas are allowed) and
string values may reference environment variables with ``$VAR`` or ``${VAR}``.

  System defaults / system   platform paths below (overridable with
                               CLI_CODER_SYSTEM_DEFAULTS_PATH / CLI_CODER_SYSTEM_SETTINGS_PATH)
  User                       ~/.cli-coder/settings.json  (CLI_CODER_HOME overrides ~/.cli-coder)
  Workspace                  .cli-coder/settings.json, found by walking up from the
                               current directory to the git root (or the home directory)

The legacy ``.env`` file (next to main.py) and the ``CLI_CODER_*`` environment variables
keep working and outrank the settings files.
"""
import copy
import json
import os
import re
import sys
from pathlib import Path

# ─── Paths ────────────────────────────────────────────────────

def user_home() -> Path:
    """User config directory: $CLI_CODER_HOME or ~/.cli-coder."""
    override = os.environ.get("CLI_CODER_HOME")
    return Path(override).expanduser() if override else Path.home() / ".cli-coder"


def _system_dir() -> Path:
    if sys.platform.startswith("win"):
        base = os.environ.get("ProgramData", r"C:\ProgramData")
        return Path(base) / "cli-coder"
    if sys.platform == "darwin":
        return Path("/Library/Application Support/CliCoder")
    return Path("/etc/cli-coder")


def system_defaults_path() -> Path:
    override = os.environ.get("CLI_CODER_SYSTEM_DEFAULTS_PATH")
    return Path(override).expanduser() if override else _system_dir() / "system-defaults.json"


def system_settings_path() -> Path:
    override = os.environ.get("CLI_CODER_SYSTEM_SETTINGS_PATH")
    return Path(override).expanduser() if override else _system_dir() / "settings.json"


def find_workspace_dir(start: Path | None = None) -> Path | None:
    """Walk up from *start* (default: cwd) looking for a .cli-coder/ directory,
    stopping at a git root or the home directory. Returns None if not found."""
    current = (start or Path.cwd()).resolve()
    home = Path.home()
    while True:
        candidate = current / ".cli-coder"
        if candidate.is_dir():
            return candidate
        if (current / ".git").exists() or current == home or current.parent == current:
            return None
        current = current.parent


def workspace_dir(create: bool = False) -> Path:
    """The workspace .cli-coder directory: the one found by walking up, else <cwd>/.cli-coder."""
    found = find_workspace_dir()
    path = found if found is not None else Path.cwd() / ".cli-coder"
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def user_settings_path() -> Path:
    return user_home() / "settings.json"


def workspace_settings_path(create: bool = False) -> Path:
    return workspace_dir(create) / "settings.json"


# ─── Defaults ─────────────────────────────────────────────────

DEFAULT_SETTINGS: dict = {
    "general": {
        "preferredEditor": "",
        "outputStyle": "default",
        "vimMode": False,
        "enableAutoUpdate": False,
        "defaultFileEncoding": "utf-8",
        "language": {"ui": "", "output": ""},
    },
    "model": {
        "name": "",
        "fastModel": "",
        "advisorModel": "",
        "visionModel": "",
        "imageModel": "",
        "compactionModel": "",
        "generationConfig": {
            "temperature": None,
            "maxTokens": None,
            "topP": None,
            "enableCacheControl": True,
        },
    },
    "reasoning": {
        "effort": "",
        "autoScaleForSmallModels": True,
        "thinkBeforeAnswer": False,
    },
    "context": {
        "maxContextChars": 120000,
        "fileFiltering": {"enableFuzzySearch": True, "respectGitIgnore": True},
    },
    "tools": {
        "approvalMode": "default",
        "enableBackups": True,
    },
    "permissions": {
        "allow": [],
        "ask": [],
        "deny": [],
        "additionalDirectories": [],
    },
    "ui": {
        "theme": "default",
        "showStatusLine": True,
        "statusLine": "",
        "statusLinePreset": "default",
        "showThinking": True,
    },
    "webSearch": {
        "enabled": True,
        "backend": "auto",
        "apiKey": "",
        "endpoint": "",
        "maxResults": 5,
        "maxPerSession": 200,
        "timeoutSeconds": 20,
    },
    "webFetch": {
        "enabled": True,
        "maxChars": 20000,
        "timeoutSeconds": 30,
    },
    "memory": {
        "enableManagedAutoMemory": False,
    },
    "output": {
        "format": "text",
    },
    "mcpServers": {},
    "env": {},
}


# ─── JSONC loading ────────────────────────────────────────────

def _strip_comments(text: str) -> str:
    """Remove // and /* */ comments that are outside of strings."""
    out = []
    i, n = 0, len(text)
    in_string = False
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                if text[i] == "\n":
                    out.append("\n")
                i += 1
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _strip_trailing_commas(text: str) -> str:
    return re.sub(r",(\s*[}\]])", r"\1", text)


def parse_jsonc(text: str) -> dict:
    """Parse JSON-with-comments text into a dict. Raises ValueError on bad input."""
    data = json.loads(_strip_trailing_commas(_strip_comments(text)))
    if not isinstance(data, dict):
        raise ValueError("settings file must contain a JSON object")
    return data


_ENV_VAR_RE = re.compile(r"\$(?:\{([^}]+)\}|([A-Za-z_][A-Za-z0-9_]*))")


def _interpolate_env(value):
    """Resolve $VAR / ${VAR} references in strings from the environment."""
    if isinstance(value, str):
        return _ENV_VAR_RE.sub(lambda m: os.environ.get(m.group(1) or m.group(2), ""), value)
    if isinstance(value, dict):
        return {k: _interpolate_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_interpolate_env(v) for v in value]
    return value


def load_settings_file(path: Path) -> dict:
    """Load one settings file (missing or unreadable files yield {})."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    try:
        return _interpolate_env(parse_jsonc(text))
    except ValueError:
        return {}


def deep_merge(base: dict, override: dict) -> dict:
    """Merge *override* onto *base* recursively; non-dict values replace."""
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _env_overrides() -> dict:
    """Environment variables that map onto settings keys."""
    overrides = {}
    model = os.environ.get("CLI_CODER_MODEL_NAME") or os.environ.get("CLI_CODER_MODEL")
    if model:
        overrides.setdefault("model", {})["name"] = model
    context = os.environ.get("CLI_CODER_CONTEXT_CHARS")
    if context:
        try:
            overrides.setdefault("context", {})["maxContextChars"] = int(context)
        except ValueError:
            pass
    theme = os.environ.get("CLI_CODER_THEME")
    if theme:
        overrides.setdefault("ui", {})["theme"] = theme
    approval = os.environ.get("CLI_CODER_APPROVAL_MODE")
    if approval:
        overrides.setdefault("tools", {})["approvalMode"] = approval
    output = os.environ.get("CLI_CODER_OUTPUT_FORMAT")
    if output:
        overrides.setdefault("output", {})["format"] = output
    safe = os.environ.get("CLI_CODER_SAFE_MODE", "")
    if safe.lower() in ("1", "true", "yes"):
        overrides["safeMode"] = True
    search_backend = os.environ.get("CLI_CODER_WEB_SEARCH_BACKEND")
    if search_backend:
        overrides.setdefault("webSearch", {})["backend"] = search_backend
    search_key = os.environ.get("CLI_CODER_WEB_SEARCH_KEY")
    if search_key:
        overrides.setdefault("webSearch", {})["apiKey"] = search_key
    return overrides


def load_all_settings(cli_overrides: dict | None = None) -> dict:
    """Resolve every settings layer into one effective dict."""
    merged = copy.deepcopy(DEFAULT_SETTINGS)
    for path in (system_defaults_path(), user_settings_path(), workspace_settings_path(),
                 system_settings_path()):
        merged = deep_merge(merged, load_settings_file(path))
    merged = deep_merge(merged, _env_overrides())
    if cli_overrides:
        merged = deep_merge(merged, cli_overrides)
    return merged


# ─── Settings object ──────────────────────────────────────────

class Settings:
    """Effective settings with dotted-key access, plus save-to-file support.

    ``set_sync`` writes to the workspace file with ``--project``/``--scope project``,
    otherwise to the user file. Saving rewrites the file as plain JSON (comments are
    lost) — that is the documented trade-off of programmatic edits.
    """

    def __init__(self, data: dict | None = None):
        self._data = data if data is not None else load_all_settings()

    @classmethod
    def load(cls, cli_overrides: dict | None = None) -> "Settings":
        return cls(load_all_settings(cli_overrides))

    def get(self, dotted: str, default=None):
        node = self._data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def set(self, dotted: str, value) -> None:
        parts = dotted.split(".")
        node = self._data
        for part in parts[:-1]:
            node = node.setdefault(part, {})
            if not isinstance(node, dict):
                return
        node[parts[-1]] = value

    def as_dict(self) -> dict:
        return copy.deepcopy(self._data)

    def ensure_file(self, scope: str = "user") -> Path:
        """Create the settings file for *scope* ("user" or "project") if missing.
        Returns its path. A new file starts from the defaults."""
        path = workspace_settings_path(create=True) if scope == "project" else user_settings_path()
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(DEFAULT_SETTINGS, indent=2) + "\n", encoding="utf-8")
        return path

    def save(self, scope: str = "user") -> Path:
        """Write the effective settings to the user (default) or workspace file."""
        path = self.ensure_file(scope)
        current = load_settings_file(path)
        # Persist only what this file would contribute: merge the file's own
        # values under the in-memory ones so file-only keys are kept.
        merged = deep_merge(current, self._delta_against_defaults())
        path.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
        return path

    def _delta_against_defaults(self) -> dict:
        """Keys in the effective data that differ from the built-in defaults."""
        def diff(effective, defaults):
            out = {}
            for key, value in effective.items():
                if key not in defaults:
                    out[key] = value
                elif isinstance(value, dict) and isinstance(defaults[key], dict):
                    sub = diff(value, defaults[key])
                    if sub:
                        out[key] = sub
                elif value != defaults[key]:
                    out[key] = value
            return out

        return diff(self._data, DEFAULT_SETTINGS)
