"""Agentic loop with tool execution, permission modes, streaming, and compaction."""

from __future__ import annotations

import json
import platform
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set

from .config import Config, is_termux
from .mcp import PREFIX as MCP_PREFIX, MCPManager, clean
from .providers import ModelResponse, ProviderError, complete
from .session import Session, find_project_instructions
from .tools import (
    EXEC_TOOLS,
    META_TOOLS,
    READ_ONLY_TOOLS,
    TOOL_SCHEMAS,
    WRITE_TOOLS,
    EditCheckpoint,
    capture_checkpoint,
    execute_tool,
    preview_tool_call,
    restore_checkpoint,
    summarize_tool_call,
)
from .ui import UI


TASK_MAX_STEPS = 60
_TRIM_KEEP_RECENT = 6
_TRIM_OVER = 1500

_GREETINGS = {"hi", "hello", "hey", "yo", "thanks", "thank you", "ok", "okay", "good morning", "good night"}
_NEEDS_TOOLS = re.compile(
    r"[@/\\`]|\w\.\w|\b(this|that|these|my|our|it|here|file|files|folder|repo|project|code|error|bug|"
    r"run|list|read|fix|edit|write|create|add|delete|test|install|search|find|git)\b"
)


def is_simple_query(text: str) -> bool:
    """True only for greetings and short general questions that need no tools."""
    t = text.strip().lower()
    if not t or "\n" in t or len(t) > 120:
        return False
    bare = t.rstrip("!.? ")
    if bare in _GREETINGS:
        return True
    if not re.match(r"(what is|what are|what's|define) ", bare):
        return False
    return not _NEEDS_TOOLS.search(bare)


def _trim_messages_for_request(messages: List[Dict]) -> List[Dict]:
    """Return a copy with large, old tool output shortened. The session is not changed."""
    cutoff = len(messages) - _TRIM_KEEP_RECENT
    out = []
    for i, msg in enumerate(messages):
        content = msg.get("content")
        if i < cutoff and msg.get("role") == "tool" and isinstance(content, str) and len(content) > _TRIM_OVER:
            msg = {**msg, "content": content[:500] + "\n[old tool output trimmed]"}
        out.append(msg)
    return out


def build_system_prompt(workspace: Path, mode: str, active_task: str = "") -> str:
    env_label = "Termux (Android)" if is_termux() else f"{platform.system()} {platform.machine()}"
    mode_note = {
        "ask": "You can inspect files freely and request edits/commands (user confirms writes and shell commands).",
        "auto": "File edits are auto-approved; shell commands require user confirmation.",
        "yolo": "All tools run without confirmation. Be extra careful with destructive commands.",
        "plan": "PLAN MODE (read-only): write_file, edit_file, and run_command are blocked. Inspect and propose a clear plan.",
        "task": "TASK MODE: work through the whole goal step by step. File edits are auto-approved; shell commands require user confirmation.",
    }.get(mode, "")
    lines = [
        "You are PocketCode, a concise, expert coding agent running in a mobile terminal.",
        f"Environment: {env_label}",
        f"Workspace: {workspace.resolve()}",
        f"Permission mode: {mode}. {mode_note}",
        "",
        "Guidelines:",
        "- Keep responses concise and well-structured for a narrow phone screen.",
        "- Read files before editing them. Prefer edit_file for targeted changes.",
        "- For multi-step tasks (3+ steps), use manage_todos to show live progress.",
        "- Never invent file contents or command results; use tools to verify.",
        "- After making edits, run relevant tests or checks if helpful.",
        "- Avoid overly wide tables or verbose boilerplate.",
    ]
    if mode == "task" and active_task:
        lines.append("")
        lines.append(f"Active task: {active_task}")
        lines.append("Track progress with manage_todos and verify the result before finishing.")
    extra = find_project_instructions(workspace)
    if extra:
        lines.append("")
        lines.append(extra)
    return "\n".join(lines)


