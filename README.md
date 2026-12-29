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
# 1. Interactive setup (hidden API key input, saved chmod 600 to ~/.config/pocketcode/config.json)
pc setup

# 2. Start interactive coding session in any repo
cd ~/my-project
pc

# 3. One-shot & piped commands
pc "explain this codebase"
git diff | pc "review this diff for bugs"
pc -y "add unit tests for utils.py and run pytest"
```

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

## Slash Commands

| Command | Action |
|---|---|
| `/help` | Show commands |
| `/model [name]` | View or switch model |
| `/provider [id]` | Switch provider preset |
| `/key [id]` | Update API key securely |
| `/mode [m]` | Switch permission mode |
| `/add <file>` | Attach file contents to next prompt |
| `/diff` | Show `git status -s` and `git diff --stat` |
| `/status` | Show provider, model, key source, tokens |
| `/cost` | Detailed token & estimated cost breakdown |
| `/compact` | Summarize history to reduce token usage |
| `/save [name]` | Save current session |
| `/load <name>` | Resume a saved session |
| `/sessions` | List saved sessions |
| `/copy` | Copy last reply (`termux-clipboard-set` / OSC 52) |
| `/paste` | Send clipboard text as prompt |
| `/notify` | Toggle `termux-notification` on long tasks |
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
