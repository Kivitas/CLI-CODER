# Changelog

## v1.4.0 (2026-12-10)

One release carrying the whole Qwen Code / Claude Code CLI–style upgrade under
CLI CODER's own name: layered settings, approval modes, skills/agents/hooks,
MCP, themes, sessions/checkpoints (`settings.py`, `permissions.py`, `themes.py`,
`extend.py`) — plus the everyday surfaces: a grouped model catalog/picker,
an interactive options browser, status-line presets, built-in web
search/fetch (`webtools.py`), a reasoning system (`reasoning.py`) that makes
**smaller models think harder**, model roles, a task board, and Claude-style
`/doctor` + `/cost`. Everything from v1.3 keeps working: `.env`, providers,
`/code`, `/run`, and the module APIs the tests use (149 unit tests).

### Reasoning (small models think more)

- **Auto effort scaling** (`reasoning.py`, `/effort`): small/fast models
  (mini/nano/haiku/flash/small/…b) automatically run at `high` effort, balanced
  models at `medium`, flagships at `low`. Explicit `/effort <level>|auto` or
  `reasoning.effort` always wins. Provider mapping: OpenAI/xAI
  `reasoning_effort`, Anthropic extended-thinking budgets, Gemini
  `thinking_config`, OpenRouter `reasoning` object; unknown providers get
  nothing (request shape unchanged). `--effort` CLI flag.
- **`/think <task>`**: two-pass deep think — a reasoning pre-pass produces a
  plan, then the answer follows it. `/think on|off` (or `reasoning.thinkBeforeAnswer`,
  `--think`/`--no-think`) injects think-step-by-step instructions every turn;
  typing `think: <task>` in the REPL also works. Plan mode gets a dedicated
  read-only planning system prompt (`PLAN_SYSTEM_PROMPT`).
- Bare/one-shot sessions keep the original request shape byte-for-byte
  (generation kwargs only apply to interactive/tool sessions or explicit
  overrides), so every pinned fake-completion test still passes.

### Model selector & roles

