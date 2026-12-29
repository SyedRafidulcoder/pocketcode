"""CLI entrypoint, interactive REPL, setup wizard, and slash commands."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Tuple

from . import __version__
from .agent import Agent
from .config import (
    PROVIDERS,
    VALID_EFFORTS,
    VALID_MODES,
    Config,
    config_path,
    history_path,
    is_termux,
    load_config,
)
from .mcp import MCPManager, run_command as run_mcp_command
from .providers import ProviderError
from .session import (
    Session,
    find_instruction_file,
    generate_init_file,
    last_session_name,
    list_sessions,
)
from .tools import execute_tool
from .ui import UI
from .wrappers import WRAPPERS, format_wrappers_status, run_wrapper, split_wrapper_argv

try:
    import readline
except ImportError:  # pragma: no cover
    readline = None  # type: ignore


_SLASH_COMMANDS = (
    "/help", "/setup", "/key", "/model", "/provider", "/mode",
    "/task", "/persistent", "/effort",
    "/claude", "/codex", "/opencode", "/wrappers", "/mcp",
    "/init", "/memory", "/todos", "/undo", "/review", "/permissions",
    "/ls", "/read", "/grep", "/run", "/add", "/diff",
    "/status", "/cost", "/compact", "/save", "/load", "/sessions",
    "/copy", "/paste", "/notify", "/banner", "/clear", "/exit",
)


_AT_MENTION_RE = re.compile(r"(?<!\S)@([A-Za-z0-9._/\\-]+)")


def _mask_key(key: Optional[str]) -> str:
    if not key:
        return "(not set)"
    if len(key) <= 10:
        return "*" * len(key)
    return f"{key[:4]}...{key[-4:]}"


def _setup_readline(workspace: Optional[Path] = None) -> None:
    if readline is None:
        return
    hpath = history_path()
    try:
        hpath.parent.mkdir(parents=True, exist_ok=True)
        if hpath.exists():
            readline.read_history_file(str(hpath))
        readline.set_history_length(300)
    except OSError:
        pass

    ws = workspace.resolve() if workspace else Path.cwd().resolve()

    def completer(text: str, state: int) -> Optional[str]:
        matches: List[str] = []
        if text.startswith("/"):
            matches = [c + " " for c in _SLASH_COMMANDS if c.startswith(text)]
        elif text.startswith("@"):
            partial = text[1:]
            base = ws / partial
            if partial.endswith("/") and base.is_dir():
                parent, prefix = base, ""
                rel_prefix = partial
            else:
                parent = base.parent if partial else ws
                prefix = base.name if partial else ""
                rel_prefix = str(Path(partial).parent) + "/" if "/" in partial else ""
            if parent.is_dir():
                try:
                    for child in sorted(parent.iterdir(), key=lambda p: p.name.lower()):
                        if child.name.startswith(".") and not prefix.startswith("."):
                            continue
                        if child.name in ("__pycache__", "node_modules", ".git"):
                            continue
                        if child.name.startswith(prefix):
                            suffix = "/" if child.is_dir() else ""
                            matches.append(f"@{rel_prefix}{child.name}{suffix}")
                except OSError:
                    pass
        return matches[state] if state < len(matches) else None

    try:
        readline.set_completer_delims(" \t\n")
        readline.set_completer(completer)
        readline.parse_and_bind("tab: complete")
    except (AttributeError, OSError):
        pass


def _save_readline() -> None:
    if readline is None:
        return
    try:
        hpath = history_path()
        hpath.parent.mkdir(parents=True, exist_ok=True)
        readline.write_history_file(str(hpath))
    except OSError:
        pass


def expand_at_mentions(text: str, workspace: Path) -> Tuple[str, List[str]]:
    """Expand inline @file or @dir/ tokens into context blocks appended to prompt."""
    seen: set[str] = set()
    blocks: List[str] = []
    attached: List[str] = []
    ws = workspace.resolve()

    for match in _AT_MENTION_RE.finditer(text):
        rel = match.group(1).rstrip(".,;:!?)")
        if not rel or rel in seen:
            continue
        candidate = (ws / rel).resolve()
        if not candidate.exists():
            continue
        seen.add(rel)
        if candidate.is_file():
            try:
                content = candidate.read_text(encoding="utf-8", errors="replace")
                if len(content) > 12000:
                    content = content[:12000] + "\n... [truncated]"
                blocks.append(f'<file path="{rel}">\n{content}\n</file>')
                attached.append(rel)
            except OSError:
                continue
        elif candidate.is_dir():
            res = execute_tool("list_files", {"path": rel, "depth": 2, "limit": 80}, ws)
            if not res.is_error:
                blocks.append(f'<directory path="{rel}">\n{res.content}\n</directory>')
                attached.append(rel.rstrip("/") + "/")

    if not blocks:
        return text, []
    return "\n\n".join(blocks) + "\n\n" + text, attached


def _prompt_str(ui: UI) -> str:
    if ui.color:
        # Wrap ANSI sequences with \001/\002 so readline calculates cursor width accurately on mobile.
        return "\001\033[1;36m\002>\001\033[0m\002 "
    return "> "


def _short_cwd(workspace: Path) -> str:
    home = str(Path.home())
    full = str(workspace.resolve())
    if full.startswith(home):
        return "~" + full[len(home):]
    return full


def _format_cost(session: Session) -> str:
    if session.input_tokens == 0 and session.output_tokens == 0:
        return "$0.00"
    approx = "" if session.cost_complete else "+"
    return f"${session.estimated_cost:.4f}{approx}"


def _has_ai_key(config: Config) -> bool:
    preset = config.preset()
    return (not preset.requires_key) or bool(config.resolve_api_key())


def _missing_key_message(config: Config, feature: str = "AI chat") -> str:
    preset = config.preset()
    return (
        f"API key required for {feature} ({config.provider}). "
        f"Run `/key` (or `/setup`), or set {preset.env_var}."
    )


def _help_text(ui: UI) -> str:
    cmds = [
        ("/help", "Show this help"),
        ("!cmd", "Run shell command directly"),
        ("@file", "Inline file or @dir/ in prompt"),
        ("/init", "Generate POCKETCODE.md for repo"),
        ("/memory [note]", "View or append project rules"),
        ("/review", "AI code review of git diff"),
        ("/undo", "Undo last AI file edit"),
        ("/todos", "Show current task checklist"),
        ("/permissions", "View or clear allowed tools"),
        ("/setup", "Open provider & API key setup"),
        ("/key [id]", "Set or update API key"),
        ("/model [name]", "Show or switch model"),
        ("/provider [id]", "Switch provider"),
        ("/mode [m]", "ask | auto | yolo | plan | task"),
        ("/task [goal]", "Toggle task mode or run task"),
        ("/persistent", "Auto-save & resume session"),
        ("/effort [lvl]", "none | low | medium | high"),
        ("/claude [p]", "Launch Claude Code CLI"),
        ("/codex [p]", "Launch Codex CLI"),
        ("/opencode [p]", "Launch OpenCode CLI"),
        ("/wrappers", "List CLI wrapper status"),
        ("/mcp [cmd]", "Manage MCP servers"),
        ("/ls [path]", "List workspace files (offline)"),
        ("/read <f> [a-b]", "Read file with line numbers"),
        ("/grep <pat> [p]", "Search text in workspace"),
        ("/run <cmd>", "Run shell command (offline)"),
        ("/add <file>", "Attach file to next AI prompt"),
        ("/diff", "Show git status & short diff"),
        ("/status", "Provider, model, mode, tokens"),
        ("/cost", "Token & estimated cost details"),
        ("/compact", "Summarize history (needs API key)"),
        ("/save [name]", "Save conversation session"),
        ("/load <name>", "Resume a saved session"),
        ("/sessions", "List saved sessions"),
        ("/copy", "Copy last reply to clipboard"),
        ("/paste", "Use clipboard text as prompt"),
        ("/notify", "Toggle termux-notification"),
        ("/banner", "Show ASCII art banner"),
        ("/clear", "Clear conversation history"),
        ("/exit", "Quit PocketCode"),
    ]
    lines = [ui.bold("Commands (Tab completes /cmds & @files)")]
    for cmd, desc in cmds:
        lines.append(f"  {ui.cyan(cmd.ljust(16))} {ui.dim(desc)}")
    return "\n".join(lines)


def run_setup_wizard(config: Config, ui: UI) -> bool:
    """Interactive mobile-friendly API key & provider setup."""
    ui.rule()
    ui.write_line(ui.bold("PocketCode Setup"))
    ui.write_line(ui.dim(f"Config will be saved to {config_path()} (chmod 600)"))
    ui.write_line()

    names = list(PROVIDERS.keys())
    for idx, name in enumerate(names, 1):
        preset = PROVIDERS[name]
        marker = " *" if name == config.provider else ""
        free_tag = " [free]" if preset.free_models else ""
        key_state = " [key set]" if config.resolve_api_key(name) else ""
        ui.write_line(f"  {ui.cyan(str(idx))}. {preset.label}{ui.green(free_tag)}{ui.green(marker)}{ui.dim(key_state)}")

    ui.write_line()
    try:
        choice = input(f"Pick provider [1-{len(names)}] (default {config.provider}): ").strip()
    except (EOFError, KeyboardInterrupt):
        ui.write_line()
        return False

    if not choice:
        selected = config.provider if config.provider in PROVIDERS else "anthropic"
    elif choice.isdigit() and 1 <= int(choice) <= len(names):
        selected = names[int(choice) - 1]
    elif choice.lower() in PROVIDERS:
        selected = choice.lower()
    else:
        ui.error(f"Unknown provider choice: {choice}")
        return False

    preset = PROVIDERS[selected]
    config.provider = selected

    # Base URL prompt for custom / ollama or optional override
    if selected in ("custom", "ollama"):
        cur_url = config.resolve_base_url(selected)
        try:
            url_in = input(f"Base URL [{cur_url}]: ").strip()
        except (EOFError, KeyboardInterrupt):
            ui.write_line()
            return False
        if url_in:
            config.base_urls[selected] = url_in.rstrip("/")

    # API key prompt (hidden input)
    existing_key = config.resolve_api_key(selected)
    if preset.requires_key or selected in ("custom",):
        hint = f" (Enter keeps {_mask_key(existing_key)})" if existing_key else f" ({preset.env_var})"
        if not preset.requires_key:
            hint = " (optional, Enter to skip)"
        try:
            new_key = getpass.getpass(f"API key{hint}: ").strip()
        except (EOFError, KeyboardInterrupt):
            ui.write_line()
            return False
        if new_key:
            config.api_keys[selected] = new_key
        elif not existing_key and preset.requires_key:
            ui.warn("No API key saved. You can run `pc setup` again or export the env var.")

    # Model selection
    ui.write_line()
    if preset.suggested_models:
        ui.write_line(ui.dim("Suggested models:"))
        for i, m in enumerate(preset.suggested_models, 1):
            badge = f" {ui.green('[free]')}" if m in preset.free_models else ""
            ui.write_line(f"  {ui.cyan(str(i))}. {m}{badge}")
    default_model = preset.default_model
    try:
        m_in = input(f"Model name or # [{default_model}]: ").strip()
    except (EOFError, KeyboardInterrupt):
        ui.write_line()
        return False
    if not m_in:
        config.model = default_model
    elif m_in.isdigit() and preset.suggested_models and 1 <= int(m_in) <= len(preset.suggested_models):
        config.model = preset.suggested_models[int(m_in) - 1]
    else:
        config.model = m_in

    # Notify preference on Termux
    if is_termux():
        try:
            n_in = input("Enable Termux notifications when long tasks finish? [y/N]: ").strip().lower()
            config.notify_on_done = n_in in ("y", "yes")
        except (EOFError, KeyboardInterrupt):
            pass

    saved_to = config.save()
    ui.write_line()
    ui.success(f"Saved config to {saved_to}")
    ui.info(f"Active: {config.provider} / {config.model}")
    ui.rule()
    return True


def _show_git_diff(workspace: Path, ui: UI) -> None:
    try:
        status = subprocess.run(
            ["git", "status", "-s"],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if status.returncode != 0:
            ui.warn("Not a git repository.")
            return
        diff = subprocess.run(
            ["git", "diff", "--stat"],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if not status.stdout.strip() and not diff.stdout.strip():
            ui.info("Working tree clean.")
            return
        if status.stdout.strip():
            ui.write_line(ui.bold("Status:"))
            ui.write_line(status.stdout.rstrip())
        if diff.stdout.strip():
            ui.write_line(ui.bold("Diff stat:"))
            ui.write_line(diff.stdout.rstrip())
    except (OSError, subprocess.SubprocessError) as e:
        ui.error(f"git error: {e}")


def _show_status(agent: Agent, ui: UI) -> None:
    cfg = agent.config
    s = agent.session
    src = cfg.key_source()
    ui.write_line(f"provider : {cfg.provider} ({cfg.preset().protocol})")
    ui.write_line(f"model    : {cfg.model}")
    ui.write_line(f"base_url : {cfg.resolve_base_url()}")
    ui.write_line(f"api_key  : {_mask_key(cfg.resolve_api_key())} [{src}]")
    ui.write_line(f"mode     : {cfg.mode}")
    ui.write_line(f"effort   : {cfg.reasoning_effort}")
    ui.write_line(f"persist  : {cfg.persistent}")
    if s.active_task:
        ui.write_line(f"task     : {s.active_task}")
    ui.write_line(f"stream   : {cfg.stream}")
    ui.write_line(f"notify   : {cfg.notify_on_done}")
    ui.write_line(f"dir      : {_short_cwd(agent.workspace)}")
    ui.write_line(f"turns    : {s.turns} ({len(s.messages)} msgs)")
    ui.write_line(f"tokens   : in={s.input_tokens:,} out={s.output_tokens:,}")
    ui.write_line(f"est cost : {_format_cost(s)}")


def _show_cost(agent: Agent, ui: UI) -> None:
    s = agent.session
    cfg = agent.config
    rates = cfg.estimate_cost(cfg.model, 1_000_000, 0)
    rates_out = cfg.estimate_cost(cfg.model, 0, 1_000_000)
    ui.write_line(f"model    : {cfg.model}")
    ui.write_line(f"input    : {s.input_tokens:,} tokens")
    ui.write_line(f"output   : {s.output_tokens:,} tokens")
    ui.write_line(f"total    : {s.input_tokens + s.output_tokens:,} tokens")
    if rates is not None and rates_out is not None:
        ui.write_line(f"rate/1M  : ${rates:.2f} in / ${rates_out:.2f} out")
    else:
        ui.write_line("rate/1M  : unknown (add pricing override in config.json)")
    ui.write_line(f"est cost : {_format_cost(s)}")


def _handle_slash(
    line: str, agent: Agent, ui: UI, pending_attachments: List[str]
) -> Tuple[bool, Optional[str]]:
    """Process a slash command.

    Returns (handled, prompt_to_send).
    If prompt_to_send is '__EXIT__', exit REPL.
    """
    parts = line.split(None, 1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("/exit", "/quit", "/q"):
        return True, "__EXIT__"
    if cmd in ("/help", "/h", "/?"):
        ui.write_line(_help_text(ui))
        return True, None
    if cmd == "/clear":
        agent.session.clear()
        agent.always_allowed.clear()
        agent.read_scope = None
        pending_attachments.clear()
        ui.success("Conversation cleared.")
        return True, None
    if cmd == "/status":
        _show_status(agent, ui)
        return True, None
    if cmd == "/cost":
        _show_cost(agent, ui)
        return True, None
    if cmd == "/diff":
        _show_git_diff(agent.workspace, ui)
        return True, None
    if cmd == "/model":
        if not arg:
            preset = agent.config.preset()
            ui.info(f"Current model: {agent.config.model}")
            if preset.suggested_models:
                labels = [
                    f"{m} (free)" if m in preset.free_models else m
                    for m in preset.suggested_models
                ]
                ui.write_line(ui.dim("  Suggested: " + ", ".join(labels)))
        else:
            agent.config.model = arg
            agent.config.save()
            ui.success(f"Model set to {arg}")
        return True, None
    if cmd == "/provider":
        if not arg:
            ui.info(f"Current provider: {agent.config.provider}")
            for name, p in PROVIDERS.items():
                has_key = "key ok" if agent.config.resolve_api_key(name) else ("no key needed" if not p.requires_key else "no key")
                ui.write_line(f"  {ui.cyan(name.ljust(12))} {ui.dim(has_key)}")
        else:
            target = arg.lower()
            if target not in PROVIDERS:
                ui.error(f"Unknown provider '{target}'. Options: {', '.join(PROVIDERS)}")
            else:
                agent.config.provider = target
                agent.config.model = PROVIDERS[target].default_model
                agent.config.save()
                ui.success(f"Switched to {target} / {agent.config.model}")
                if PROVIDERS[target].requires_key and not agent.config.resolve_api_key(target):
                    ui.warn(f"No API key set for {target}. Run /key {target}")
        return True, None
    if cmd == "/key":
        target = arg.lower() if arg else agent.config.provider
        if target not in PROVIDERS:
            ui.error(f"Unknown provider '{target}'.")
            return True, None
        try:
            new_key = getpass.getpass(f"API key for {target}: ").strip()
        except (EOFError, KeyboardInterrupt):
            ui.write_line()
            return True, None
        if not new_key:
            ui.warn("Unchanged.")
            return True, None
        agent.config.api_keys[target] = new_key
        agent.config.save()
        ui.success(f"Saved key for {target} ({_mask_key(new_key)})")
        return True, None
    if cmd == "/mode":
        opts = ", ".join(VALID_MODES)
        if not arg:
            ui.info(f"Mode: {agent.config.mode} (options: {opts})")
        elif arg.lower() in VALID_MODES:
            agent.config.mode = arg.lower()
            agent.sync_and_save()
            ui.success(f"Mode set to {agent.config.mode}")
        else:
            ui.error(f"Invalid mode. Choose: {opts}")
        return True, None
    if cmd == "/task":
        low = arg.lower()
        if not arg:
            if agent.config.mode == "task":
                prev = getattr(agent, "_prev_mode", "ask")
                agent.config.mode = prev if prev != "task" else "ask"
                agent.sync_and_save()
                ui.success(f"Task mode OFF (back to {agent.config.mode}).")
            else:
                agent._prev_mode = agent.config.mode  # type: ignore[attr-defined]
                agent.config.mode = "task"
                agent.sync_and_save()
                ui.success("Task mode ON (focused multi-step edits, auto-approve writes, higher step limit).")
            return True, None
        if low == "on":
            if agent.config.mode != "task":
                agent._prev_mode = agent.config.mode  # type: ignore[attr-defined]
            agent.config.mode = "task"
            agent.sync_and_save()
            ui.success("Task mode ON.")
            return True, None
        if low in ("off", "stop", "done", "clear"):
            prev = getattr(agent, "_prev_mode", "ask")
            agent.config.mode = prev if prev != "task" else "ask"
            agent.session.active_task = ""
            agent.sync_and_save()
            ui.success(f"Task mode OFF (back to {agent.config.mode}).")
            return True, None
        if low == "status":
            ui.write_line(f"task mode : {'ON' if agent.config.mode == 'task' else 'OFF'}")
            ui.write_line(f"active    : {agent.session.active_task or '(none)'}")
            ui.show_todos(agent.session.todos)
            return True, None
        if not _has_ai_key(agent.config):
            ui.warn(_missing_key_message(agent.config, "/task"))
            return True, None
        if agent.config.mode != "task":
            agent._prev_mode = agent.config.mode  # type: ignore[attr-defined]
        agent.config.mode = "task"
        agent.session.active_task = arg
        agent.sync_and_save()
        ui.info(f"Task mode ON: {arg}")
        return True, arg
    if cmd == "/persistent":
        low = arg.lower()
        if low == "status":
            ui.write_line(f"persistent : {'ON' if agent.config.persistent else 'OFF'}")
            ui.write_line(f"session    : {agent.session.name or '(unsaved)'}")
            ui.write_line(f"turns      : {agent.session.turns} ({len(agent.session.messages)} msgs)")
            ui.write_line(f"mode       : {agent.config.mode}")
            if agent.session.active_task:
                ui.write_line(f"task       : {agent.session.active_task}")
            return True, None
        if not low:
            target = not agent.config.persistent
        elif low in ("on", "true", "1"):
            target = True
        elif low in ("off", "false", "0"):
            target = False
        else:
            ui.error("Usage: /persistent [on | off | status]")
            return True, None
        agent.config.persistent = target
        agent.config.mode = agent.config.mode
        agent.config.save()
        if target:
            saved = agent.sync_and_save()
            name_note = f" (session '{saved.stem}')" if saved else ""
            ui.success(f"Persistent mode ON{name_note}. Auto-saving after every step and auto-resuming on start.")
        else:
            ui.success("Persistent mode OFF.")
        return True, None
    if cmd == "/effort":
        opts = ", ".join(VALID_EFFORTS)
        if not arg:
            ui.info(f"Reasoning effort: {agent.config.reasoning_effort} (options: {opts})")
        elif arg.lower() in VALID_EFFORTS:
            agent.config.reasoning_effort = arg.lower()
            agent.config.save()
            ui.success(f"Reasoning effort set to {agent.config.reasoning_effort}")
        else:
            ui.error(f"Invalid effort. Choose: {opts}")
        return True, None
    if cmd == "/notify":
        agent.config.notify_on_done = not agent.config.notify_on_done
        agent.config.save()
        ui.success(f"Notifications {'ON' if agent.config.notify_on_done else 'OFF'}")
        return True, None
    if cmd == "/banner":
        ui.banner(version=__version__, termux=is_termux())
        return True, None
    if cmd == "/init":
        target = agent.workspace / "POCKETCODE.md"
        if target.exists() and arg.lower() != "force":
            ui.warn("POCKETCODE.md already exists. Run `/init force` to overwrite or `/memory` to view/edit.")
            return True, None
        created = generate_init_file(agent.workspace)
        ui.success(f"Created {created.name}. Edit it or append rules with `/memory <note>`.")
        return True, None
    if cmd == "/memory":
        inst = find_instruction_file(agent.workspace)
        if not arg:
            if not inst:
                ui.info("No POCKETCODE.md / CLAUDE.md / AGENTS.md yet. Run `/init` or `/memory <note>`.")
            else:
                ui.write_line(ui.bold(f"{inst.name}:"))
                try:
                    ui.write_line(inst.read_text(encoding="utf-8", errors="replace").rstrip())
                except OSError as e:
                    ui.error(str(e))
            return True, None
        target = inst or (agent.workspace / "POCKETCODE.md")
        try:
            existing = target.read_text(encoding="utf-8", errors="replace") if target.exists() else "# Project Memory\n"
            sep = "" if existing.endswith("\n") else "\n"
            target.write_text(f"{existing}{sep}- {arg}\n", encoding="utf-8")
            ui.success(f"Saved note to {target.name}.")
        except OSError as e:
            ui.error(str(e))
        return True, None
    if cmd == "/todos":
        ui.show_todos(agent.session.todos)
        return True, None
    if cmd == "/undo":
        ok, msg = agent.undo_last_edit()
        if ok:
            ui.success(msg)
        else:
            ui.warn(msg)
        return True, None
    if cmd == "/permissions":
        if arg.lower() == "clear":
            agent.always_allowed.clear()
            agent.read_scope = None
            agent.sync_and_save()
            ui.success("Cleared session auto-approvals.")
        else:
            ui.write_line(f"mode    : {agent.config.mode}")
            allowed = ", ".join(sorted(agent.always_allowed)) if agent.always_allowed else "(none)"
            ui.write_line(f"allowed : {allowed}")
            ui.write_line(f"reads   : {agent.read_scope or 'not chosen yet'}")
            ui.write_line(ui.dim("Use `/permissions clear` to reset session approvals."))
        return True, None
    if cmd == "/review":
        if not _has_ai_key(agent.config):
            ui.warn(_missing_key_message(agent.config, "/review"))
            return True, None
        try:
            diff_proc = subprocess.run(
                ["git", "diff", "HEAD"],
                cwd=agent.workspace,
                capture_output=True,
                text=True,
                timeout=10,
            )
            diff_text = diff_proc.stdout.strip()
            if diff_proc.returncode != 0:
                ui.warn("Not a git repository (or no commits yet).")
                return True, None
            if not diff_text:
                ui.info("No uncommitted changes to review.")
                return True, None
            if len(diff_text) > 14000:
                diff_text = diff_text[:14000] + "\n... [diff truncated]"
            prompt = (
                "Review this git diff for bugs, edge cases, security issues, and regressions. "
                "Keep findings concise and prioritized.\n\n"
                f"```diff\n{diff_text}\n```"
            )
            return True, prompt
        except (OSError, subprocess.SubprocessError) as e:
            ui.error(f"git error: {e}")
            return True, None
    if cmd == "/setup":
        run_setup_wizard(agent.config, ui)
        return True, None
    if cmd == "/mcp":
        try:
            toks = shlex.split(arg)
        except ValueError as e:
            ui.error(str(e))
            return True, None
        if agent.mcp is None:
            agent.mcp = MCPManager(agent.workspace)
        run_mcp_command(toks, agent.mcp, ui)
        return True, None
    if cmd == "/wrappers":
        ui.write_line(format_wrappers_status(ui))
        return True, None
    if cmd.lstrip("/") in WRAPPERS:
        wname = cmd.lstrip("/")
        spec = WRAPPERS[wname]
        extra: List[str] = []
        if arg:
            try:
                toks = shlex.split(arg)
            except ValueError:
                toks = arg.split()
            if toks and (toks[0].startswith("-") or toks[0] in spec.subcommands):
                extra = toks
            else:
                extra = [arg]
        mode_arg = agent.config.mode if agent.config.mode != "ask" else None
        rc = run_wrapper(wname, agent.workspace, ui, extra_args=extra, mode=mode_arg)
        if rc not in (0, 127, 130):
            ui.warn(f"{spec.label} exited with code {rc}.")
        return True, None
    if cmd == "/ls":
        res = execute_tool("list_files", {"path": arg or ".", "depth": 2}, agent.workspace)
        if res.is_error:
            ui.error(res.content)
        else:
            ui.write_line(res.content)
        return True, None
    if cmd == "/read":
        if not arg:
            ui.error("Usage: /read <file> [start-end]")
            return True, None
        try:
            toks = shlex.split(arg)
        except ValueError:
            toks = arg.split(None, 1)
        tool_args: dict = {"path": toks[0]}
        if len(toks) > 1:
            rng = toks[1]
            if "-" in rng:
                s_part, e_part = rng.split("-", 1)
                if s_part.isdigit():
                    tool_args["start_line"] = int(s_part)
                if e_part.isdigit():
                    tool_args["end_line"] = int(e_part)
            elif rng.isdigit():
                tool_args["start_line"] = int(rng)
        res = execute_tool("read_file", tool_args, agent.workspace)
        if res.is_error:
            ui.error(res.content)
        else:
            ui.write_line(res.content)
        return True, None
    if cmd == "/grep":
        if not arg:
            ui.error("Usage: /grep <pattern> [path]")
            return True, None
        try:
            toks = shlex.split(arg)
        except ValueError:
            toks = arg.split(None, 1)
        g_args = {"pattern": toks[0]}
        if len(toks) > 1:
            g_args["path"] = toks[1]
        res = execute_tool("search_text", g_args, agent.workspace)
        if res.is_error:
            ui.error(res.content)
        else:
            ui.write_line(res.content)
        return True, None
    if cmd == "/run":
        if not arg:
            ui.error("Usage: /run <command>")
            return True, None
        res = execute_tool("run_command", {"command": arg}, agent.workspace)
        if res.is_error:
            ui.error(res.content)
        else:
            ui.write_line(res.content)
        return True, None
    if cmd == "/compact":
        if not _has_ai_key(agent.config):
            ui.warn(_missing_key_message(agent.config, "/compact"))
            return True, None
        try:
            msg = agent.compact()
            ui.success(msg)
        except ProviderError as e:
            ui.error(str(e))
        return True, None
    if cmd == "/save":
        path = agent.session.save(arg or None)
        ui.success(f"Saved session '{agent.session.name}' ({path.name})")
        return True, None
    if cmd == "/load":
        if not arg:
            ui.error("Usage: /load <session-name>")
            return True, None
        try:
            agent.session = Session.load(arg)
            agent.always_allowed = set(agent.session.always_allowed)
            if agent.session.mode in VALID_MODES:
                agent.config.mode = agent.session.mode
            ui.success(f"Loaded '{agent.session.name}' ({len(agent.session.messages)} msgs)")
        except (FileNotFoundError, ValueError, OSError) as e:
            ui.error(str(e))
        return True, None
    if cmd == "/sessions":
        items = list_sessions()
        if not items:
            ui.info("No saved sessions yet.")
        else:
            for item in items[:15]:
                ui.write_line(
                    f"  {ui.cyan(item['name'])} "
                    + ui.dim(f"({item['messages']} msgs, {item['updated_at']})")
                )
        return True, None
    if cmd == "/add":
        if not arg:
            ui.error("Usage: /add <file>")
            return True, None
        fpath = (agent.workspace / arg).resolve() if not Path(arg).is_absolute() else Path(arg).resolve()
        if not fpath.is_file():
            ui.error(f"File not found: {arg}")
            return True, None
        try:
            text = fpath.read_text(encoding="utf-8", errors="replace")
            if len(text) > 16000:
                text = text[:16000] + "\n... [truncated]"
            pending_attachments.append(f"<file path=\"{arg}\">\n{text}\n</file>")
            ui.success(f"Attached {arg} ({len(text)} chars) to next message.")
        except OSError as e:
            ui.error(str(e))
        return True, None
    if cmd == "/copy":
        text = agent.session.last_assistant_text()
        if not text:
            ui.warn("No assistant response to copy yet.")
            return True, None
        ok, method = ui.copy_to_clipboard(text)
        if ok:
            ui.success(f"Copied last reply ({len(text)} chars via {method}).")
        else:
            ui.warn("No clipboard tool available. Install termux-api for termux-clipboard-set.")
        return True, None
    if cmd == "/paste":
        ok, text = ui.paste_from_clipboard()
        if not ok:
            ui.warn("No clipboard tool available. Install termux-api for termux-clipboard-get.")
            return True, None
        text = text.strip()
        if not text:
            ui.warn("Clipboard is empty.")
            return True, None
        ui.info(f"Using clipboard ({len(text)} chars).")
        return True, text

    ui.warn(f"Unknown command: {cmd} (try /help)")
    return True, None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pc",
        description="PocketCode: lightweight mobile coding CLI for Termux using your own API keys.",
    )
    parser.add_argument(
        "prompt",
        nargs="*",
        help="Prompt text for one-shot mode, or subcommand: setup | config | providers | sessions | wrappers | claude | codex | opencode",
    )
    parser.add_argument("-p", "--provider", choices=sorted(PROVIDERS.keys()), help="API provider preset")
    parser.add_argument("-m", "--model", help="Model identifier")
    parser.add_argument("--base-url", help="Override API base URL")
    parser.add_argument("--mode", choices=list(VALID_MODES), help="Permission mode")
    parser.add_argument("-y", "--yes", action="store_true", help="Auto-approve all tools (same as --mode yolo)")
    parser.add_argument("-c", "--continue", dest="continue_last", action="store_true", help="Continue the most recent session")
    parser.add_argument("-r", "--resume", metavar="SESSION", help="Resume a saved session")
    parser.add_argument("-d", "--dir", metavar="PATH", help="Workspace directory (default: cwd)")
    parser.add_argument("--max-steps", type=int, help="Max agent tool-use steps per turn")
    parser.add_argument("--no-stream", action="store_true", help="Disable SSE streaming output")
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI colors")
    parser.add_argument("--json", action="store_true", help="Output JSON result in one-shot mode")
    parser.add_argument("--version", action="version", version=f"pocketcode {__version__}")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    # Handled before argparse/wrappers so server commands keep their own flags.
    mcp_subs = ("list", "add", "remove", "rm", "trust", "untrust", "help")
    if raw_argv[:1] == ["mcp"] and (len(raw_argv) == 1 or raw_argv[1] in mcp_subs):
        return run_mcp_command(raw_argv[1:], MCPManager(Path.cwd().resolve()), UI())

    pc_argv, wrapper_name, wrapper_args = split_wrapper_argv(raw_argv)

    parser = _build_parser()
    args = parser.parse_args(pc_argv)

    color = False if (args.no_color or args.json) else None
    ui = UI(color=color)
    config = load_config()

    if args.provider:
        config.provider = args.provider
        if not args.model:
            config.model = PROVIDERS[args.provider].default_model
    if args.model:
        config.model = args.model
    if args.base_url:
        config.base_urls[config.provider] = args.base_url.rstrip("/")
    if args.mode:
        config.mode = args.mode
    if args.yes:
        config.mode = "yolo"
    if args.max_steps and args.max_steps > 0:
        config.max_steps = args.max_steps
    if args.no_stream:
        config.stream = False

    workspace = Path(args.dir).expanduser().resolve() if args.dir else Path.cwd().resolve()
    if not workspace.is_dir():
        ui.error(f"Workspace directory not found: {workspace}")
        return 1

    # Delegate directly to external CLI wrappers without requiring a PocketCode API key.
    if wrapper_name is not None:
        return run_wrapper(
            wrapper_name,
            workspace=workspace,
            ui=ui,
            extra_args=wrapper_args,
            model=args.model,
            mode="yolo" if args.yes else args.mode,
            continue_last=args.continue_last,
            json_output=args.json,
        )

    # Check single-word utility subcommands
    prompt_words = args.prompt or []
    if len(prompt_words) == 1 and prompt_words[0] in ("setup", "config", "providers", "sessions", "wrappers"):
        sub = prompt_words[0]
        if sub == "setup":
            return 0 if run_setup_wizard(config, ui) else 1
        if sub == "config":
            ui.write_line(f"config   : {config_path()}")
            ui.write_line(f"provider : {config.provider}")
            ui.write_line(f"model    : {config.model}")
            ui.write_line(f"base_url : {config.resolve_base_url()}")
            ui.write_line(f"api_key  : {_mask_key(config.resolve_api_key())} [{config.key_source()}]")
            ui.write_line(f"mode     : {config.mode}")
            ui.write_line(f"termux   : {is_termux()}")
            return 0
        if sub == "providers":
            for name, p in PROVIDERS.items():
                mark = "*" if name == config.provider else " "
                status = "ready" if (agent_key := config.resolve_api_key(name)) or not p.requires_key else "missing key"
                extra = f" ({_mask_key(agent_key)})" if agent_key else ""
                ui.write_line(f" {mark} {ui.cyan(name.ljust(12))} {p.label.ljust(26)} {ui.dim(status + extra)}")
            return 0
        if sub == "sessions":
            items = list_sessions()
            if not items:
                ui.info("No saved sessions.")
            else:
                for item in items:
                    ui.write_line(
                        f"  {ui.cyan(item['name'])} "
                        + ui.dim(f"({item['turns']} turns, {item['messages']} msgs, {item['updated_at']})")
                    )
            return 0
        if sub == "wrappers":
            ui.write_line(format_wrappers_status(ui))
            return 0

    # Read piped stdin if available
    piped_input = ""
    if not sys.stdin.isatty():
        piped_input = sys.stdin.read().strip()

    one_shot_prompt = " ".join(prompt_words).strip()
    if piped_input:
        if one_shot_prompt:
            one_shot_prompt = f"{one_shot_prompt}\n\n<stdin>\n{piped_input}\n</stdin>"
        else:
            one_shot_prompt = piped_input

    # Load or create session
    session = Session(workspace=str(workspace))
    resumed = False
    if args.resume:
        try:
            session = Session.load(args.resume)
            resumed = True
        except (FileNotFoundError, ValueError, OSError) as e:
            ui.error(str(e))
            return 1
    elif args.continue_last:
        latest = last_session_name(workspace=workspace)
        if latest:
            try:
                session = Session.load(latest)
                resumed = True
            except (FileNotFoundError, ValueError, OSError):
                pass
    elif config.persistent:
        latest = last_session_name(workspace=workspace, require_workspace_match=True)
        if latest:
            try:
                session = Session.load(latest)
                resumed = True
            except (FileNotFoundError, ValueError, OSError):
                pass

    if resumed and session.mode in VALID_MODES and not args.mode and not args.yes:
        config.mode = session.mode

    mcp = MCPManager(workspace)

    # One-shot mode
    if one_shot_prompt:
        if not _has_ai_key(config):
            err_msg = _missing_key_message(config, "AI chat")
            if args.json:
                print(
                    json.dumps(
                        {
                            "text": "",
                            "steps": 0,
                            "interrupted": False,
                            "error": err_msg,
                            "input_tokens": 0,
                            "output_tokens": 0,
                            "estimated_cost": 0.0,
                        }
                    )
                )
            else:
                ui.error(err_msg)
            return 1

        one_shot_prompt, _attached = expand_at_mentions(one_shot_prompt, workspace)

        if args.json:
            config.stream = False
            devnull = open(os.devnull, "w")
            try:
                agent = Agent(
                    config=config,
                    ui=UI(color=False, stream=devnull),
                    workspace=workspace,
                    session=session,
                    non_interactive=True,
                    mcp=mcp,
                )
                res = agent.run_turn(one_shot_prompt)
            finally:
                devnull.close()
            print(
                json.dumps(
                    {
                        "text": res.text,
                        "steps": res.steps,
                        "interrupted": res.interrupted,
                        "error": res.error,
                        "input_tokens": res.turn_input_tokens,
                        "output_tokens": res.turn_output_tokens,
                        "estimated_cost": round(agent.session.estimated_cost, 6),
                    }
                )
            )
            return 1 if res.error else 0

        agent = Agent(
            config=config,
            ui=ui,
            workspace=workspace,
            session=session,
            non_interactive=not sys.stdin.isatty(),
            mcp=mcp,
        )
        res = agent.run_turn(one_shot_prompt)
        if res.error:
            ui.error(res.error)
            return 1
        return 130 if res.interrupted else 0

    # Interactive REPL mode (works without an API key; AI prompts ask for one when used)
    _setup_readline(workspace)
    agent = Agent(config=config, ui=ui, workspace=workspace, session=session, non_interactive=False, mcp=mcp)

    ui.header(
        version=__version__,
        provider=config.provider,
        model=config.model,
        mode=config.mode,
        cwd_label=_short_cwd(workspace),
        termux=is_termux(),
        has_key=_has_ai_key(config),
    )
    if config.persistent:
        ui.write_line(ui.dim("persistent: ON (auto-saves every step & auto-resumes workspace session)"))
    if resumed:
        ui.info(f"Resumed session '{session.name}' ({len(session.messages)} msgs)")
        if session.active_task:
            ui.write_line(ui.dim(f"  active task: {session.active_task}"))
        if session.todos:
            ui.show_todos(session.todos)
    elif args.continue_last:
        ui.write_line(ui.dim("No previous session found; starting fresh."))

    pending_attachments: List[str] = []
    prompt_str = _prompt_str(ui)

    try:
        while True:
            try:
                user_line = input(prompt_str).strip()
            except EOFError:
                ui.write_line()
                break
            except KeyboardInterrupt:
                ui.write_line()
                ui.write_line(ui.dim("Tap Ctrl+D or type /exit to quit."))
                continue

            if not user_line:
                continue

            # Direct shell escape (!command), works offline without an API key
            if user_line.startswith("!"):
                shell_cmd = user_line[1:].strip()
                if shell_cmd:
                    sh_res = execute_tool("run_command", {"command": shell_cmd}, agent.workspace)
                    if sh_res.is_error:
                        ui.error(sh_res.content)
                    else:
                        ui.write_line(sh_res.content)
                    ui.write_line()
                continue

            if user_line.startswith("/"):
                _handled, follow_up = _handle_slash(user_line, agent, ui, pending_attachments)
                if follow_up == "__EXIT__":
                    break
                if follow_up is None:
                    continue
                user_line = follow_up

            if not _has_ai_key(agent.config):
                ui.warn(_missing_key_message(agent.config, "AI chat"))
                ui.write_line()
                continue

            user_line, inline_files = expand_at_mentions(user_line, agent.workspace)
            if inline_files:
                ui.write_line(ui.dim(f"  [attached: {', '.join(inline_files)}]"))

            if pending_attachments:
                user_line = "\n\n".join(pending_attachments) + "\n\n" + user_line
                pending_attachments.clear()

            res = agent.run_turn(user_line)
            if res.error:
                ui.error(res.error)
            elif not res.interrupted:
                tok = res.turn_input_tokens + res.turn_output_tokens
                if tok > 0:
                    ui.write_line(
                        ui.dim(
                            f"  [{res.elapsed_s:.1f}s | {res.turn_input_tokens:,} in / {res.turn_output_tokens:,} out"
                            f" | session {_format_cost(agent.session)}]"
                        )
                    )
            ui.write_line()
    finally:
        _save_readline()

    if agent.session.messages:
        agent.session.mode = agent.config.mode
        agent.session.always_allowed = sorted(agent.always_allowed)
        saved = agent.session.save()
        ui.write_line(
            ui.dim(
                f"Bye! ({agent.session.turns} turns, {_format_cost(agent.session)} | "
                f"saved '{agent.session.name}' -> resume with pc -c)"
            )
        )
        _ = saved
    return 0
