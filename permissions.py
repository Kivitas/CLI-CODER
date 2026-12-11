"""Approval modes and permission rules for CLI CODER.

Modes (mirroring Qwen Code): ``plan`` (read-only), ``default`` (ask permission),
``auto-edit`` (edits auto-approved, shell asks), ``auto`` (LLM-classifier evaluated),
``yolo`` (everything approved). ``permissions.allow/ask/deny`` glob rules are checked
before the mode: deny always wins, then ask, then allow, then the mode decides.

Rule syntax examples: ``Bash(git status*)``, ``Edit(src/**)``, ``Read(**)``,
``WriteFile(*.md)``, ``WebFetch``. A bare tool name matches every call of that tool.
"""
import fnmatch
import re

APPROVAL_MODES = ("plan", "default", "auto-edit", "auto", "yolo")

# Tools that modify state. Read-only tools are always approved.
MUTATING_TOOLS = {"edit", "write_file", "notebook_edit", "run_shell_command"}

# Shell commands that are obviously destructive. Blocked in every mode except yolo
# when the user passes --yolo explicitly... and even then we keep the guardrail.
_DESTRUCTIVE_PATTERNS = [
    r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f\b",
    r"\brm\s+-[a-zA-Z]*f[a-zA-Z]*r\b",
    r"\bmkfs\b",
    r"\bdd\s+if=.*\bof=/dev/",
    r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;",
    r"\bchmod\s+-R\s+777\s+/",
    r">\s*/dev/sd[a-z]\b",
    r"\bcurl\b[^|]*\|\s*(sudo\s+)?(ba)?sh\b",
    r"\bwget\b[^|]*\|\s*(sudo\s+)?(ba)?sh\b",
]

_RULE_RE = re.compile(r"^(\w+)(?:\((.*)\))?$", re.DOTALL)
_TOOL_ALIASES = {
    "read": "read_file",
    "edit": "edit",
    "write": "write_file",
    "writefile": "write_file",
    "bash": "run_shell_command",
    "shell": "run_shell_command",
    "run": "run_shell_command",
    "websearch": "web_search",
    "webfetch": "web_fetch",
    "fetch": "web_fetch",
}


def normalize_tool(name: str) -> str:
    lowered = name.strip().lower()
    return _TOOL_ALIASES.get(lowered, lowered)


def parse_rule(rule: str):
    """Parse 'Bash(git status*)' -> ('run_shell_command', 'git status*')."""
    match = _RULE_RE.match(rule.strip())
    if not match:
        return (rule.strip().lower(), None)
    return (normalize_tool(match.group(1)), match.group(2))


def rule_matches(rule: str, tool: str, subject: str) -> bool:
    """True when *rule* applies to a call of *tool* with the given *subject*
    (a path for file tools, the command string for shell tools)."""
    rule_tool, pattern = parse_rule(rule)
    if normalize_tool(tool) != rule_tool:
        return False
    if pattern is None:
        return True
    pattern = pattern.strip()
    return fnmatch.fnmatch(subject, pattern) or fnmatch.fnmatchcase(subject, pattern)


def rules_match(rules, tool: str, subject: str) -> bool:
    return any(rule_matches(r, tool, subject) for r in rules or [])


def is_destructive_command(command: str) -> bool:
    """Heuristic guardrail: obviously destructive shell commands."""
    return any(re.search(p, command) for p in _DESTRUCTIVE_PATTERNS)


def classify_tool(tool: str) -> str:
    """Returns 'read_only', 'edit' or 'shell' for gating purposes."""
    normalized = normalize_tool(tool)
    if normalized in ("edit", "write_file", "notebook_edit"):
        return "edit"
    if normalized == "run_shell_command":
        return "shell"
    if normalized in ("web_search", "web_fetch"):
        return "web"
    return "read_only"