@dataclass
class RunResult:
    text: str = ""
    steps: int = 0
    interrupted: bool = False
    error: Optional[str] = None
    turn_input_tokens: int = 0
    turn_output_tokens: int = 0
    elapsed_s: float = 0.0


class Agent:
    def __init__(
        self,
        config: Config,
        ui: UI,
        workspace: Path,
        session: Optional[Session] = None,
        non_interactive: bool = False,
        completion_fn: Optional[Callable[..., ModelResponse]] = None,
        mcp: Optional[MCPManager] = None,
    ):
        self.mcp = mcp
        self.config = config
        self.ui = ui
        self.workspace = workspace.resolve()
        self.session = session or Session(workspace=str(self.workspace))
        if not self.session.workspace:
            self.session.workspace = str(self.workspace)
        self.non_interactive = non_interactive
        self.always_allowed: Set[str] = set(self.session.always_allowed)
        self.read_scope: Optional[str] = None  # "workspace" or "device", asked on first read
        self.undo_stack: List[EditCheckpoint] = []
        self._complete = completion_fn or complete

    def sync_and_save(self) -> Optional[Path]:
        """Copy mode and approvals into the session; write it if persistent mode is on."""
        self.session.mode = self.config.mode
        self.session.always_allowed = sorted(self.always_allowed)
        if not self.config.persistent:
            return None
        try:
            return self.session.save()
        except OSError as e:
            self.ui.warn(f"Auto-save failed: {e}")
            return None

    def undo_last_edit(self) -> tuple[bool, str]:
        if not self.undo_stack:
            return False, "Nothing to undo in this session."
        cp = self.undo_stack.pop()
        try:
            return True, restore_checkpoint(cp)
        except OSError as e:
            return False, f"Failed to undo {cp.display_path}: {e}"

    def _active_tools(self) -> List[Dict]:
        if self.config.mode == "plan":
            allowed = READ_ONLY_TOOLS | META_TOOLS
            return [t for t in TOOL_SCHEMAS if t["name"] in allowed]
        if self.mcp is None:
            return TOOL_SCHEMAS
        for message in self.mcp.connect():
            self.ui.warn(message)
        return TOOL_SCHEMAS + self.mcp.schemas

    def _needs_confirmation(self, tool_name: str) -> bool:
        if tool_name in READ_ONLY_TOOLS or tool_name in META_TOOLS:
            return False
        if tool_name in self.always_allowed:
            return False
        mode = self.config.mode
        if mode == "yolo":
            return False
        if mode in ("auto", "task") and tool_name in WRITE_TOOLS:
            return False
        return True

    def _workspace_only(self) -> bool:
        """Ask once per session how far the model's read tools may reach."""
        if self.read_scope is None:
            if self.non_interactive:
                return True
            self.read_scope = self.ui.choose_read_scope(str(self.workspace))
        return self.read_scope != "device"

    def run_turn(self, user_text: str) -> RunResult:
        started = time.monotonic()
        result = RunResult()
        try:
            self._run_steps(user_text, result)
        finally:
            result.elapsed_s = time.monotonic() - started
            self.sync_and_save()
        return result

    def _run_steps(self, user_text: str, result: RunResult) -> RunResult:
        self.session.messages.append({"role": "user", "content": user_text})
        self.session.turns += 1
        task = self.config.mode == "task"
        system_prompt = build_system_prompt(self.workspace, self.config.mode, self.session.active_task)
        # Anthropic requires tool definitions once the history contains tool calls.
        has_calls = any(m.get("tool_calls") for m in self.session.messages)
        needs_tools = task or not is_simple_query(user_text) or (
            has_calls and self.config.preset().protocol == "anthropic"
        )
        # Skipped for small talk so MCP servers are not started needlessly.
        tools = self._active_tools() if needs_tools else []
        effort = self.config.reasoning_effort
        if task and effort == "low":
            effort = "medium"
        max_steps = max(self.config.max_steps, TASK_MAX_STEPS) if task else self.config.max_steps

        for step in range(1, max_steps + 1):
            result.steps = step
            if step > 1:
                self.sync_and_save()
            streamed_any = False

            def on_delta(chunk: str) -> None:
                nonlocal streamed_any
                if not streamed_any:
                    streamed_any = True
                self.ui.write(chunk)
                partial.append(chunk)

            partial: List[str] = []
            thought_streamed = False

            def on_thinking(chunk: str, fresh: bool) -> None:
                nonlocal thought_streamed
                thought_streamed = True
                self.ui.thought_delta(chunk, fresh)

            extra = {"on_thinking_delta": on_thinking} if hasattr(self.ui, "thought_delta") else {}

            try:
                response = self._complete(
                    self.config,
                    system_prompt,
                    _trim_messages_for_request(self.session.messages),
                    tools,
                    on_text_delta=on_delta,
                    stream=self.config.stream,
                    reasoning_effort=effort,
                    on_status=lambda status: self.ui.write_line(self.ui.dim(f"  {status}")),
                    **extra,
                )
            except KeyboardInterrupt:
                if streamed_any:
                    self.ui.write_line()
                self.ui.warn("Interrupted.")
                if partial:
                    self.session.messages.append({"role": "assistant", "content": "".join(partial)})
                result.interrupted = True
                return result
            except ProviderError as e:
                if streamed_any:
                    self.ui.write_line()
                result.error = str(e)
                return result

            if streamed_any and not response.text.endswith("\n"):
                self.ui.write_line()

            result.turn_input_tokens += response.usage.input_tokens
            result.turn_output_tokens += response.usage.output_tokens
            self.session.record_usage(
                self.config,
                response.usage.input_tokens,
                response.usage.output_tokens,
            )

            if response.reasoning and not thought_streamed and hasattr(self.ui, "thought"):
                self.ui.thought(response.reasoning)

            assistant_msg: Dict = {"role": "assistant", "content": response.text}
            if response.reasoning:
                assistant_msg["reasoning"] = response.reasoning[:8000]
            if response.thinking_blocks:
                assistant_msg["thinking_blocks"] = response.thinking_blocks
                assistant_msg["model"] = self.config.model
            if response.tool_calls:
                assistant_msg["tool_calls"] = [
                    {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                    for tc in response.tool_calls
                ]
            self.session.messages.append(assistant_msg)
            result.text = response.text

            if not response.tool_calls:
                if self.config.notify_on_done and step >= 2:
                    self.ui.notify("PocketCode done", response.text.strip()[:120] or "Task complete.")
                return result

            # Execute requested tools in order.
            for tc in response.tool_calls:
                if getattr(self.ui, "stopped", lambda: False)():
                    # Every tool call needs a result, or the next request is rejected.
                    self.session.messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "name": tc.name,
                            "content": "Stopped by the user before this ran.",
                            "is_error": True,
                        }
                    )
                    result.interrupted = True
                    continue
                if tc.name == "manage_todos":
                    raw_items = tc.arguments.get("items") if isinstance(tc.arguments, dict) else []
                    clean_items = []
                    if isinstance(raw_items, list):
                        for item in raw_items[:20]:
                            if isinstance(item, dict) and item.get("text"):
                                st = str(item.get("status", "pending")).lower()
                                if st not in ("pending", "in_progress", "done"):
                                    st = "pending"
                                clean_items.append({"text": str(item["text"]), "status": st})
                    self.session.todos = clean_items
                    self.ui.show_todos(clean_items)
                    self.session.messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "name": tc.name,
                            "content": f"Updated todo list ({len(clean_items)} items).",
                            "is_error": False,
                        }
                    )
                    continue

                is_mcp = self.mcp is not None and tc.name.startswith(MCP_PREFIX)
                summary = clean(summarize_tool_call(tc.name, tc.arguments)) if is_mcp else summarize_tool_call(tc.name, tc.arguments)
                is_write = tc.name in WRITE_TOOLS
                is_exec = tc.name in EXEC_TOOLS or is_mcp
                self.ui.tool_start(summary, is_write=is_write, is_exec=is_exec)

                # Block mutating tools in plan mode even if model hallucinates one.
                if self.config.mode == "plan" and tc.name not in (READ_ONLY_TOOLS | META_TOOLS):
                    self.ui.tool_done("blocked (plan mode)", is_error=True)
                    self.session.messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "name": tc.name,
                            "content": "Blocked: currently in read-only plan mode.",
                            "is_error": True,
                        }
                    )
                    continue

                if self._needs_confirmation(tc.name):
                    if self.non_interactive:
                        self.ui.tool_done("denied (non-interactive; pass --yes)", is_error=True)
                        self.session.messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "name": tc.name,
                                "content": "Permission denied in non-interactive mode. User did not pass --yes.",
                                "is_error": True,
                            }
                        )
                        continue

                    if is_mcp:
                        preview = clean(json.dumps(tc.arguments, indent=2, ensure_ascii=False))
                        if len(preview) > 1500:
                            preview = preview[:1500] + f"\n... ({len(preview) - 1500} more chars)"
                    else:
                        preview = preview_tool_call(tc.name, tc.arguments, self.workspace)
                    decision, note = self.ui.confirm_tool(tc.name, summary, preview)
                    if decision == "always":
                        self.always_allowed.add(tc.name)
                    elif decision in ("no", "note"):
                        msg = (
                            f"User skipped this action with note: {note}"
                            if note
                            else "User declined this action."
                        )
                        self.ui.tool_done("skipped", is_error=True)
                        self.session.messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "name": tc.name,
                                "content": msg,
                                "is_error": True,
                            }
                        )
                        continue

                cp = capture_checkpoint(tc.name, tc.arguments, self.workspace)
                workspace_only = tc.name in READ_ONLY_TOOLS and self._workspace_only()
                if is_mcp:
                    tool_res = self.mcp.call(tc.name, tc.arguments if isinstance(tc.arguments, dict) else {})
                else:
                    tool_res = execute_tool(tc.name, tc.arguments, self.workspace, workspace_only)
                if cp is not None and not tool_res.is_error:
                    self.undo_stack.append(cp)
                    if len(self.undo_stack) > 30:
                        self.undo_stack.pop(0)
                self.ui.tool_done(tool_res.summary, is_error=tool_res.is_error)
                self.session.messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "name": tc.name,
                        "content": tool_res.content,
                        "is_error": tool_res.is_error,
                    }
                )

            if result.interrupted:
                return result

        self.ui.warn(f"Reached max steps ({max_steps}). Reply to continue.")
        if self.config.notify_on_done:
            self.ui.notify("PocketCode paused", f"Reached max steps ({max_steps}).")
        return result

    def compact(self) -> str:
        """Summarize conversation history to save context and API cost."""
        if len(self.session.messages) < 4:
            return "Nothing to compact yet."

        prompt = (
            "Summarize this coding session so we can continue seamlessly. "
            "Include: goal, files read/modified, key decisions, commands/tests run, and open next steps. "
            "Be concise (under 250 words)."
        )
        compact_messages = list(self.session.messages) + [{"role": "user", "content": prompt}]
        resp = self._complete(
            self.config,
            "You summarize coding conversations accurately and concisely.",
            compact_messages,
            [],
            on_text_delta=None,
            stream=False,
        )
        self.session.record_usage(self.config, resp.usage.input_tokens, resp.usage.output_tokens)
        summary = resp.text.strip()
        if not summary:
            return "Compaction returned empty summary; history unchanged."
        old_count = len(self.session.messages)
        self.session.messages = [
            {
                "role": "user",
                "content": f"[Previous conversation summary]\n{summary}",
            },
            {
                "role": "assistant",
                "content": "Understood. I have the session context ready—what's next?",
            },
        ]
        return f"Compacted {old_count} messages → 2 summary messages."
