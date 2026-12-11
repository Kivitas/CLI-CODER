"""Provider settings, API keys and first-run setup for CLI CODER."""
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv, set_key

SCRIPT_DIR = Path(__file__).resolve().parent
ENV_PATH = SCRIPT_DIR / ".env"
MODEL_ENV = "CLI_CODER_MODEL"

# LiteLLM uses a few prefixes for the same service. These count as one provider.
_PREFIX_ALIASES = {"ollama_chat": "ollama"}


def provider_of(model: str) -> str:
    """Return the provider of a LiteLLM model string: 'anthropic/x' -> 'anthropic'."""
    prefix = model.split("/", 1)[0]
    return _PREFIX_ALIASES.get(prefix, prefix)


@dataclass(frozen=True)
class Provider:
    name: str                          # shown in menus
    default_model: str                 # LiteLLM model string used when this provider is chosen
    key_env: str | None = None         # env var holding the API key (None for local servers)
    endpoint_env: str | None = None    # env var holding the server address (local servers)
    default_endpoint: str | None = None
    setup_hint: str = ""               # extra line shown after setup
    models: tuple = ()                 # curated popular models (LiteLLM strings)

    @property
    def setup_env(self) -> str:
        """The env var whose presence means this provider is set up."""
        return self.key_env or self.endpoint_env

    @property
    def family(self) -> str:
        return provider_of(self.default_model)


_OPENAI_MODELS = [
    "openai/gpt-5.6", "openai/gpt-5.6-mini", "openai/gpt-5.6-nano",
    "openai/gpt-5.4", "openai/gpt-5.4-mini", "openai/gpt-4o", "openai/gpt-4o-mini",
    "openai/o3-mini", "openai/o4-mini",
]
_ANTHROPIC_MODELS = [
    "anthropic/claude-sonnet-5-5", "anthropic/claude-opus-4-8", "anthropic/claude-haiku-4-5",
    "anthropic/claude-sonnet-4-6", "anthropic/claude-opus-4-1",
]
_GEMINI_MODELS = [
    "gemini/gemini-3.5-flash", "gemini/gemini-3.1-pro-preview", "gemini/gemini-3-flash-preview",
    "gemini/gemini-2.5-pro", "gemini/gemini-2.5-flash",
]
_GROK_MODELS = [
    "xai/grok-4.6", "xai/grok-4.3", "xai/grok-4.1", "xai/grok-4", "xai/grok-code-fast-1",
]
_OPENROUTER_MODELS = [
    "openrouter/openrouter/auto", "openrouter/anthropic/claude-sonnet-4.6", "openrouter/openai/gpt-5.4",
    "openrouter/google/gemini-2.5-pro", "openrouter/deepseek/deepseek-chat-v3.1",
    "openrouter/meta-llama/llama-3.3-70b-instruct",
    "openrouter/qwen/qwen3-coder",
]
_GROQ_MODELS = [
    "groq/openai/gpt-oss-120b", "groq/openai/gpt-oss-20b", "groq/llama-3.3-70b-versatile",
    "groq/llama-3.1-8b-instant", "groq/qwen-qwq-32b",
]
_MISTRAL_MODELS = [
    "mistral/mistral-large-latest", "mistral/mistral-medium-latest", "mistral/codestral-latest",
    "mistral/mistral-small-latest",
]
_OLLAMA_MODELS = [
    "ollama_chat/llama3.2", "ollama_chat/llama3.1", "ollama_chat/qwen2.5-coder",
    "ollama_chat/mistral", "ollama_chat/deepseek-coder-v2",
]

PROVIDERS = [
    Provider("OpenAI", "openai/gpt-5.6", key_env="OPENAI_API_KEY", models=tuple(_OPENAI_MODELS)),
    Provider("Anthropic (Claude)", "anthropic/claude-sonnet-5-5", key_env="ANTHROPIC_API_KEY",
             models=tuple(_ANTHROPIC_MODELS)),
    Provider("Google Gemini", "gemini/gemini-3.5-flash", key_env="GEMINI_API_KEY",
             models=tuple(_GEMINI_MODELS)),
    Provider("xAI (Grok)", "xai/grok-4.6", key_env="XAI_API_KEY", models=tuple(_GROK_MODELS)),
    Provider("OpenRouter", "openrouter/openrouter/auto", key_env="OPENROUTER_API_KEY",
             setup_hint="OpenRouter routes to many models. 'openrouter/auto' picks one per request.",
             models=tuple(_OPENROUTER_MODELS)),
    Provider("Groq", "groq/openai/gpt-oss-120b", key_env="GROQ_API_KEY", models=tuple(_GROQ_MODELS)),
    Provider("Mistral", "mistral/mistral-large-latest", key_env="MISTRAL_API_KEY",
             models=tuple(_MISTRAL_MODELS)),
    Provider("Ollama (local)", "ollama_chat/llama3.2", endpoint_env="OLLAMA_API_BASE",
             default_endpoint="http://localhost:11434",
             setup_hint="Ollama runs on this machine: start it with 'ollama serve' and get the model "
                        "with 'ollama pull llama3.2'.",
             models=tuple(_OLLAMA_MODELS)),
]