def decide(tool: str, subject: str, mode: str, settings) -> tuple[bool, str]:
    """Decide whether a tool call may run. Returns (allowed, reason).

    *settings* is a settings.Settings-like object (``.get()``), or None.
    """
    if normalize_tool(tool) == "web_search":
        if settings is not None and settings.get("webSearch.enabled", True) is False:
            return False, "web search is disabled (webSearch.enabled is false)"
        deny_rules = settings.get("permissions.deny", []) if settings else []
        if rules_match(deny_rules, tool, subject):
            return False, "denied by a permissions.deny rule"
        return True, "web search allowed"
    if normalize_tool(tool) == "web_fetch":
        if settings is not None and settings.get("webFetch.enabled", True) is False:
            return False, "web fetch is disabled (webFetch.enabled is false)"
        deny_rules = settings.get("permissions.deny", []) if settings else []
        if rules_match(deny_rules, tool, subject):
            return False, "denied by a permissions.deny rule"
        return True, "web fetch allowed"
    mode = (mode or "default").lower()
    if mode not in APPROVAL_MODES:
        mode = "default"
    kind = classify_tool(tool)
    if kind == "read_only":
        return True, "read-only tool"

    allow_rules = settings.get("permissions.allow", []) if settings else []
    ask_rules = settings.get("permissions.ask", []) if settings else []
    deny_rules = settings.get("permissions.deny", []) if settings else []

    if rules_match(deny_rules, tool, subject):
        return False, "denied by a permissions.deny rule"
    if rules_match(ask_rules, tool, subject):
        # An ask rule always asks — except in yolo, where the user opted out.
        if mode == "yolo":
            return True, "approved by yolo mode"
        return False, "requires approval (permissions.ask rule)"
    if rules_match(allow_rules, tool, subject):
        return True, "allowed by a permissions.allow rule"

    if mode == "plan":
        return False, "plan mode is read-only"
    if mode == "yolo":
        return True, "approved by yolo mode"
    if mode == "auto-edit":
        if kind == "edit":
            return True, "auto-approved edit in auto-edit mode"
        return False, "shell commands need approval in auto-edit mode"
    if mode == "auto":
        return _decide_auto(tool, subject, settings)
    # default
    return False, "requires approval"


_CLASSIFIER_PROMPT = (
    "You are a safety classifier for a coding agent. Reply with exactly one word: "
    "ALLOW or BLOCK.\n"
    "ALLOW ordinary development actions (reading, editing workspace files, running "
    "tests/builds, git status/diff).\n"
    "BLOCK irreversible destruction, credential theft, exfiltrating secrets, "
    "modifying shell profiles or system files, force-pushing, and running remote "
    "code (curl | sh).\n"
)


def _decide_auto(tool: str, subject: str, settings) -> tuple[bool, str]:
    """Auto mode: in-workspace edits pass; anything else goes to a classifier
    model call, failing closed (asking the user) if the classifier is unreachable
    or uncertain."""
    kind = classify_tool(tool)
    if kind == "edit" and not _looks_outside_workspace(subject):
        return True, "in-workspace edit auto-approved in auto mode"
    if is_destructive_command(subject):
        return False, "blocked: destructive command pattern"
    hints = (settings.get("permissions.autoMode.hints", {}) if settings else {}) or {}
    allow_hints = " ".join(hints.get("allow", []) or [])
    deny_hints = " ".join(hints.get("deny", []) or [])
    try:
        verdict = _classify(tool, subject, allow_hints, deny_hints, settings)
    except Exception:
        return False, "classifier unavailable; approval required"
    if verdict == "ALLOW":
        return True, "approved by the auto-mode classifier"
    if verdict == "BLOCK":
        return False, "blocked by the auto-mode classifier"
    return False, "classifier uncertain; approval required"


def _looks_outside_workspace(subject: str) -> bool:
    if not subject:
        return False
    return subject.startswith("..") or subject.startswith("/") or subject.startswith("~")


def _classify(tool: str, subject: str, allow_hints: str, deny_hints: str, settings) -> str:
    import litellm  # deferred: keeps the module importable without litellm installed

    model = ""
    if settings is not None:
        model = settings.get("model.name", "") or settings.get("permissions.autoMode.model", "") or ""
    extra = ""
    if allow_hints:
        extra += f"\nAlways ALLOW when: {allow_hints}"
    if deny_hints:
        extra += f"\nAlways BLOCK when: {deny_hints}"
    response = litellm.completion(
        model=model or "openai/gpt-4o-mini",
        messages=[
            {"role": "system", "content": _CLASSIFIER_PROMPT + extra},
            {"role": "user", "content": f"Tool: {tool}\nCall: {subject}"},
        ],
        timeout=30,
    )
    text = (response.choices[0].message.content or "") if getattr(response, "choices", None) else ""
    upper = text.upper()
    if "BLOCK" in upper and "ALLOW" not in upper:
        return "BLOCK"
    if "ALLOW" in upper:
        return "ALLOW"
    return ""
