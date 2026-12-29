# PocketCode (`pc`)

A lightweight, **zero-dependency** coding agent CLI built for **Termux on Android** — like Claude Code, using your own API keys, tuned for narrow mobile screens.

## Features

- **Zero dependencies** — pure Python 3 stdlib (instant install, no Rust/C compiler failures on Termux).
- **Bring your own API key** — Anthropic Claude, OpenRouter, OpenAI, Google Gemini, DeepSeek, Groq, Ollama/local, or any OpenAI-compatible endpoint.
- **Real streaming agent loop** — reads, writes, edits (with colored unified diff preview), lists, searches (`rg` with pure-Python fallback), and runs shell commands.
- **Mobile-first UI** — adapts to 40–60 column phone screens, compact badges, single-tap approvals (`y` / `n` / `a` / `s`).
- **Termux extras** — auto-detects Termux, prefers `$PREFIX/bin/bash`, integrates with `termux-clipboard-set/get` (plus OSC 52 fallback) and optional `termux-notification`.
- **Sessions & project memory** — auto-loads `POCKETCODE.md`, `CLAUDE.md`, or `AGENTS.md`, tracks token usage/cost, saves & resumes chats, and supports `/compact`.

## Install on Termux

```sh
pkg update && pkg install -y python git
# Optional but recommended on Termux:
pkg install -y ripgrep termux-api

git clone https://github.com/SyedRafidulcoder/pocketcode.git
cd pocketcode
chmod +x install.sh
./install.sh
```

Or install with pip:

```sh
pip install --no-build-isolation -e .
```

## Quick Start

```sh
# 1. Start right away (no API key needed for local commands!)
cd ~/my-project
pc

# 2. Whenever you want AI chat, add a key inside pc with /key or /setup:
pc setup

# 3. One-shot, piped commands, and quick resume
pc "explain this codebase"
pc "explain @src/main.py"
git diff | pc "review this diff for bugs"
pc -y "add unit tests for utils.py and run pytest"
pc -c    # resume most recent session in this repo

# 4. Wrappers for Claude Code, Codex CLI, and OpenCode CLI
pc wrappers
pc claude                    # interactive (or: pc claude "fix failing tests")
pc -y codex "review git diff"
pc -m openrouter/z-ai/glm-5.3:free opencode "explain app.py"
```

## External CLI Wrappers

Run `claude`, `codex`, or `opencode` directly from PocketCode (from the shell or via `/claude`, `/codex`, `/opencode` in the REPL) without needing a PocketCode API key:

- `pc wrappers` — check which CLIs are installed and see install commands.
- PocketCode flags before the wrapper name (`-m`, `--mode`, `-y`, `-c`, `-d`, `--json`) are mapped to the target CLI's flags.
- Flags or subcommands after the wrapper name pass straight through unchanged (e.g. `pc codex exec --json "audit"`).

## MCP Servers

