"""Workspace tools (read, write, edit, list, search, run_command) and diff previews."""

from __future__ import annotations

import difflib
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

READ_ONLY_TOOLS = frozenset({"read_file", "list_files", "search_text"})
WRITE_TOOLS = frozenset({"write_file", "edit_file"})
EXEC_TOOLS = frozenset({"run_command"})

IGNORE_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "node_modules",
        ".venv",
        "venv",
        ".tox",
        "dist",
        "build",
        ".next",
        ".gradle",
        "target",
    }
)

MAX_OUTPUT_CHARS = 16000
MAX_FILE_BYTES = 2 * 1024 * 1024  # 2 MB guard


TOOL_SCHEMAS: List[Dict[str, Any]] = [
    {
        "name": "read_file",
        "description": "Read a text file with line numbers. Use start_line/end_line for large files.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path (relative to workspace or absolute)."},
                "start_line": {"type": "integer", "description": "1-based start line (default 1)."},
                "end_line": {"type": "integer", "description": "1-based inclusive end line (default start_line + 249)."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": "Create a new file or completely overwrite an existing file.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Target file path."},
                "content": {"type": "string", "description": "Full text content to write."},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "edit_file",
        "description": "Replace an exact string inside a file. Prefer this over write_file for targeted edits.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Target file path."},
                "old_text": {"type": "string", "description": "Exact existing text to match."},
                "new_text": {"type": "string", "description": "Replacement text."},
                "replace_all": {"type": "boolean", "description": "Replace all occurrences instead of requiring uniqueness."},
            },
            "required": ["path", "old_text", "new_text"],
        },
    },
    {
        "name": "list_files",
        "description": "List files and directories, ignoring common build/cache folders.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Directory path (default '.')."},
                "depth": {"type": "integer", "description": "Maximum recursion depth (default 2, max 5)."},
                "limit": {"type": "integer", "description": "Maximum entries to return (default 200)."},
            },
        },
    },
    {
        "name": "search_text",
        "description": "Search for a regex or literal text pattern across workspace files.",
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Regex pattern to search for."},
                "path": {"type": "string", "description": "Directory or file path (default '.')."},
                "case_sensitive": {"type": "boolean", "description": "Case-sensitive search (default false)."},
                "limit": {"type": "integer", "description": "Max matching lines to return (default 50)."},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "run_command",
        "description": "Run a shell command in the workspace directory (e.g., tests, git, python, pkg).",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command line to run."},
                "timeout": {"type": "integer", "description": "Timeout in seconds (default 60, max 300)."},
            },
            "required": ["command"],
        },
    },
    {
        "name": "manage_todos",
        "description": "Update the task checklist shown to the user on multi-step jobs.",
        "parameters": {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "description": "Full ordered list of tasks.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "text": {"type": "string", "description": "Short task description."},
                            "status": {
                                "type": "string",
                                "enum": ["pending", "in_progress", "done"],
                                "description": "Current status of the task.",
                            },
                        },
                        "required": ["text", "status"],
                    },
                },
            },
            "required": ["items"],
        },
    },
]

META_TOOLS = frozenset({"manage_todos"})


@dataclass
class ToolResult:
    content: str
    is_error: bool = False
    summary: str = ""


@dataclass
class EditCheckpoint:
    path: Path
    display_path: str
    existed: bool
    previous_content: Optional[str] = None


def capture_checkpoint(tool_name: str, args: Dict[str, Any], workspace: Path) -> Optional[EditCheckpoint]:
    """Snapshot file state before a write_file or edit_file call for /undo."""
    if tool_name not in WRITE_TOOLS:
        return None
    raw_path = args.get("path")
    if not raw_path:
        return None
    target = _resolve_path(str(raw_path), workspace)
    rel = _display_path(target, workspace)
    if target.exists() and target.is_file():
        try:
            return EditCheckpoint(
                path=target,
                display_path=rel,
                existed=True,
                previous_content=target.read_text(encoding="utf-8", errors="replace"),
            )
        except OSError:
            return None
    return EditCheckpoint(path=target, display_path=rel, existed=False, previous_content=None)