- **Catalog + picker** (`config.py`): curated popular models per provider
  (40+ LiteLLM strings, each provider's default first). `/model` on a terminal
  opens a grouped picker (Recent first, per-provider groups with
  ready/not-set-up status and tier tags); paste a string, type to filter,
  Enter keeps current, `q` cancels. `/model recent`, `/model search <text>`,
  `/models <text>`.
- **Model roles** (Qwen Code parity): `model.fastModel`, `model.advisorModel`,
  `model.visionModel`, `model.imageModel`, `model.compactionModel` with
  `/model fast|advisor|vision|image|compaction [<name>]` (main model fallback
  via `config.model_for_role()`).

### Options browser & status line

- **`/options-ui`**: Settings-dialog-style categorized toggles for the
  friendly knobs (incl. the three reasoning keys); booleans flip, choices
  cycle, numbers prompt; saves to user settings and applies live. `/options`
  is an alias of `/settings`/`/config`.
- **Status-line presets & templates**: `ui.statusLinePreset`
  (`default`/`compact`/`detailed`/`minimal`) or a custom `ui.statusLine`
  template (`{model} {provider} {mode} {tokens} {cost} {cwd} {messages}
  {time} {turns} {session} {context} {theme}`). `/statusline`.
- **Themes**: `night`, `ocean`, `high-contrast` added to the built-ins.

### Web search & fetch

- **`web_search` tool + `/search <query>`** (`webtools.py`): backends
  DuckDuckGo HTML (keyless default), Brave, Tavily, Exa, SearXNG, custom JSON
  endpoint. `webSearch.backend: auto` prefers Tavily/Exa/Brave keys, then
  `$SEARXNG_URL`, then DuckDuckGo. Settings: `webSearch.enabled/backend/apiKey/endpoint/maxResults/maxPerSession/timeoutSeconds`
  (env: `CLI_CODER_WEB_SEARCH_BACKEND`, `CLI_CODER_WEB_SEARCH_KEY`,
  `SEARXNG_URL`, `CLI_CODER_SEARCH_ENDPOINT`). One deduped/formatted envelope,
  domain include/exclude, per-session cap (default 200, max 10000), friendly
  error envelope. `search_depth`/`topic`/`time_range` where supported.
- **`web_fetch` tool + `/fetch <url>`**: HTML→text with SSRF guard
  (http(s) only; loopback/private/link-local/credentialed refused).
  `webFetch.enabled/maxChars/timeoutSeconds`.
- Web tools are read-only: allowed in every mode except plan (hidden there),
  honoring `webSearch.enabled`/`webFetch.enabled` and `permissions.deny`.

### Claude Code parity

- **`/tasks`**: task board (`add`, `done`, `doing`, `pending`, `clear`) with
  `[ ]/[~]/[x]` rendering — also fed into `/context` and the status line.
- **`/doctor`**: diagnostics panel (providers, settings paths, web backend,
  MCP, memory, tools). **`/cost`**: session token/cost summary.
- **`/resume`**: numbered picker on a TTY, `/resume <number>` anywhere.
  **`/context`** shows budget % and effort/tasks. **`/diff`**: stat + per-file
  `+/-` detail. **`/info`**: size hint, effective effort, approval mode,
  web-search count.

### Base layer (v1.4)

- **Layered `settings.json`** (JSONC, `$VAR`/`${VAR}` interpolation): system
  defaults < user (`~/.cli-coder/settings.json`) < workspace
  (`.cli-coder/settings.json`, found by walking up) < system < env
  (`CLI_CODER_*`) < CLI flags. Keys: `general.*`, `model.*` (incl. roles),
  `model.generationConfig`, `reasoning.*`, `context.maxContextChars`,
  `tools.approvalMode`, `permissions.*`, `ui.*`, `webSearch.*`, `webFetch.*`,
  `memory.*`, `mcpServers`, `output.format`. See `settings.example.json`.
  `/settings` views/edits/saves; `/config` and `/options` are aliases.
- **Approval modes + permission rules** (`permissions.py`): `plan`
  (read-only), `default` (ask), `auto-edit`, `auto` (classifier model call,
  fails closed, destructive-command guardrail), `yolo`. Glob rules
  `permissions.allow/ask/deny` (e.g. `Bash(git status*)`, `Edit(src/**)`,
  `WebFetch`), checked deny > ask > allow > mode. `/approval-mode`, `/plan`,
  `--approval-mode`, `--yolo`, `--allowed-tools`, `--effort`, `--think`.
- **Tool-calling chat loop**: built-in tools (`read_file`, `write_file`,
  `edit`, `run_shell_command`, `web_search`, `web_fetch`) + MCP tools offered
  when enabled (interactive REPL / `--yolo` / MCP connected); plain one-shot
  chat stays tool-less.
- **Memory files**: `CLI_CODER.md`, `AGENTS.md`, `.cli-coder/CLI_CODER.local.md`,
  `~/.cli-coder/personal/CLI_CODER.md`, opt-in team memory, `@path` references
  expanded. `/init`, `/memory [refresh]`, `/remember`, `/forget`.
- **Skills, custom commands, agents, extensions**: `.cli-coder/skills/<name>/SKILL.md`
  (run `/<name>`), `.cli-coder/commands/<name>.md` (`$ARGUMENTS`),
  `.cli-coder/agents/` + built-in `general-purpose`/`Explore`/`Plan` (run
  `@<name> <task>`, `/fork`), extensions via `extension.json` (`/extensions`).
- **Hooks**: `hooks.json` lifecycle hooks (`SessionStart`, `UserPromptSubmit`,
  `PreToolUse`, `PostToolUse`, `Stop`, `PreCompact`); non-zero exit blocks.
- **MCP client** (`extend.MCPClient`): stdio JSON-RPC servers from
  `mcpServers`; tools exposed as `mcp__<server>__<tool>`, approval-gated.
- **Themes**: `default`, `dark`, `light`, `mono`, `solarized`, `night`,
  `ocean`, `high-contrast` + custom `~/.cli-coder/themes/<name>.json`.
  `/theme`, `ui.theme`, `--theme`.
- **REPL upgrades** (prompt_toolkit): persistent history (`~/.cli-coder/history`),
  `/`+`@` completion, multiline (Alt+Enter / Ctrl+J), vim mode, status line,
  `!cmd` shell prefix, `@file` mentions inlined, `@agent` dispatch,
  `think: <task>` prefix.
- **Sessions & checkpoints**: auto-save to
  `~/.cli-coder/projects/<cwd>/sessions/*.jsonl`; `/resume`, `/continue`,
  `--resume`, `--continue`; `/rename`/`/tag`, `/branch`, `/rewind`/`/rollback`,
  `/delete`; checkpoints in `.cli-coder/checkpoints/` with `/restore`.
- **History/context tools**: `/compress` (+`/summarize`), `/compress-fast`,
  `/summary [path]`, `/export [md|json|jsonl]`, `/context`, `/diff`,
  `/tasks`, `/cost`, `/doctor`.
- **Headless mode**: `-p/--prompt`, `-o/--output-format text|json|stream-json`,
  `--include-partial-messages`, `--system-prompt`, `--append-system-prompt`,
  `--output-style`, `--model`, `--max-session-turns`, `--max-wall-time`,
  `--include-directories`, `--safe-mode`, `--bare`, `--debug`,
  `--allowed-tools`, `--effort`, `--think`/`--no-think`.
- **Output styles & language**: built-in `Concise`/`Proactive`/`Explanatory`/
  `Learning` + custom `output-styles/<name>.md`; `/output-style`,
  `/language ui|output`, `/effort`, `/think`.
- **Tests**: 149 unit tests (`tests/test_main.py`,
  `tests/test_settings_extensions.py`, `tests/test_v15.py`, `tests/test_v4.py`)
  and an offline smoke script (`test-manual.py`, 91 checks, no API key needed).

### Changed
- `Session` gains settings/approval/theme/skills/agents/hooks/MCP/session
  fields plus `effort`, `recent_models`, `web_search_count`, `show_thinking`,
  `think_before_answer`, `tasks`; `build_messages` uses the effective system
  prompt (override + memory + style + language + plan/think instructions for
  settings-aware sessions) while preserving exact budget/`dropped` semantics.
- `requirements.txt` adds `prompt-toolkit>=3.0`.

## v1.3.0 (2026-10-13)

### Added
- **Markdown rendering** for streamed replies (headings, lists, code blocks), via `rich`.
- **Token and cost tracking**: each reply shows its token count and cost; `/info` shows session totals.
- **Context budget**: older messages are left out of each request once the budget is reached (`CLI_CODER_CONTEXT_CHARS`, default 120000). Nothing is deleted from `/history` or `/save`.
- `/retry` regenerates the last reply.
- `/copy` copies the last reply to the clipboard (Windows `clip`, macOS `pbcopy`, Linux `xclip`/`wl-copy`).
- `/models` lists the default model for each provider.
- `/system clear` removes the system prompt.
- **One-shot mode**: `python main.py "question"` prints one answer and exits. `python main.py --version` prints the version.
- `/hermes` asks for confirmation before downloading and running its installer, and checks that `hermes.exe` exists afterwards.
- Unit tests (`python -m unittest`) and linting (`ruff check .`).
- GitHub Actions CI on Windows and Ubuntu, Python 3.12 and 3.13.
- Dependabot, issue and pull request templates, and `SECURITY.md`.

### Added (providers)
- **xAI (Grok)** (`XAI_API_KEY`), **OpenRouter** (`OPENROUTER_API_KEY`) and **Ollama** (local, no key; `OLLAMA_API_BASE`) join OpenAI, Anthropic, Gemini, Groq and Mistral.
- Setup and `/key` work for all eight providers. Ollama asks for the server address instead of a key.
- `/models` shows each provider's default model and whether it is set up.
- A test checks that every default model resolves through LiteLLM, so a broken model route fails CI.

### Changed
- Default models: OpenAI `openai/gpt-5.6` (was `gpt-4o`), Anthropic `anthropic/claude-sonnet-5-5` (was `claude-sonnet-4-20250514`), xAI `xai/grok-4.6`, OpenRouter `openrouter/openrouter/auto`, Ollama `ollama_chat/llama3.2`, Groq `groq/openai/gpt-oss-120b` (was `llama3-70b-8192`, which is not in LiteLLM's model list).
- `/code` runs mini-swe-agent with `--exit-immediately`, so it exits when the task finishes and the change summary appears straight away.
- `/code` looks for mini-swe-agent next to the running Python first, so running from source works without the launcher.
- `requirements.txt` pins `mini-swe-agent==2.4.6` (the release `patch_deps.py` is written for) and keeps `litellm==1.82.6`. Both pins are documented in the file.
- `/info` shows only the last four characters of each API key.
- Output is UTF-8 even when redirected or piped on Windows.
- `/ls` shows the rest of the listing when one entry is a broken symlink.
- `/read` skips folders when a glob matches them.

### Fixed
- **`/code` could fail when the agent finished.** The Windows patch set `prompt_session` to `None`, but mini-swe-agent calls `.prompt()` on it for the completion prompt. The patch now creates the session lazily and forwards calls to it.
- **The Windows patch removed agent settings.** The YAML rewrite also deleted `step_limit`, `cost_limit` and `mode` under `agent:`. It now replaces only the example block.
- `/info` always showed 0 tokens.
- `/key` set the default model of the first saved key rather than the provider you picked.
- An empty API key was accepted during setup. Setup now asks again.
- `/run`: the timeout was not enforced while output was streaming, Ctrl+C during a command closed the whole app, and on Linux/macOS only the shell was killed, not the command it ran. Timeouts and Ctrl+C now stop the whole command.

### Upgrade notes
- If you built the launcher before v1.3.0, delete the `.env_cli` folder and run `cli_coder.cmd` again. That rebuilds the environment with the pinned versions and the fixed patches.
- Your `.env` file and chat history are not affected.

## v1.2.0 (2026-09-04)

### Features
- **Hermes Agent Integration**: Added `/hermes` command to auto-install and launch the self-improving Hermes Agent from Nous Research.

## v1.1.0 (2026-07-19)

### Features
- Interactive AI chat with streaming responses
- Coding agent via `mini-swe-agent` (`/code`)
- Multi-provider support out of the box (OpenAI, Anthropic, Gemini, Groq, Mistral)
- File operations: `/ls`, `/read`, `/tree`, `/cwd`
- Shell command execution: `/run`
- Chat management: `/system`, `/history`, `/save`, `/clear`
- Config management: `/model`, `/key`, `/info`, `/reset`
- File change tracking and diff reporting after coding agent runs
- Chat context automatically passed to coding agent
- Zero-setup environment: `cli_coder.cmd` automatically downloads Python/`uv` and creates an isolated venv.

### Enhancements & Bug Fixes (v1.1.0)
- **Smart Code Routing**: `/code analyse`, `/code summarize`, etc., bypass the SWE agent and use a fast reading path to prevent API rate limits.
- **Dedicated Summaries**: Added `/analyze` command.
- **Windows SWE Patching**: Automatically intercepts and rewrites the internal agent prompt (`mini.yaml`) to replace Unix instructions (`sed`, `cat`) with Windows CMD instructions, dramatically reducing agent failure loops.
