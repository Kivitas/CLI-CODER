"""Color themes for CLI CODER, applied to the rich console.

Themes are plain dicts mapping role names to rich styles, so users can drop their
own JSON file into ``~/.cli-coder/themes/<name>.json`` (or
``.cli-coder/themes/<name>.json``) and pick it with ``/theme <name>`` or the
``ui.theme`` setting. Workspace themes override user themes of the same name.
"""
import json
from pathlib import Path

ROLES = ("user", "assistant", "error", "warning", "success", "muted", "accent", "code")

THEMES = {
    "default": {
        "user": "bold cyan",
        "assistant": "bold cyan",
        "error": "red",
        "warning": "yellow",
        "success": "green",
        "muted": "dim",
        "accent": "cyan",
        "code": "green",
    },
    "dark": {
        "user": "bold bright_cyan",
        "assistant": "bold bright_cyan",
        "error": "bright_red",
        "warning": "yellow",
        "success": "bright_green",
        "muted": "bright_black",
        "accent": "bright_cyan",
        "code": "bright_green",
    },
    "light": {
        "user": "bold blue",
        "assistant": "bold blue",
        "error": "red",
        "warning": "dark_orange",
        "success": "green",
        "muted": "grey50",
        "accent": "blue",
        "code": "green",
    },
    "mono": {
        "user": "bold",
        "assistant": "bold",
        "error": "bold",
        "warning": "",
        "success": "",
        "muted": "dim",
        "accent": "bold",
        "code": "",
    },
    "solarized": {
        "user": "bold #268bd2",
        "assistant": "bold #268bd2",
        "error": "#dc322f",
        "warning": "#b58900",
        "success": "#859900",
        "muted": "#93a1a1",
        "accent": "#2aa198",
        "code": "#859900",
    },
    "night": {
        "user": "bold #7aa2f7",
        "assistant": "bold #7aa2f7",
        "error": "#f7768e",
        "warning": "#e0af68",
        "success": "#9ece6a",
        "muted": "#565f89",
        "accent": "#bb9af3",
        "code": "#7dcfff",
    },
    "ocean": {
        "user": "bold #38bdf8",
        "assistant": "bold #38bdf8",
        "error": "#f87171",
        "warning": "#fbbf24",
        "success": "#34d399",
        "muted": "#64748b",
        "accent": "#22d3ee",
        "code": "#a5b4fc",
    },
    "high-contrast": {
        "user": "bold white",
        "assistant": "bold white",
        "error": "bold red",
        "warning": "bold yellow",
        "success": "bold green",
        "muted": "white",
        "accent": "bold yellow",
        "code": "bold white",
    },
}


def theme_names() -> list[str]:
    return sorted(THEMES)


def _load_theme_file(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    theme = dict(THEMES["default"])
    theme.update({k: v for k, v in data.items() if k in ROLES and isinstance(v, str)})
    return theme


def get_theme(name: str | None, *, user_dir: Path | None = None, workspace_dir: Path | None = None) -> dict:
    """Resolve a theme by name: built-in, then user files, then workspace files."""
    if not name or name.lower() == "default":
        return dict(THEMES["default"])
    lowered = name.lower()
    for directory in (user_dir, workspace_dir):
        if directory is None:
            continue
        candidate = Path(directory) / "themes" / f"{lowered}.json"
        if candidate.is_file():
            loaded = _load_theme_file(candidate)
            if loaded:
                return loaded
    for key, theme in THEMES.items():
        if key.lower() == lowered:
            return dict(theme)
    return dict(THEMES["default"])


def available_theme_names(**kwargs) -> list[str]:
    """All theme names: built-ins plus any custom .json themes on disk."""
    names = set(THEMES)
    for directory in (kwargs.get("user_dir"), kwargs.get("workspace_dir")):
        if directory is None:
            continue
        themes_dir = Path(directory) / "themes"
        if themes_dir.is_dir():
            names.update(p.stem for p in themes_dir.glob("*.json"))
    return sorted(names)


def apply_theme(console, theme: dict) -> None:
    """Push a theme's styles onto a rich console as named styles (``style.<role>``)."""
    from rich.theme import Theme

    rich_theme = {f"role.{role}": style for role, style in theme.items() if style}
    console.push_theme(Theme(rich_theme))


def style_for(theme: dict, role: str, fallback: str = "") -> str:
    return theme.get(role) or fallback