def restore_checkpoint(cp: EditCheckpoint) -> str:
    """Restore a file from an EditCheckpoint."""
    if cp.existed:
        cp.path.parent.mkdir(parents=True, exist_ok=True)
        cp.path.write_text(cp.previous_content or "", encoding="utf-8")
        return f"Restored {cp.display_path}"
    if cp.path.exists():
        cp.path.unlink()
        return f"Removed newly created {cp.display_path}"
    return f"{cp.display_path} was already removed"


def _resolve_path(raw: str, workspace: Path) -> Path:
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = workspace / p
    return p.resolve(strict=False)


def _display_path(p: Path, workspace: Path) -> str:
    try:
        return str(p.relative_to(workspace.resolve()))
    except ValueError:
        return str(p)


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    return f"{text[:limit]}\n... [truncated {omitted} chars]"


def _is_binary(sample: bytes) -> bool:
    return b"\x00" in sample[:4096]


def summarize_tool_call(name: str, args: Dict[str, Any]) -> str:
    """Short one-line description formatted for narrow mobile terminals."""
    if name == "read_file":
        s = args.get("start_line")
        e = args.get("end_line")
        rng = f":{s}-{e}" if s or e else ""
        return f"read {args.get('path', '?')}{rng}"
    if name == "write_file":
        lines = len(str(args.get("content", "")).splitlines())
        return f"write {args.get('path', '?')} ({lines} lines)"
    if name == "edit_file":
        return f"edit {args.get('path', '?')}"
    if name == "list_files":
        return f"list {args.get('path', '.')}"
    if name == "search_text":
        return f"grep {args.get('pattern', '?')!r} in {args.get('path', '.')}"
    if name == "run_command":
        cmd = str(args.get("command", "")).strip().replace("\n", " ; ")
        if len(cmd) > 64:
            cmd = cmd[:61] + "..."
        return f"$ {cmd}"
    return name


def preview_tool_call(name: str, args: Dict[str, Any], workspace: Path) -> str:
    """Generate a compact preview (diff or command) for user confirmation."""
    if name == "run_command":
        return str(args.get("command", "")).strip()

    if name == "write_file":
        path = _resolve_path(str(args.get("path", "")), workspace)
        new_content = str(args.get("content", ""))
        rel = _display_path(path, workspace)
        if path.exists() and path.is_file():
            try:
                old_content = path.read_text(encoding="utf-8", errors="replace")
                diff = list(
                    difflib.unified_diff(
                        old_content.splitlines(),
                        new_content.splitlines(),
                        fromfile=f"a/{rel}",
                        tofile=f"b/{rel}",
                        lineterm="",
                        n=2,
                    )
                )
                if diff:
                    return "\n".join(diff[:40]) + ("\n... (diff truncated)" if len(diff) > 40 else "")
                return "(no changes)"
            except OSError:
                pass
        lines = new_content.splitlines()
        shown = [f"+{line}" for line in lines[:20]]
        if len(lines) > 20:
            shown.append(f"... (+{len(lines) - 20} more lines)")
        return f"new file: {rel}\n" + "\n".join(shown)

    if name == "edit_file":
        path = _resolve_path(str(args.get("path", "")), workspace)
        rel = _display_path(path, workspace)
        old_text = str(args.get("old_text", ""))
        new_text = str(args.get("new_text", ""))
        replace_all = bool(args.get("replace_all", False))
        if not path.exists():
            return f"(file not found: {rel})"
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            return f"(cannot read {rel}: {e})"
        count = content.count(old_text) if old_text else 0
        if count == 0:
            return f"(old_text not found in {rel})"
        if count > 1 and not replace_all:
            return f"(old_text matches {count} times in {rel}; will ask model to be more specific)"
        updated = content.replace(old_text, new_text) if replace_all else content.replace(old_text, new_text, 1)
        diff = list(
            difflib.unified_diff(
                content.splitlines(),
                updated.splitlines(),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
                lineterm="",
                n=2,
            )
        )
        return "\n".join(diff[:40]) + ("\n... (diff truncated)" if len(diff) > 40 else "")

    return ""


def _safe_int(value: Any, default: int) -> int:
    try:
        return int(value) if value is not None and value != "" else default
    except (TypeError, ValueError):
        return default


