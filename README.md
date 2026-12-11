# CLI CODER

[![CI](https://github.com/Kivitas/CLI-CODER/actions/workflows/ci.yml/badge.svg)](https://github.com/Kivitas/CLI-CODER/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A lightweight, zero-setup terminal AI assistant and coding agent. Built for Windows. The test suite also runs on Ubuntu in CI.

CLI CODER gives you a streaming chat with any major model provider, plus a coding agent (`mini-swe-agent`) that can edit files and run commands in your project. It reports token use and cost as you go.

Since v1.4 it also carries a full Qwen Code–style customisation layer — layered
`settings.json`, approval modes and permission rules, memory files, skills,
custom commands and agents, hooks, extensions, MCP servers, themes, session
resume/fork/rewind, checkpoints, and headless JSON output — under CLI CODER's
own name, config directory (`.cli-coder/`), and env vars (`CLI_CODER_*`).
Everything from v1.3 keeps working unchanged: `.env`, providers, `/code`, `/run`.

v1.4 also upgrades the everyday surfaces: a grouped model picker with a
built-in catalog (`/model`, `/models`) and Qwen Code-style **model roles**
(`/model fast|advisor|vision|image|compaction`), an interactive options
browser (`/options-ui`), status-line presets and custom templates
(`/statusline`), three new themes, built-in **web search/fetch**
(`web_search`/`web_fetch` tools, `/search`, `/fetch`) with pluggable
backends — DuckDuckGo by default, or Brave, Tavily, Exa, SearXNG, or a
custom JSON endpoint — and a **reasoning system that makes smaller models
think harder**: small/fast models automatically run at high reasoning
effort (`/effort`), plus a `/think <task>` deep-think pass. It also adds
Claude Code-style `/tasks`, `/doctor`, and `/cost`.

![CLI CODER Demo](screenshots/demo.png)

## Features

- **Zero setup on Windows**: build the launcher once (see [INSTALLATION.md](INSTALLATION.md)). It installs `uv`, creates a Python environment, and applies the Windows patches for you.
- **Eight providers out of the box**: OpenAI, Anthropic (Claude), Google Gemini, xAI (Grok), OpenRouter, Groq, Mistral, and Ollama for models that run on your own machine. Any [LiteLLM](https://docs.litellm.ai/docs/providers) model string works with `/model`.
- **Markdown rendering**: replies are formatted as they stream in (headings, lists, code blocks).
- **Token and cost tracking**: every reply shows tokens and cost, and `/info` shows session totals.
- **Long chats stay within budget**: older messages are left out of each request when the context budget is reached. They stay in `/history` and `/save`.
- **Retry and copy**: `/retry` regenerates the last answer, and `/copy` puts it on the clipboard.
- **One-shot & headless mode**: `python main.py "question"` prints one answer and exits; `-p/--prompt` adds `--output-format json|stream-json`, `--model`, `--system-prompt`, `--append-system-prompt`, `--output-style`, `--approval-mode`, `--yolo`, `--continue`, `--resume`, budgets, and `--safe-mode`/`--bare` for scripting and CI.
- **Coding agent**: `/code <task>` runs an autonomous agent for bugs and features, then lists every file it created, changed or deleted. Simple requests like `/code summarize` take a fast path instead.
- **Hermes Agent**: `/hermes` launches Nous Research's persistent-memory agent and offers to install it if it is missing.
- **Workspace tools**: `/ls`, `/tree`, `/read`, `/run` and `/analyze` work from inside the chat. `/run` has a timeout and can be interrupted with Ctrl+C.
- **Tested**: unit tests and linting run in GitHub Actions on Windows and Ubuntu.

### Qwen Code–style customisation (v1.4)

Modeled on Qwen Code's surface, renamed for CLI CODER:

| Qwen Code | CLI CODER |
|-----------|-----------|
| `~/.qwen/settings.json`, `.qwen/settings.json` | `~/.cli-coder/settings.json`, `.cli-coder/settings.json` (found by walking up) |
| `QWEN.md`, `.qwen/QWEN.local.md`, `AGENTS.md` | `CLI_CODER.md`, `.cli-coder/CLI_CODER.local.md`, `AGENTS.md` (+ `~/.cli-coder/personal/CLI_CODER.md`) |
| `.qwen/skills/<name>/SKILL.md` | `.cli-coder/skills/<name>/SKILL.md` (run as `/<name>`) |
| `.qwen/commands/` | `.cli-coder/commands/<name>.md` (prompt templates, `$ARGUMENTS`) |
| `.qwen/agents/` + built-ins | `.cli-coder/agents/` + `general-purpose`, `Explore`, `Plan` (run `@<name> <task>`) |
| `tools.approvalMode` + `permissions.allow/ask/deny` | same keys (`plan`, `default`, `auto-edit`, `auto`, `yolo`) |
| themes | `/theme`, `ui.theme` — default/dark/light/mono/solarized/night/ocean/high-contrast + `~/.cli-coder/themes/<name>.json` |
| model picker | `/model` (grouped picker: Recent + providers, tier tags, filter/paste), `/model recent`, `/model search <text>`, `/models [text]` |
| model roles | `/model fast\|advisor\|vision\|image\|compaction [<name>]` (`model.fastModel` etc., main-model fallback) |
| reasoning / thinking | `/effort low\|…\|max\|auto` (small models auto-scale up), `/think <task>`, `think: <task>`, `reasoning.*` |
| Claude parity | `/tasks`, `/doctor`, `/cost`, numbered `/resume`, `/context` \"%\" |
| settings dialog | `/options-ui` (toggles/cycles/prompts, saved to user settings); `/settings`, `/config`, `/options` |
| status line | `ui.statusLinePreset` (`default`/`compact`/`detailed`/`minimal`) or custom template; `/statusline` |
| `web_search` / `web_fetch` | same tools (`/search`, `/fetch` commands); backends DuckDuckGo/Brave/Tavily/Exa/SearXNG/custom; `webSearch.*`, `webFetch.*` |
| `mcpServers` | same key (stdio servers; `/mcp` lists tools) |
| hooks | `hooks.json` (`SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`, `PreCompact`) |
| sessions/checkpoints | `~/.cli-coder/projects/<cwd>/sessions/*.jsonl` + `.cli-coder/checkpoints/` (`/resume`, `/branch`, `/rewind`, `/restore`) |
| `@file` mentions, `!shell` | same (`@a.py`, `!git status`) |

See [settings.example.json](settings.example.json) for every setting, and
`python main.py --help` for the CLI flags. `/settings`, `/config`, `/options`,
`/options-ui`, `/memory`, `/search`, `/fetch`, `/think`, `/tasks`, `/doctor`, `/cost`,
`/remember`, `/forget`, `/hooks`, `/extensions`, `/editor`, `/diff`, `/vim`,
`/language`, `/output-style`, `/effort`, `/init`, `/summary`, `/compress`,
`/export`, `/context`, `/statusline` are all included.

Precedence: defaults < system < user < workspace < env (`CLI_CODER_*`) < CLI flags.

## Quick start

### Windows (launcher)

1. Clone or download this repository.
2. Build `cli_coder.cmd` once, as described in [INSTALLATION.md](INSTALLATION.md).
3. Double-click `cli_coder.cmd`. It sets everything up and starts the chat.

### From source

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows (use source .venv/bin/activate elsewhere)
pip install -r requirements.txt
python patch_deps.py            # Windows only, applies the mini-swe-agent fixes
python main.py
```

The first run asks you to pick a provider. It then asks for that provider's API key, or for the Ollama server address, and saves the result to `.env` (git-ignored).

## Providers

The first run asks you to pick one. Run `/key` later to add or switch providers, and `/models` to see what is set up.

| Provider | Default model | What you need |
|----------|---------------|---------------|
| OpenAI | `openai/gpt-5.6` | `OPENAI_API_KEY` |
| Anthropic (Claude) | `anthropic/claude-sonnet-5-5` | `ANTHROPIC_API_KEY` |
| Google Gemini | `gemini/gemini-3.5-flash` | `GEMINI_API_KEY` |
| xAI (Grok) | `xai/grok-4.6` | `XAI_API_KEY` |
| OpenRouter | `openrouter/openrouter/auto` | `OPENROUTER_API_KEY` (one key, many models) |
| Groq | `groq/openai/gpt-oss-120b` | `GROQ_API_KEY` |
| Mistral | `mistral/mistral-large-latest` | `MISTRAL_API_KEY` |
| Ollama (local) | `ollama_chat/llama3.2` | Nothing. Runs on your machine. Set `OLLAMA_API_BASE` if it is not on `http://localhost:11434`. |

For Ollama, start the server with `ollama serve` and download the model once with `ollama pull llama3.2`.

The defaults are starting points. Switch with `/model <provider/model>` to use any model your provider offers. Model names change often, so check your provider's model list if one stops working.

## Usage

Type normally to chat. Use slash commands for everything else:

```bash
python main.py                          # interactive chat
python main.py "explain this regex"     # one answer, then exit
python main.py --version
python main.py -p "summarize README.md" -o json   # headless JSON for scripts/CI
```

Type `!ls -la` to run a shell command inline, `read @main.py for bugs` to inline
a file, and `@Explore find where auth is handled` to delegate to a sub-agent.

### Slash commands

Run `/help` in the chat for the full list. Highlights:

| Command | Description |
|---------|-------------|
| `/code <task>` | Coding agent for bugs and features. Simple analysis requests take a fast path. |
| `/hermes [task]` | Launch Hermes Agent (offers to install it first) |
| `/run <cmd>` / `! <cmd>` | Run a shell command with a 120 s timeout. The output goes into the chat. |
| `/ls [pattern]`, `/read <file>`, `/tree`, `/analyze` | Workspace tools |
| `@<agent> <task>` | Delegate to a sub-agent (`general-purpose`, `Explore`, `Plan`, or your own) |
| `/system <msg>`, `/retry`, `/copy`, `/history`, `/save`, `/clear` | Chat controls |
| `/model [name\|recent\|search <text>\|fast\|advisor\|vision\|image\|compaction [name]]`, `/models [text]`, `/key`, `/info` | Model picker, catalog search, per-role models & provider setup |
| `/effort <level\|auto>`, `/think <task\|on\|off>` | Reasoning effort (auto-scales for small models) and deep-think pass |
| `/tasks`, `/doctor`, `/cost` | Task board, diagnostics, session cost |
| `/settings`, `/options`, `/options-ui`, `/theme`, `/vim`, `/language`, `/output-style`, `/effort` | Customisation (`/settings ui.theme dark`, or browse with `/options-ui`) |
| `/search <query>`, `/fetch <url>` | Web search & fetch (same config as the `web_search`/`web_fetch` tools) |
| `/approval-mode [mode]`, `/plan [task\|exit]` | Approval modes: plan / default / auto-edit / auto / yolo |
| `/permissions` | Show allow/ask/deny glob rules |
| `/memory`, `/remember`, `/forget`, `/init` | Memory files (`CLI_CODER.md`) |
| `/mcp`, `/tools`, `/skills`, `/agents`, `/extensions`, `/hooks` | Extending CLI CODER |
| `/resume`, `/branch`, `/rewind`, `/restore`, `/rename`, `/delete` | Sessions & checkpoints |
| `/compress`, `/summary`, `/export`, `/context`, `/diff` | History & context |
| `/editor [file]`, `/cd`, `/statusline`, `/terminal-setup` | Workspace & UI |
| `/reset`, `/help`, `exit` | Wipe config, help, quit |

### Settings

Stored in `.env` next to `main.py`, in `~/.cli-coder/settings.json`, or in
`.cli-coder/settings.json` (workspace, walks up from the cwd). See
[settings.example.json](settings.example.json) for the full schema. Highlights:

| Key / Variable | Default | Purpose |
|----------------|---------|---------|
| `model.name` / `CLI_CODER_MODEL` | set on first run | Model in use (also changed by `/model`, `--model`) |
| `model.fastModel`, `model.advisorModel`, `model.visionModel`, `model.imageModel`, `model.compactionModel` | `""` | Per-role models (`/model fast <name>`); unset falls back to `model.name` |
| `reasoning.effort` / `--effort` | `""` (auto) | `low\|medium\|high\|xhigh\|max`; auto = small models high, flagships low |
| `reasoning.autoScaleForSmallModels` | `true` | Turn the small-model effort boost off |
| `reasoning.thinkBeforeAnswer` / `--think` | `false` | Inject think-step-by-step instructions every turn |
| `context.maxContextChars` / `CLI_CODER_CONTEXT_CHARS` | `120000` | Characters of history sent per request |
| `tools.approvalMode` / `--approval-mode` / `--yolo` | `default` | `plan`, `default`, `auto-edit`, `auto`, `yolo` |
| `ui.theme` / `--theme` / `CLI_CODER_THEME` | `default` | Color theme |
| `general.vimMode` / `--vim` | `false` | Vim keybindings in the prompt |
| `general.language.output` | `""` | LLM output language instruction |
| `mcpServers` | `{}` | Stdio MCP servers, e.g. filesystem/search tools |
| `webSearch.backend` / `CLI_CODER_WEB_SEARCH_BACKEND` | `auto` | `auto` \| `duckduckgo` \| `brave` \| `tavily` \| `exa` \| `searxng` \| `custom` |
| `webSearch.apiKey`, `TAVILY_API_KEY`, `EXA_API_KEY`, `BRAVE_API_KEY` | none | Search-backend key (`auto` prefers Tavily → Exa → Brave) |
| `webSearch.endpoint`, `SEARXNG_URL`, `CLI_CODER_SEARCH_ENDPOINT` | none | SearXNG base URL or custom JSON search endpoint |
| `webSearch.maxPerSession` | `200` | Hard cap of searches per session (max 10000) |
| `webFetch.maxChars` / `webFetch.timeoutSeconds` | `20000` / `30` | `web_fetch` truncation and timeout |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `XAI_API_KEY`, `OPENROUTER_API_KEY`, `GROQ_API_KEY`, `MISTRAL_API_KEY` | none | Provider API keys (in `.env`) |
| `OLLAMA_API_BASE` | `http://localhost:11434` | Where your Ollama server listens |
| `CLI_CODER_HOME` | `~/.cli-coder` | User config directory |

Notes:

- Token counts come from the provider when it reports them. Counts shown with a `~` are estimates.
- Cost comes from LiteLLM's price table. Models it does not know are shown as `cost n/a`.
- `/code` runs the agent in auto-approve mode (`-y`), so it edits files without asking. Run it in a project you are happy to have changed.
- Approval modes gate the *model's* tool calls (`run_shell_command`, `write_file`, `edit`, `read_file`, `web_search`, `web_fetch`, MCP tools). In `plan` mode nothing mutating runs and the web tools are hidden; in `default` you approve each mutating call; `auto` uses a classifier model call and fails closed; `yolo` approves everything.
- **Web search** works out of the box via the keyless DuckDuckGo backend. For better results add a key (`TAVILY_API_KEY`, `EXA_API_KEY`, `BRAVE_API_KEY`) or point `webSearch.endpoint`/`SEARXNG_URL` at a SearXNG instance. Results are deduped and capped per session; failures tell the model to answer without inventing sources. `web_fetch` refuses private/local addresses (SSRF guard).
- **Reasoning**: with a small/fast model (e.g. `gpt-4o-mini`, `claude-haiku`, `llama3.2:8b`) CLI CODER automatically raises the reasoning effort so it thinks longer before answering; flagships stay at low effort. `/effort` shows the effective level, `/effort auto` restores scaling, `/think <task>` runs a plan-first pass for hard tasks. One-shot/headless requests keep their original shape.
- Sessions auto-save on exit and on `/rename`; resume with `--continue` / `--resume <id>` or `/resume` (numbered picker on a terminal).

## Development

```bash
python -m unittest -v      # run the test suite
python test-manual.py      # offline smoke test of the v1.4 surface (no API key)
ruff check .               # lint
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the workflow and [ARCHITECTURE.md](ARCHITECTURE.md) for how the pieces fit together. Security issues: see [SECURITY.md](SECURITY.md).

## License

MIT License. See [LICENSE](LICENSE) for details. Made by Kivitas.
