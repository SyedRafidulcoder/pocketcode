"""Session persistence, usage/cost tracking, and project instruction loading."""

from __future__ import annotations

import datetime
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import Config, sessions_dir

INSTRUCTION_FILES = ("POCKETCODE.md", "CLAUDE.md", "AGENTS.md")
MAX_INSTRUCTION_CHARS = 8000


def _sanitize_name(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", name.strip()).strip("-.")
    return cleaned[:64] or "session"


def find_project_instructions(workspace: Path) -> Optional[str]:
    """Load POCKETCODE.md, CLAUDE.md, or AGENTS.md from workspace (or parent git root)."""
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
                try:
                    text = candidate.read_text(encoding="utf-8", errors="replace").strip()
                    if text:
                        if len(text) > MAX_INSTRUCTION_CHARS:
                            text = text[:MAX_INSTRUCTION_CHARS] + "\n... [truncated]"
                        return f"# Project instructions ({candidate.name})\n{text}"
                except OSError:
                    continue
    return None


@dataclass
class Session:
    messages: List[Dict[str, Any]] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost: float = 0.0
    cost_complete: bool = True
    turns: int = 0
    name: str = ""
    workspace: str = ""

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
        self.input_tokens = 0
        self.output_tokens = 0
        self.estimated_cost = 0.0
        self.cost_complete = True
        self.turns = 0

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
            "messages": self.messages,
        }
        target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        return target

    @classmethod
    def load(cls, name: str, directory: Optional[Path] = None) -> "Session":
        base = directory or sessions_dir()
        slug = _sanitize_name(name)
        target = base / f"{slug}.json"
        if not target.exists():
            # Allow passing literal filename ending in .json
            raw = base / name
            if raw.exists():
                target = raw
            else:
                raise FileNotFoundError(f"Session '{name}' not found.")
        data = json.loads(target.read_text(encoding="utf-8"))
        return cls(
            messages=list(data.get("messages") or []),
            input_tokens=int(data.get("input_tokens") or 0),
            output_tokens=int(data.get("output_tokens") or 0),
            estimated_cost=float(data.get("estimated_cost") or 0.0),
            cost_complete=bool(data.get("cost_complete", True)),
            turns=int(data.get("turns") or 0),
            name=str(data.get("name") or slug),
            workspace=str(data.get("workspace") or ""),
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
                    "turns": int(data.get("turns") or 0),
                    "messages": len(data.get("messages") or []),
                    "updated_at": str(data.get("updated_at") or "")[:19].replace("T", " "),
                }
            )
        except (OSError, json.JSONDecodeError):
            continue
    return items