def _tool_read_file(args: Dict[str, Any], workspace: Path) -> ToolResult:
    raw_path = args.get("path")
    if not raw_path:
        return ToolResult("Error: 'path' is required.", is_error=True)
    path = _resolve_path(str(raw_path), workspace)
    if not path.exists():
        return ToolResult(f"Error: file not found: {_display_path(path, workspace)}", is_error=True)
    if path.is_dir():
        return ToolResult(f"Error: path is a directory: {_display_path(path, workspace)}", is_error=True)
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return ToolResult("Error: file exceeds 2 MB limit; use run_command to inspect slices.", is_error=True)
        raw_bytes = path.read_bytes()
    except OSError as e:
        return ToolResult(f"Error reading file: {e}", is_error=True)
    if _is_binary(raw_bytes):
        return ToolResult(f"Error: {path.name} appears to be a binary file.", is_error=True)

    lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
    total = len(lines)
    start = max(1, _safe_int(args.get("start_line"), 1))
    default_end = start + 249
    end = min(total, _safe_int(args.get("end_line"), default_end))
    if start > total and total > 0:
        return ToolResult(f"File has {total} lines (requested start_line {start}).", is_error=True)
    if end < start and total > 0:
        return ToolResult(f"Invalid line range: start_line ({start}) > end_line ({end}).", is_error=True)

    width = max(len(str(end)), 2)
    numbered = [f"{i:>{width}}|{lines[i - 1]}" for i in range(start, end + 1)]
    header = f"[{_display_path(path, workspace)} | lines {start}-{end} of {total}]"
    if total == 0:
        header = f"[{_display_path(path, workspace)} | empty file]"
    body = "\n".join(numbered)
    out = f"{header}\n{body}" if body else header
    if end < total:
        out += f"\n... ({total - end} more lines; use start_line={end + 1})"
    return ToolResult(_truncate(out), summary=f"{end - start + 1 if total else 0} lines")


def _tool_write_file(args: Dict[str, Any], workspace: Path) -> ToolResult:
    raw_path = args.get("path")
    if not raw_path:
        return ToolResult("Error: 'path' is required.", is_error=True)
    content = str(args.get("content", ""))
    path = _resolve_path(str(raw_path), workspace)
    if path.exists() and path.is_dir():
        return ToolResult(f"Error: path is a directory: {_display_path(path, workspace)}", is_error=True)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        existed = path.exists()
        path.write_text(content, encoding="utf-8")
        rel = _display_path(path, workspace)
        verb = "Updated" if existed else "Created"
        n_lines = len(content.splitlines())
        return ToolResult(f"{verb} {rel} ({n_lines} lines, {len(content)} bytes).", summary=f"{verb.lower()} {n_lines}L")
    except OSError as e:
        return ToolResult(f"Error writing file: {e}", is_error=True)


def _tool_edit_file(args: Dict[str, Any], workspace: Path) -> ToolResult:
    raw_path = args.get("path")
    old_text = args.get("old_text")
    new_text = args.get("new_text")
    replace_all = bool(args.get("replace_all", False))
    if not raw_path or old_text is None or new_text is None:
        return ToolResult("Error: 'path', 'old_text', and 'new_text' are required.", is_error=True)
    old_text = str(old_text)
    new_text = str(new_text)
    if old_text == "":
        return ToolResult("Error: 'old_text' must not be empty.", is_error=True)

    path = _resolve_path(str(raw_path), workspace)
    rel = _display_path(path, workspace)
    if not path.exists() or not path.is_file():
        return ToolResult(f"Error: file not found: {rel}", is_error=True)

    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return ToolResult(f"Error reading {rel}: {e}", is_error=True)

    count = content.count(old_text)
    if count == 0:
        return ToolResult(f"Error: 'old_text' not found in {rel}. Read the file and retry with exact text.", is_error=True)
    if count > 1 and not replace_all:
        return ToolResult(
            f"Error: 'old_text' matched {count} times in {rel}. Provide more context or set replace_all=true.",
            is_error=True,
        )

    updated = content.replace(old_text, new_text) if replace_all else content.replace(old_text, new_text, 1)
    try:
        path.write_text(updated, encoding="utf-8")
    except OSError as e:
        return ToolResult(f"Error writing {rel}: {e}", is_error=True)

    applied = count if replace_all else 1
    return ToolResult(f"Edited {rel} ({applied} replacement{'s' if applied != 1 else ''}).", summary=f"{applied} edit")