def mask_key(value: str) -> str:
    """Show only the last four characters of a secret."""
    return "****" + value[-4:] if len(value) > 4 else "****"


def load_config():
    """Load .env into os.environ (existing environment variables win)."""
    if ENV_PATH.exists():
        load_dotenv(ENV_PATH)


def save(key: str, value: str):
    """Save a key=value to .env and to the current process."""
    ENV_PATH.touch(exist_ok=True)
    set_key(str(ENV_PATH), key, value)
    os.environ[key] = value


def configured_providers() -> list[Provider]:
    """Providers that have a key or address set, in menu order."""
    return [p for p in PROVIDERS if os.environ.get(p.setup_env)]


def choose_provider() -> Provider:
    """Ask which provider to use, then its API key or server address. Returns the chosen provider."""
    print("\n  Choose a provider:\n")
    for num, p in enumerate(PROVIDERS, start=1):
        label = p.key_env or "no key needed"
        print(f"    {num}. {p.name}  ({label})")

    while True:
        choice = input(f"\n  Choice [1-{len(PROVIDERS)}]: ").strip()
        if choice.isdigit() and 1 <= int(choice) <= len(PROVIDERS):
            break
        print(f"  Please enter a number from 1 to {len(PROVIDERS)}.")
    provider = PROVIDERS[int(choice) - 1]

    if provider.key_env:
        api_key = ""
        while not api_key:
            api_key = input(f"  Paste your {provider.key_env}: ").strip()
        save(provider.key_env, api_key)
    else:
        address = input(f"  {provider.name} address [{provider.default_endpoint}]: ").strip()
        save(provider.endpoint_env, address or provider.default_endpoint)

    print("  Saved!")
    if provider.setup_hint:
        print(f"  {provider.setup_hint}")
    print()
    return provider


def ensure_setup() -> str:
    """Make sure a provider is set up and a model is chosen. Returns the active model."""
    load_config()
    chosen = None
    if not configured_providers():
        chosen = choose_provider()

    model = os.environ.get(MODEL_ENV)
    if not model:
        provider = chosen or configured_providers()[0]
        model = provider.default_model
        save(MODEL_ENV, model)
    return model


# ─── Model catalog & picker (v1.5) ────────────────────────────

def all_models() -> list[str]:
    """Every curated model string, one per provider default first."""
    seen, out = set(), []
    for provider in PROVIDERS:
        for model in (provider.default_model, *provider.models):
            if model not in seen:
                seen.add(model)
                out.append(model)
    return out


def model_provider(model: str) -> Provider | None:
    family = provider_of(model or "")
    return next((p for p in PROVIDERS if p.family == family), None)


def _tier_hint(model: str) -> str:
    name = model.rsplit("/", 1)[-1].lower()
    if "nano" in name or "-mini" in name or "haiku" in name or "flash" in name or "8b" in name or "small" in name:
        return "fast/cheap"
    if "opus" in name or "o3" in name or "-pro" in name or "2.5-pro" in name or "gpt-5" in name or "grok-4" in name:
        return "flagship"
    if "coder" in name or "codestral" in name or "code" in name:
        return "coding"
    return "balanced"


