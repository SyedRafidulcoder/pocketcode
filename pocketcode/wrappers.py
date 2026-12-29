"""Wrappers for launching Claude Code, Codex CLI, and OpenCode CLI from PocketCode."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .ui import UI


@dataclass(frozen=True)
class WrapperSpec:
    name: str
    label: str
    binary: str
    install_hint: str
    subcommands: Tuple[str, ...] = ()
    model_flag: str = "-m"
    continue_args: Tuple[str, ...] = ("--continue",)


WRAPPERS: Dict[str, WrapperSpec] = {
    "claude": WrapperSpec(
        name="claude",
        label="Claude Code",
        binary="claude",
        install_hint="npm install -g @anthropic-ai/claude-code",
        subcommands=(
            "mcp", "config", "doctor", "update", "install", "login", "logout", "migrate-installer",
        ),
        model_flag="--model",
        continue_args=("--continue",),
    ),
    "codex": WrapperSpec(
        name="codex",
        label="Codex CLI",
        binary="codex",
        install_hint="npm install -g @openai/codex",
        subcommands=(
            "exec", "resume", "fork", "review", "mcp", "login", "logout", "doctor", "features",
        ),
        model_flag="-m",
        continue_args=("resume", "--last"),
    ),
    "opencode": WrapperSpec(
        name="opencode",
        label="OpenCode CLI",
        binary="opencode",
        install_hint="npm install -g opencode-ai",
        subcommands=(
            "run", "auth", "session", "mcp", "models", "serve", "export", "import", "upgrade",
        ),
        model_flag="-m",
        continue_args=("--continue",),
    ),
}

_PC_VALUE_FLAGS = frozenset({
    "-p", "--provider",
    "-m", "--model",
    "--base-url",
    "--mode",
    "-r", "--resume",
    "-d", "--dir",
    "--max-steps",
})


def split_wrapper_argv(argv: List[str]) -> Tuple[List[str], Optional[str], List[str]]:
    """Split CLI argv into (pc_args, wrapper_name, wrapper_args).

    Only scans until the first positional token (skipping values of PocketCode options).
    If that token matches a known wrapper name, everything after it passes through.
    """
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            return argv, None, []
        if tok in _PC_VALUE_FLAGS:
            i += 2
            continue
        if any(tok.startswith(flag + "=") for flag in _PC_VALUE_FLAGS if flag.startswith("--")):
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        if tok in WRAPPERS:
            return argv[:i], tok, argv[i + 1:]
        return argv, None, []
    return argv, None, []


def _has_flag(args: List[str], *flags: str) -> bool:
    for tok in args:
        if tok in flags:
            return True
        if any(tok.startswith(f + "=") for f in flags if f.startswith("--")):
            return True
    return False


def _mode_flags(spec: WrapperSpec, mode: Optional[str]) -> List[str]:
    if not mode:
        return []
    m = mode.lower()
    if spec.name == "claude":
        if m == "auto":
            return ["--permission-mode", "acceptEdits"]
        if m == "plan":
            return ["--permission-mode", "plan"]
        if m == "yolo":
            return ["--dangerously-skip-permissions"]
    elif spec.name == "codex":
        # Note: Codex CLI removed --full-auto; use sandbox/bypass flags.
        if m == "auto":
            return ["-s", "workspace-write"]
        if m == "plan":
            return ["-s", "read-only"]
        if m == "yolo":
            return ["--dangerously-bypass-approvals-and-sandbox"]
    return []


def build_wrapper_command(
    name: str,
    extra_args: Optional[List[str]] = None,
    model: Optional[str] = None,
    mode: Optional[str] = None,
    continue_last: bool = False,
    json_output: bool = False,
) -> List[str]:
    """Construct the command list for launching a wrapped coding CLI."""
    spec = WRAPPERS[name]
    extra = list(extra_args or [])

    is_raw = bool(extra) and (extra[0].startswith("-") or extra[0] in spec.subcommands)

    if is_raw:
        cmd: List[str] = [spec.binary]
        if model and not _has_flag(extra, spec.model_flag, "-m", "--model"):
            cmd.extend([spec.model_flag, model])
        if mode and not _has_flag(
            extra,
            "--permission-mode",
            "--dangerously-skip-permissions",
            "-s",
            "--sandbox",
            "--dangerously-bypass-approvals-and-sandbox",
            "--yolo",
        ):
            cmd.extend(_mode_flags(spec, mode))
        cmd.extend(extra)
        return cmd

    prompt = " ".join(extra).strip()

    if prompt:
        if name == "claude":
            cmd = [spec.binary, "-p", prompt]
            if model:
                cmd.extend([spec.model_flag, model])
            cmd.extend(_mode_flags(spec, mode))
            if continue_last:
                cmd.extend(spec.continue_args)
            if json_output:
                cmd.extend(["--output-format", "json"])
            return cmd
        if name == "codex":
            cmd = [spec.binary, "exec"]
            if continue_last:
                cmd.extend(["resume", "--last"])
            if model:
                cmd.extend([spec.model_flag, model])
            cmd.extend(_mode_flags(spec, mode))
            if json_output:
                cmd.append("--json")
            cmd.append(prompt)
            return cmd
        # opencode
        cmd = [spec.binary, "run"]
        if model:
            cmd.extend([spec.model_flag, model])
        if continue_last:
            cmd.extend(spec.continue_args)
        if json_output:
            cmd.extend(["--format", "json"])
        cmd.append(prompt)
        return cmd

    # Interactive mode
    cmd = [spec.binary]
    if continue_last and name == "codex":
        cmd.extend(spec.continue_args)
    if model:
        cmd.extend([spec.model_flag, model])
    cmd.extend(_mode_flags(spec, mode))
    if continue_last and name != "codex":
        cmd.extend(spec.continue_args)
    return cmd


def run_wrapper(
    name: str,
    workspace: Path,
    ui: UI,
    extra_args: Optional[List[str]] = None,
    model: Optional[str] = None,
    mode: Optional[str] = None,
    continue_last: bool = False,
    json_output: bool = False,
) -> int:
    """Execute a wrapped CLI in the target workspace, inheriting the terminal."""
    spec = WRAPPERS[name]
    resolved = shutil.which(spec.binary)
    if not resolved:
        ui.error(f"{spec.label} ('{spec.binary}') is not installed or not in PATH.")
        ui.write_line(ui.dim(f"  Install: {spec.install_hint}"))
        return 127

    cmd = build_wrapper_command(
        name,
        extra_args=extra_args,
        model=model,
        mode=mode,
        continue_last=continue_last,
        json_output=json_output,
    )
    try:
        return int(subprocess.call(cmd, cwd=workspace))
    except KeyboardInterrupt:
        return 130
    except OSError as e:
        ui.error(f"Failed to launch {spec.binary}: {e}")
        return 1


def format_wrappers_status(ui: UI) -> str:
    """Return a formatted status listing for all supported CLI wrappers."""
    lines = [ui.bold("External CLI Wrappers (no PocketCode API key needed)")]
    for name, spec in WRAPPERS.items():
        path = shutil.which(spec.binary)
        if path:
            status = ui.green(f"ready ({path})")
        else:
            status = ui.dim(f"not installed -> {spec.install_hint}")
        lines.append(f"  {ui.cyan(name.ljust(10))} {spec.label.ljust(14)} {status}")
    lines.append(ui.dim("  Usage: pc <claude|codex|opencode> [prompt | args...]"))
    lines.append(ui.dim("  In REPL: /claude, /codex, /opencode [prompt | args...]"))
    return "\n".join(lines)