def _tool_list_files(args: Dict[str, Any], workspace: Path, workspace_only: bool = False) -> ToolResult:
    target = _resolve_path(str(args.get("path") or "."), workspace)
    max_depth = max(1, min(5, _safe_int(args.get("depth"), 2)))
    limit = max(1, min(500, _safe_int(args.get("limit"), 200)))
    if not target.exists():
        return ToolResult(f"Error: directory not found: {_display_path(target, workspace)}", is_error=True)
    if not target.is_dir():
        return ToolResult(f"Error: not a directory: {_display_path(target, workspace)}", is_error=True)

    entries: List[str] = []
    truncated = False

    def walk(cur: Path, depth: int) -> None:
        nonlocal truncated
        if truncated:
            return
        try:
            children = sorted(cur.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError:
            return
        for child in children:
            if len(entries) >= limit:
                truncated = True
                return
            if child.name in IGNORE_DIRS and child.is_dir():
                continue
            rel = _display_path(child, workspace)
            if child.is_dir():
                entries.append(f"{rel}/")
                if depth < max_depth and (not workspace_only or _inside(child, workspace)):
                    walk(child, depth + 1)
            else:
                entries.append(rel)

    walk(target, 1)
    if not entries:
        return ToolResult("(empty directory)", summary="0 entries")
    out = "\n".join(entries)
    if truncated:
        out += f"\n... (truncated at {limit} entries)"
    return ToolResult(_truncate(out), summary=f"{len(entries)} entries")


def _tool_search_text(args: Dict[str, Any], workspace: Path, workspace_only: bool = False) -> ToolResult:
    pattern = str(args.get("pattern") or "")
    if not pattern:
        return ToolResult("Error: 'pattern' is required.", is_error=True)
    target = _resolve_path(str(args.get("path") or "."), workspace)
    case_sensitive = bool(args.get("case_sensitive", False))
    limit = max(1, min(200, _safe_int(args.get("limit"), 50)))

    if not target.exists():
        return ToolResult(f"Error: path not found: {_display_path(target, workspace)}", is_error=True)

    # Prefer ripgrep when installed (fast on Termux after `pkg install ripgrep`).
    rg = shutil.which("rg")
    if rg:
        cmd = [rg, "--line-number", "--no-heading", "--color=never", "--max-count", str(limit)]
        if not case_sensitive:
            cmd.append("--ignore-case")
        # "--" stops a model-supplied pattern being parsed as an rg option (e.g. --pre).
        cmd.extend(["--", pattern, str(target)])
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, cwd=workspace)
            lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
            if not lines:
                if proc.returncode in (0, 1):
                    return ToolResult("No matches found.", summary="0 matches")
                return ToolResult(f"Search error: {proc.stderr.strip()}", is_error=True)
            out_lines: List[str] = []
            ws_prefix = str(workspace.resolve()) + os.sep
            for ln in lines[:limit]:
                if ln.startswith(ws_prefix):
                    ln = ln[len(ws_prefix):]
                out_lines.append(ln)
            text = "\n".join(out_lines)
            if len(lines) > limit:
                text += f"\n... (showing first {limit} matches)"
            return ToolResult(_truncate(text), summary=f"{len(out_lines)} matches")
        except (subprocess.TimeoutExpired, OSError):
            pass

    # Pure-Python fallback
    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        regex = re.compile(pattern, flags)
    except re.error as e:
        return ToolResult(f"Invalid regex: {e}", is_error=True)

    matches: List[str] = []
    files: List[Path] = []
    if target.is_file():
        files.append(target)
    else:
        for root, dirs, filenames in os.walk(target):
            dirs[:] = sorted(d for d in dirs if d not in IGNORE_DIRS)
            for fn in sorted(filenames):
                fpath = Path(root) / fn
                if not workspace_only or _inside(fpath, workspace):
                    files.append(fpath)

    for fpath in files:
        if len(matches) >= limit:
            break
        try:
            if fpath.stat().st_size > MAX_FILE_BYTES:
                continue
            raw = fpath.read_bytes()
            if _is_binary(raw):
                continue
            rel = _display_path(fpath, workspace)
            for idx, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1):
                if regex.search(line):
                    snippet = line.strip()
                    if len(snippet) > 180:
                        snippet = snippet[:177] + "..."
                    matches.append(f"{rel}:{idx}:{snippet}")
                    if len(matches) >= limit:
                        break
        except OSError:
            continue

    if not matches:
        return ToolResult("No matches found.", summary="0 matches")
    text = "\n".join(matches)
    if len(matches) >= limit:
        text += f"\n... (limit {limit} reached)"
    return ToolResult(_truncate(text), summary=f"{len(matches)} matches")


