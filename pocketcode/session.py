"""Session persistence, usage/cost tracking, and project instruction loading."""

from __future__ import annotations

import datetime
import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import Config, sessions_dir

INSTRUCTION_FILES = ("POCKETCODE.md", "CLAUDE.md", "AGENTS.md")
MAX_INSTRUCTION_CHARS = 8000


def _sanitize_name(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", name.strip()).strip("-.")
    return cleaned[:64] or "session"


def find_instruction_file(workspace: Path) -> Optional[Path]:
    """Return the nearest POCKETCODE.md, CLAUDE.md, or AGENTS.md Path if present."""
    dirs_to_check: List[Path] = [workspace.resolve()]
    cur = workspace.resolve()
    for _ in range(4):
        if (cur / ".git").exists():
            break
        parent = cur.parent
        if parent == cur:
            break
        dirs_to_check.append(parent)
        cur = parent

    for directory in dirs_to_check:
        for fname in INSTRUCTION_FILES:
            candidate = directory / fname
            if candidate.is_file():
                return candidate
    return None


def find_project_instructions(workspace: Path) -> Optional[str]:
    """Load POCKETCODE.md, CLAUDE.md, or AGENTS.md from workspace (or parent git root)."""
    candidate = find_instruction_file(workspace)
    if not candidate:
        return None
    try:
        text = candidate.read_text(encoding="utf-8", errors="replace").strip()
        if text:
            if len(text) > MAX_INSTRUCTION_CHARS:
                text = text[:MAX_INSTRUCTION_CHARS] + "\n... [truncated]"
            return f"# Project instructions ({candidate.name})\n{text}"
    except OSError:
        return None
    return None


def generate_init_file(workspace: Path) -> Path:
    """Create a tailored POCKETCODE.md template by inspecting the workspace."""
    ws = workspace.resolve()
    target = ws / "POCKETCODE.md"
    top_items = []
    try:
        for p in sorted(ws.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            if p.name.startswith(".") and p.name not in (".env.example", ".github"):
                continue
            if p.name in ("__pycache__", "node_modules", ".venv", "venv", "dist", "build"):
                continue
            top_items.append(p.name + ("/" if p.is_dir() else ""))
    except OSError:
        pass

    stack_hints: List[str] = []
    commands: List[str] = []
    if (ws / "pyproject.toml").exists() or (ws / "requirements.txt").exists() or any(f.endswith(".py") for f in top_items):
        stack_hints.append("Python")
        commands.append("python3 -m unittest discover -v")
    if (ws / "package.json").exists():
        stack_hints.append("Node.js / JS/TS")
        try:
            pkg = json.loads((ws / "package.json").read_text(encoding="utf-8"))
            scripts = pkg.get("scripts") or {}
            for key in ("test", "lint", "build", "dev"):
                if key in scripts:
                    commands.append(f"npm run {key}  # {scripts[key]}")
        except (OSError, json.JSONDecodeError):
            pass
    if (ws / "go.mod").exists():
        stack_hints.append("Go")
        commands.append("go test ./...")
    if (ws / "Cargo.toml").exists():
        stack_hints.append("Rust")
        commands.append("cargo test")

    lines = [
        f"# {ws.name}",
        "",
        "Project instructions loaded automatically by PocketCode.",
        "",
        "## Stack",
        f"- {', '.join(stack_hints) if stack_hints else 'Describe language / framework here'}",
        "",
        "## Structure",
    ]
    if top_items:
        lines.extend(f"- `{item}`" for item in top_items[:16])
    else:
        lines.append("- (empty directory)")
    lines.extend(["", "## Common Commands"])
    if commands:
        lines.extend(f"- `{cmd}`" for cmd in commands)
    else:
        lines.append("- Add build/test/lint commands here")
    lines.extend(
        [
            "",
            "## Conventions",
            "- Keep changes minimal and verify with tests.",
            "- Write concise mobile-friendly summaries.",
            "",
        ]
    )
    target.write_text("\n".join(lines), encoding="utf-8")
    return target


@dataclass
class Session:
    messages: List[Dict[str, Any]] = field(default_factory=list)
    todos: List[Dict[str, str]] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost: float = 0.0
    cost_complete: bool = True
    turns: int = 0
    name: str = ""
    workspace: str = ""
    active_task: str = ""
    mode: str = ""
    always_allowed: List[str] = field(default_factory=list)

    def record_usage(self, config: Config, input_tokens: int, output_tokens: int) -> Optional[float]:
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
        turn_cost = config.estimate_cost(config.model, input_tokens, output_tokens)
        if turn_cost is None:
            self.cost_complete = False
        else:
            self.estimated_cost += turn_cost
        return turn_cost

    def last_assistant_text(self) -> str:
        for msg in reversed(self.messages):
            if msg.get("role") == "assistant" and msg.get("content"):
                return str(msg["content"])
        return ""

    def clear(self) -> None:
        self.messages.clear()
        self.todos.clear()
        self.input_tokens = 0
        self.output_tokens = 0
        self.estimated_cost = 0.0
        self.cost_complete = True
        self.turns = 0
        self.active_task = ""
        self.always_allowed.clear()

    def save(self, name: Optional[str] = None, directory: Optional[Path] = None) -> Path:
        base = directory or sessions_dir()
        base.mkdir(parents=True, exist_ok=True)
        if name:
            slug = _sanitize_name(name)
        elif self.name:
            slug = _sanitize_name(self.name)
        else:
            stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
            slug = f"chat-{stamp}"
        self.name = slug
        target = base / f"{slug}.json"
        payload = {
            "name": self.name,
            "workspace": self.workspace,
            "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "estimated_cost": self.estimated_cost,
            "cost_complete": self.cost_complete,
            "turns": self.turns,
            "active_task": self.active_task,
            "mode": self.mode,
            "always_allowed": self.always_allowed,
            "todos": self.todos,
            "messages": self.messages,
        }
        fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=base)
        tmp = Path(tmp_name)
        try:
            try:
                os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                pass
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(payload, indent=2) + "\n")
            tmp.replace(target)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        try:
            os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        return target

    @classmethod
    def load(cls, name: str, directory: Optional[Path] = None) -> "Session":
        base = directory or sessions_dir()
        slug = _sanitize_name(name)
        target = base / f"{slug}.json"
        if not target.exists():
            raw = base / name
            if raw.exists():
                target = raw
            else:
                raise FileNotFoundError(f"Session '{name}' not found.")
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            raise ValueError(f"Session '{name}' is unreadable or corrupted: {e}") from e
        if not isinstance(data, dict):
            raise ValueError(f"Session '{name}' has invalid format.")
        return cls(
            messages=list(data.get("messages") or []),
            todos=list(data.get("todos") or []),
            input_tokens=int(data.get("input_tokens") or 0),
            output_tokens=int(data.get("output_tokens") or 0),
            estimated_cost=float(data.get("estimated_cost") or 0.0),
            cost_complete=bool(data.get("cost_complete", True)),
            turns=int(data.get("turns") or 0),
            name=str(data.get("name") or slug),
            workspace=str(data.get("workspace") or ""),
            active_task=str(data.get("active_task") or ""),
            mode=str(data.get("mode") or ""),
            always_allowed=[str(t) for t in (data.get("always_allowed") or [])],
        )


def list_sessions(directory: Optional[Path] = None) -> List[Dict[str, Any]]:
    base = directory or sessions_dir()
    if not base.exists():
        return []
    items: List[Dict[str, Any]] = []
    for path in sorted(base.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            items.append(
                {
                    "name": data.get("name") or path.stem,
                    "workspace": str(data.get("workspace") or ""),
                    "turns": int(data.get("turns") or 0),
                    "messages": len(data.get("messages") or []),
                    "updated_at": str(data.get("updated_at") or "")[:19].replace("T", " "),
                }
            )
        except (OSError, json.JSONDecodeError):
            continue
    return items


def last_session_name(
    workspace: Optional[Path] = None,
    directory: Optional[Path] = None,
    require_workspace_match: bool = False,
) -> Optional[str]:
    """Return the most recent session name (preferring the current workspace)."""
    items = list_sessions(directory=directory)
    if not items:
        return None
    if workspace is not None:
        ws_str = str(workspace.resolve())
        for item in items:
            if item.get("workspace") == ws_str:
                return item["name"]
        if require_workspace_match:
            return None
    return items[0]["name"]
