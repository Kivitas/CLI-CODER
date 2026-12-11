"""Reasoning helpers for CLI CODER (v4 line).

Small models answer better when told to think first and when given room to
do it. This module provides:

- ``effort_for_model`` — maps a model name to a reasoning effort tier. Small
  or fast models (mini/nano/haiku/flash/small/8b...) get ``high``/``xhigh``;
  flagship models get ``low`` by default. An explicit user ``/effort`` always
  wins, so this only auto-scales when the user has not chosen.
- ``reasoning_kwargs`` — provider-specific request kwargs for reasoning
  models (OpenAI ``reasoning_effort``, Anthropic extended thinking budget,
  Gemini thinking config, OpenRouter ``reasoning`` object). Unknown providers
  get nothing, so plain requests stay unchanged.
- ``THINK_SYSTEM_PROMPT`` / ``PLAN_SYSTEM_PROMPT`` — structured
  think-then-answer and plan-mode system prompts injected for ``/think``
  and ``/plan``.
- ``model_size_hint`` — cheap heuristic classification used by ``/info`` and
  the status line.

Everything here is pure and offline: no network, no settings access.
"""
import re

__all__ = [
    "EFFORT_LEVELS",
    "THINK_SYSTEM_PROMPT",
    "REASONING_SYSTEM_PROMPT",
    "PLAN_SYSTEM_PROMPT",
    "model_size_hint",
    "effort_for_model",
    "reasoning_kwargs",
    "provider_family",
]

EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")

# Budgets (rough tokens) per effort tier for providers that want a number.
_EFFORT_BUDGET = {"low": 1024, "medium": 4096, "high": 8192, "xhigh": 16384, "max": 32000}
_EFFORT_OPENAI = {"low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"}

_SMALL_MARKERS = (
    "nano", "mini", "haiku", "flash", "small", "8b", "7b", "3b", "1.5b",
    "lite", "fast", "instant", "mini-", "-mini",
)
_FLAGSHIP_MARKERS = (
    "opus", "o3", "o1", "-pro", "pro-", "2.5-pro", "gpt-5", "grok-4", "sonnet",
    "large", "max", "ultra",
)

THINK_SYSTEM_PROMPT = (
    "Before answering, think step by step, privately and briefly: restate the "
    "goal, identify the relevant files/facts, consider edge cases and failure "
    "modes, and choose the simplest correct approach. Then produce the final "
    "answer. Do not narrate your thinking unless asked; when the reasoning "
    "changes the plan, state the decision in one short sentence."
)

REASONING_SYSTEM_PROMPT = THINK_SYSTEM_PROMPT

PLAN_SYSTEM_PROMPT = (
    "You are in plan mode: read-only analysis only. Never edit files or run "
    "mutating commands. Produce a concise, actionable plan: objective, "
    "relevant context (files/functions), ordered steps, risks, and how to "
    "verify. Prefer the smallest change that solves the problem. If key "
    "information is missing, name the assumptions you made instead of asking "
    "— unless proceeding blind would be dangerous."
)


def provider_family(model: str) -> str:
    prefix = (model or "").split("/", 1)[0].lower()
    aliases = {"ollama_chat": "ollama", "openrouter": "openrouter"}
    return aliases.get(prefix, prefix)


def model_size_hint(model: str) -> str:
    """Rough size class for a model name: 'small' | 'flagship' | 'balanced'."""
    name = (model or "").rsplit("/", 1)[-1].lower()
    if any(marker in name for marker in _SMALL_MARKERS):
        return "small"
    compact = name.replace("-", "").replace("_", "").replace(".", "")
    match = re.search(r"(\d+)b", compact)
    if match and int(match.group(1)) <= 8:
        return "small"
    if any(marker in name for marker in _FLAGSHIP_MARKERS):
        return "flagship"
    return "balanced"


def effort_for_model(model: str, *, explicit: str | None = None) -> str | None:
    """Resolve the effective effort. Explicit user choice always wins;
    otherwise small models think harder (high/xhigh), flagships stay low."""
    if explicit:
        level = str(explicit).strip().lower()
        if level in EFFORT_LEVELS:
            return level
        return None
    hint = model_size_hint(model)
    if hint == "small":
        return "high"
    if hint == "flagship":
        return "low"
    return "medium"


def _budget_for(effort: str) -> int:
    return _EFFORT_BUDGET.get(effort, 4096)


def reasoning_kwargs(model: str, effort: str | None) -> dict:
    """Provider-specific reasoning request kwargs. Empty dict for providers
    without a supported knob (or when no effort is resolved)."""
    if not effort or effort not in EFFORT_LEVELS:
        return {}
    family = provider_family(model)
    budget = _budget_for(effort)
    if family in ("openai",):
        return {"reasoning_effort": _EFFORT_OPENAI[effort]}
    if family in ("anthropic",):
        return {"thinking": {"type": "enabled", "budget_tokens": budget}}
    if family in ("gemini", "google"):
        return {"thinking_config": {"thinking_budget": budget, "include_thoughts": False}}
    if family == "openrouter":
        return {"reasoning": {"effort": effort, "exclude": True}}
    if family in ("xai",):
        return {"reasoning_effort": _EFFORT_OPENAI[effort]}
    return {}