def group_models(current_model: str = "", *, recent: list | None = None, query: str = "") -> list[tuple[str, list[dict]]]:
    """Grouped model list for the picker: Recent first, then one group per
    provider. Optionally filtered by a case-insensitive substring *query*.
    Each entry: {"model", "tag", "current", "ready"}."""
    needle = (query or "").strip().lower()
    ready_families = {p.family for p in configured_providers()}
    groups = []

    def matches(model: str) -> bool:
        return not needle or needle in model.lower()

    recent_entries = []
    for model in recent or []:
        if model and matches(model):
            recent_entries.append({
                "model": model,
                "tag": "recent",
                "current": model == current_model,
                "ready": provider_of(model) in ready_families,
            })
    if recent_entries:
        groups.append(("Recent", recent_entries))

    for provider in PROVIDERS:
        entries = []
        for model in (provider.default_model, *provider.models):
            if not matches(model):
                continue
            tag = "default" if model == provider.default_model else _tier_hint(model)
            entries.append({
                "model": model,
                "tag": tag,
                "current": model == current_model,
                "ready": provider.family in ready_families,
            })
        if entries:
            suffix = " (ready)" if provider.family in ready_families else " (not set up)"
            groups.append((f"{provider.name}{suffix}", entries))
    if current_model and matches(current_model):
        placed = {e["model"] for _label, entries in groups for e in entries}
        if current_model not in placed:
            owner = model_provider(current_model)
            groups.append((f"Current ({owner.name if owner else 'custom'})", [{
                "model": current_model,
                "tag": "current",
                "current": True,
                "ready": provider_of(current_model) in ready_families,
            }]))
    return groups


def search_models(query: str, *, current_model: str = "", recent: list | None = None) -> list[dict]:
    """Flat filtered catalog entries for /model search (Recent first)."""
    entries = []
    for _label, group in group_models(current_model, recent=recent, query=query):
        entries.extend(group)
    return entries


# Model roles (mirroring Qwen Code's ModelDialog modes). Each role maps to a
# settings key under "model.*Model"; unset roles fall back to the main model.
MODEL_ROLES = {
    "main": "name",
    "fast": "fastModel",
    "advisor": "advisorModel",
    "vision": "visionModel",
    "image": "imageModel",
    "compaction": "compactionModel",
}


def model_for_role(role: str, settings=None, fallback: str = "") -> str:
    """Resolve a model for *role* from settings, falling back to the main model."""
    key = MODEL_ROLES.get((role or "main").lower(), "name")
    chosen = ""
    if settings is not None:
        try:
            chosen = str(settings.get(f"model.{key}", "") or "")
        except Exception:
            chosen = ""
    if chosen:
        return chosen
    if settings is not None:
        try:
            chosen = str(settings.get("model.name", "") or "")
        except Exception:
            chosen = ""
    return chosen or fallback


def set_model_for_role(role: str, model: str, settings) -> str:
    """Persist *model* for *role* in settings; returns the settings key used."""
    key = MODEL_ROLES.get((role or "main").lower(), "name")
    if settings is not None:
        settings.set(f"model.{key}", model)
    return key


def choose_model(current_model: str = "", *, recent: list | None = None, input_fn=None, print_fn=None) -> str | None:
    """Interactive tty picker: numbered groups, a filter prompt, Enter keeps
    the current model, 'q' cancels, and pasting a full model string works too.
    Returns the chosen model, the current model on Enter, or None on cancel."""
    ask = input_fn or input
    say = print_fn or print
    groups = group_models(current_model, recent=recent)
    flat = [entry for _label, entries in groups for entry in entries]

    say("\n  Choose a model (* = current):\n")
    for label, entries in groups:
        say(f"   {label}:")
        for entry in entries:
            marker = "*" if entry["current"] else " "
            number = flat.index(entry) + 1
            say(f"    {marker} {number:>2}. {entry['model']:<52} [{entry['tag']}]")
    say("\n  Enter a number, paste a model string (e.g. openai/gpt-4o),")
    say("  type text to filter, Enter to keep the current model, or q to cancel.\n")
    choice = ask(f"  Model [{current_model}]: ").strip()
    if not choice:
        return current_model or None
    if choice.lower() in ("q", "quit", "exit", "cancel"):
        return None
    if choice.isdigit():
        index = int(choice) - 1
        if 0 <= index < len(flat):
            return flat[index]["model"]
        say(f"  Please enter a number from 1 to {len(flat)}.")
        return None
    lowered = choice.lower()
    found = next((e for e in flat if e["model"].lower() == lowered), None)
    if found is not None:
        return found["model"]
    if "/" in choice:
        return choice
    matches = [e for e in flat if lowered in e["model"].lower()]
    if len(matches) == 1:
        return matches[0]["model"]
    say(f"  {len(matches)} models match {choice!r} - /model {choice} to search, or pick a number.")
    return None