# A caller on another thread can set CANCEL.check to stop a running command.
CANCEL = threading.local()


def _kill(proc: subprocess.Popen) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        pass
    try:
        proc.communicate(timeout=5)
    except (subprocess.TimeoutExpired, OSError, ValueError):
        pass


def _run_cancellable(command: str, timeout: int, **kwargs) -> subprocess.CompletedProcess:
    check = getattr(CANCEL, "check", None)
    proc = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=os.name == "posix", **kwargs,
    )
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                out, err = proc.communicate(timeout=0.2)
                return subprocess.CompletedProcess(command, proc.returncode, out, err)
            except subprocess.TimeoutExpired:
                if check and check():
                    raise KeyboardInterrupt
                if time.monotonic() > deadline:
                    raise subprocess.TimeoutExpired(command, timeout)
    except BaseException:
        _kill(proc)
        raise


def _tool_run_command(args: Dict[str, Any], workspace: Path) -> ToolResult:
    command = str(args.get("command") or "").strip()
    if not command:
        return ToolResult("Error: 'command' is required.", is_error=True)
    timeout = max(5, min(300, _safe_int(args.get("timeout"), 60)))

    # On Termux, $PREFIX/bin/bash or $PREFIX/bin/sh is always preferred over /bin/sh.
    prefix = os.environ.get("PREFIX")
    executable: Optional[str] = None
    if prefix:
        for candidate in (Path(prefix) / "bin" / "bash", Path(prefix) / "bin" / "sh"):
            if candidate.exists():
                executable = str(candidate)
                break
    elif Path("/bin/bash").exists():
        executable = "/bin/bash"

    try:
        proc = _run_cancellable(
            command,
            timeout,
            shell=True,
            executable=executable,
            cwd=workspace,
            text=True,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return ToolResult(f"Error: command timed out after {timeout}s.", is_error=True, summary="timeout")
    except KeyboardInterrupt:
        return ToolResult("Command interrupted by user.", is_error=True, summary="interrupted")
    except OSError as e:
        return ToolResult(f"Error executing command: {e}", is_error=True)

    parts: List[str] = []
    if proc.stdout:
        parts.append(proc.stdout.rstrip())
    if proc.stderr:
        parts.append(f"[stderr]\n{proc.stderr.rstrip()}")
    body = "\n".join(parts) if parts else "(no output)"
    header = f"exit_code={proc.returncode}"
    return ToolResult(
        _truncate(f"{header}\n{body}"),
        is_error=proc.returncode != 0,
        summary=f"exit {proc.returncode}",
    )


def _inside(path: Path, workspace: Path) -> bool:
    """True if path, after following symlinks, stays inside the workspace."""
    try:
        path.resolve(strict=False).relative_to(workspace.resolve())
        return True
    except (ValueError, OSError, RuntimeError):
        return False


def execute_tool(
    name: str, args: Dict[str, Any], workspace: Path, workspace_only: bool = False
) -> ToolResult:
    if not isinstance(args, dict):
        args = {}
    if "_raw" in args:
        return ToolResult(f"Error: invalid JSON arguments for {name}: {args['_raw']}", is_error=True)

    handlers = {
        "read_file": _tool_read_file,
        "write_file": _tool_write_file,
        "edit_file": _tool_edit_file,
        "list_files": _tool_list_files,
        "search_text": _tool_search_text,
        "run_command": _tool_run_command,
    }
    fn = handlers.get(name)
    if not fn:
        return ToolResult(f"Error: unknown tool '{name}'", is_error=True)
    if workspace_only and name in READ_ONLY_TOOLS:
        target = _resolve_path(str(args.get("path") or "."), workspace)
        if not _inside(target, workspace):
            return ToolResult(
                "Error: reads are limited to the workspace for this session.",
                is_error=True,
                summary="outside workspace",
            )
        if name == "list_files":
            return _tool_list_files(args, workspace, workspace_only=True)
        if name == "search_text":
            return _tool_search_text(args, workspace, workspace_only=True)
    return fn(args, workspace)