Connect [Model Context Protocol](https://modelcontextprotocol.io) tool servers (stdio or Streamable HTTP):

```sh
pc mcp add fs -- npx -y @modelcontextprotocol/server-filesystem .
pc mcp add docs https://example.com/mcp -H 'Authorization: Bearer ${DOCS_TOKEN}'
pc mcp list
pc mcp remove fs
```

Inside the REPL use `/mcp` (also `/mcp reload`).

- Servers are saved in `~/.config/pocketcode/mcp.json`, using the common `mcpServers` format.
- A repo's `.mcp.json` is ignored until you run `pc mcp trust`, because it can run commands. Editing the file revokes trust.
- MCP tool calls ask for approval (except in `yolo` mode or after `a`lways) and are blocked in `plan` mode.
- Model API key variables are not passed to stdio servers unless listed under `env`.
- Tools only; resources, prompts and OAuth login are not supported. Servers that speak only the 2026-07-28 stateless protocol will not connect.

## Environment Variables (Alternative to `pc setup`)

| Provider | Env Var |
|---|---|
| Anthropic | `ANTHROPIC_API_KEY` |
| OpenRouter | `OPENROUTER_API_KEY` |
| OpenAI | `OPENAI_API_KEY` |
| Google Gemini | `GEMINI_API_KEY` |
| DeepSeek | `DEEPSEEK_API_KEY` |
| Groq | `GROQ_API_KEY` |
| Any / override | `POCKETCODE_API_KEY`, `POCKETCODE_PROVIDER`, `POCKETCODE_MODEL`, `POCKETCODE_BASE_URL` |

Keys saved by `pc setup` live at `~/.config/pocketcode/config.json` with `chmod 600`.

## Permission Modes

- `ask` *(default)* — read-only tools auto-run; edits and shell commands show a diff/command preview and ask `[y]es [n]o [a]lways [s]kip+note`.
- `auto` — file edits auto-run; shell commands still ask.
- `yolo` (`-y` / `--yes`) — all tools auto-run.
- `plan` — strictly read-only; model inspects and proposes a plan.

Switch anytime with `/mode plan`, `/mode ask`, `/mode auto`, or `/mode yolo`.

## Slash Commands & Shortcuts

| Command | Action |
|---|---|
| `!command` | Run a shell command directly *(no API key needed)* |
| `@file` / `@dir/` | Inline file or folder listing directly in a prompt |
| `Tab` | Autocomplete `/commands` and `@paths` |
| `/init` | Generate a tailored `POCKETCODE.md` *(no API key needed)* |
| `/memory [note]` | View or append rules to `POCKETCODE.md` / `CLAUDE.md` |
| `/review` | Focused AI code review of `git diff HEAD` |
| `/undo` | Roll back the last AI file edit or created file |
| `/todos` | Show the live multi-step task checklist |
| `/permissions [clear]` | View or reset session auto-approved tools |
| `/help` | Show commands |
| `/setup` | Open interactive provider & API key setup |
| `/key [id]` | Update API key securely |
| `/model [name]` | View or switch model |
| `/provider [id]` | Switch provider preset |
| `/mode [m]` | Switch permission mode |
| `/claude [p]` | Launch Claude Code CLI *(no PocketCode API key needed)* |
| `/codex [p]` | Launch Codex CLI *(no PocketCode API key needed)* |
| `/opencode [p]` | Launch OpenCode CLI *(no PocketCode API key needed)* |
| `/wrappers` | Show install status for wrapped CLIs |
| `/ls [path]` | List workspace files *(no API key needed)* |
| `/read <file> [a-b]` | Read file with line numbers *(no API key needed)* |
| `/grep <pat> [path]` | Search text in workspace *(no API key needed)* |
| `/run <command>` | Run shell command *(no API key needed)* |
| `/add <file>` | Attach file contents to next AI prompt |
| `/diff` | Show `git status -s` and `git diff --stat` |
| `/status` | Show provider, model, key source, tokens |
| `/cost` | Detailed token & estimated cost breakdown |
| `/compact` | Summarize history *(requires API key)* |
| `/save [name]` | Save current session *(auto-saves on exit)* |
| `/load <name>` | Resume a saved session *(or `pc -c` for latest)* |
| `/sessions` | List saved sessions |
| `/copy` | Copy last reply (`termux-clipboard-set` / OSC 52) |
| `/paste` | Send clipboard text as prompt |
| `/notify` | Toggle `termux-notification` on long tasks |
| `/banner` | Replay the pure-ASCII startup banner |
| `/clear` | Reset conversation |
| `/exit` | Quit (`Ctrl+D` also works) |

## Termux Tips

- **Keep Termux awake** for longer tasks: run `termux-wake-lock` (and `termux-wake-unlock` when done).
- **Save phone battery & tokens**: use `/compact` after big refactors, or switch to a cheaper/faster model mid-session with `/model`.
- **Extra keys row**: having `ESC`, `TAB`, `CTRL`, `UP`, `DOWN`, and `/` makes mobile coding effortless.

## Running Tests

```sh
python3 -m unittest discover -s tests -v
```

## Read access

On the first AI file read of a session, PocketCode asks whether the model may read the workspace only or the full device. Non-interactive runs are workspace only. `/permissions clear` asks again. Shell commands are not covered by this setting.

## License

MIT. See [LICENSE](LICENSE).
