"""Minimal MCP (Model Context Protocol) client: stdio and Streamable HTTP, stdlib only."""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import __version__
from .config import PROVIDERS, config_dir
from .tools import ToolResult, _truncate

PROTOCOL_VERSION = "2025-11-25"
PREFIX = "mcp__"
CONNECT_TIMEOUT = 30
CALL_TIMEOUT = 120
MAX_PAGES = 20
PROJECT_FILE = ".mcp.json"

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


class MCPError(Exception):
    pass


def clean(text: Any) -> str:
    """Strip terminal control characters from server-supplied text."""
    return _CONTROL.sub("", str(text))


# ---------------------------------------------------------------- config

def user_config_path() -> Path:
    return config_dir() / "mcp.json"


def _trust_path() -> Path:
    return config_dir() / "mcp_trust.json"


def _read_json(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise MCPError(f"Cannot read {path}: {e}") from e
    if not isinstance(data, dict):
        raise MCPError(f"{path} must contain a JSON object.")
    return data


def _write_private(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)


def _servers_in(path: Path) -> Dict[str, Dict[str, Any]]:
    servers = _read_json(path).get("mcpServers", {})
    if not isinstance(servers, dict):
        raise MCPError(f"'mcpServers' in {path} must be an object.")
    return {str(k): v for k, v in servers.items() if isinstance(v, dict)}


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def is_trusted(workspace: Path) -> bool:
    path = workspace / PROJECT_FILE
    try:
        return path.is_file() and _read_json(_trust_path()).get(str(path.resolve())) == _digest(path)
    except (MCPError, OSError):
        return False


def set_trust(workspace: Path, trusted: bool) -> str:
    path = workspace / PROJECT_FILE
    if trusted and not path.is_file():
        raise MCPError(f"No {PROJECT_FILE} in this directory.")
    data = _read_json(_trust_path())
    if trusted:
        data[str(path.resolve())] = _digest(path)
    else:
        data.pop(str(path.resolve()), None)
    _write_private(_trust_path(), data)
    return f"{'Trusted' if trusted else 'Untrusted'} {path}"


def load_servers(workspace: Path) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    """Merge user and (only if trusted) project servers. Returns (servers, warnings)."""
    servers: Dict[str, Dict[str, Any]] = {}
    warnings: List[str] = []
    try:
        servers.update(_servers_in(user_config_path()))
    except MCPError as e:
        warnings.append(str(e))
    project = workspace / PROJECT_FILE
    if project.is_file():
        if is_trusted(workspace):
            try:
                for name, spec in _servers_in(project).items():
                    if name in servers:
                        warnings.append(f"Project server '{name}' ignored: name already used in user config.")
                    else:
                        servers[name] = spec
            except MCPError as e:
                warnings.append(str(e))
        else:
            warnings.append(
                f"{PROJECT_FILE} found but not trusted (it can run commands). "
                "Review it, then run /mcp trust."
            )
    return servers, warnings


def add_server(name: str, spec: Dict[str, Any]) -> Path:
    data = _read_json(user_config_path())
    data.setdefault("mcpServers", {})[name] = spec
    _write_private(user_config_path(), data)
    return user_config_path()


def remove_server(name: str) -> bool:
    data = _read_json(user_config_path())
    if name not in data.get("mcpServers", {}):
        return False
    del data["mcpServers"][name]
    _write_private(user_config_path(), data)
    return True


def _expand(value: Any) -> str:
    """Expand ${VAR} and ${VAR:-default}."""
    def sub(m: "re.Match[str]") -> str:
        val = os.environ.get(m.group(1))
        if val is None:
            if m.group(2) is None:
                raise MCPError(f"Environment variable {m.group(1)} is not set.")
            return m.group(2)
        return val

    return re.sub(r"\$\{(\w+)(?::-([^}]*))?\}", sub, str(value))


# ---------------------------------------------------------------- transports

class StdioTransport:
    def __init__(self, spec: Dict[str, Any], cwd: Path):
        command = _expand(spec["command"])
        args = [_expand(a) for a in spec.get("args") or []]
        env = dict(os.environ)
        # Do not hand our model API keys to third-party servers unless configured.
        for key in {p.env_var for p in PROVIDERS.values()} | {"POCKETCODE_API_KEY"}:
            env.pop(key, None)
        env.update({str(k): _expand(v) for k, v in (spec.get("env") or {}).items()})
        try:
            self.proc = subprocess.Popen(
                [shutil.which(command, path=env.get("PATH")) or command, *args],
                cwd=cwd,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,  # Ctrl+C in the REPL must not kill servers
            )
        except OSError as e:
            raise MCPError(f"Cannot start '{command}': {e}") from e
        self.inbox: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue()
        self.stderr: "deque[str]" = deque(maxlen=5)
        self.readers = [threading.Thread(target=target, daemon=True)
                        for target in (self._read_stdout, self._read_stderr)]
        for thread in self.readers:
            thread.start()

    def _read_stdout(self) -> None:
        assert self.proc.stdout
        for raw in self.proc.stdout:
            try:
                msg = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if isinstance(msg, dict):
                self.inbox.put(msg)
        self.inbox.put(None)

    def _read_stderr(self) -> None:
        assert self.proc.stderr
        for raw in self.proc.stderr:
            self.stderr.append(raw.decode("utf-8", errors="replace").rstrip())

    def send(self, msg: Dict[str, Any]) -> None:
        assert self.proc.stdin
        try:
            self.proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
            self.proc.stdin.flush()
        except (OSError, ValueError) as e:
            raise MCPError(self._exit_message()) from e

    def _exit_message(self) -> str:
        tail = clean(" | ".join(self.stderr))[-300:]
        return "Server process exited." + (f" {tail}" if tail else "")

    def request(self, msg: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        self.send(msg)
        deadline = time.monotonic() + timeout
        try:
            while True:
                try:
                    reply = self.inbox.get(timeout=max(0.0, deadline - time.monotonic()))
                except queue.Empty:
                    self._cancel(msg)
                    raise MCPError(f"Timed out after {timeout:.0f}s.") from None
                if reply is None:
                    self.inbox.put(None)
                    raise MCPError(self._exit_message())
                if "method" in reply:
                    if "id" in reply:  # server-to-client request
                        answer: Dict[str, Any] = {"jsonrpc": "2.0", "id": reply["id"]}
                        if reply["method"] == "ping":
                            answer["result"] = {}
                        else:
                            answer["error"] = {"code": -32601, "message": "Method not supported"}
                        self.send(answer)
                    continue
                if reply.get("id") == msg["id"]:
                    return reply
        except KeyboardInterrupt:
            self._cancel(msg)
            raise

    def _cancel(self, msg: Dict[str, Any]) -> None:
        if msg.get("method") == "initialize":
            return
        try:
            self.send({"jsonrpc": "2.0", "method": "notifications/cancelled",
                       "params": {"requestId": msg["id"]}})
        except MCPError:
            pass

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.kill()
            try:
                self.proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        for thread in self.readers:
            thread.join(timeout=1)
        for thread, pipe in zip(self.readers, (self.proc.stdout, self.proc.stderr)):
            if pipe and not thread.is_alive():
                pipe.close()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None  # never forward auth headers to another host


class HttpTransport:
    def __init__(self, spec: Dict[str, Any]):
        self.url = _expand(spec["url"])
        if not self.url.lower().startswith(("http://", "https://")):
            raise MCPError("URL must start with http:// or https://")
        self.headers = {str(k): _expand(v) for k, v in (spec.get("headers") or {}).items()}
        self.session_id: Optional[str] = None
        self.version: Optional[str] = None
        self.opener = urllib.request.build_opener(_NoRedirect)

    def _open(self, msg: Optional[Dict[str, Any]], timeout: float, method: str = "POST"):
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": f"pocketcode/{__version__}",
            **self.headers,
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.version:
            headers["MCP-Protocol-Version"] = self.version
        data = json.dumps(msg).encode("utf-8") if msg is not None else None
        req = urllib.request.Request(self.url, data=data, headers=headers, method=method)
        return self.opener.open(req, timeout=timeout)

    def send(self, msg: Dict[str, Any]) -> None:
        try:
            with self._open(msg, CONNECT_TIMEOUT):
                pass
        except (OSError, ValueError) as e:
            raise MCPError(f"HTTP error: {e}") from e

    def request(self, msg: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        deadline = time.monotonic() + timeout
        try:
            with self._open(msg, timeout) as resp:
                self.session_id = resp.headers.get("Mcp-Session-Id") or self.session_id
                if "text/event-stream" not in (resp.headers.get("Content-Type") or ""):
                    reply = json.loads(resp.read().decode("utf-8"))
                    if isinstance(reply, dict):
                        return reply
                    raise MCPError("Invalid response from server.")
                data: List[str] = []
                for raw in resp:
                    if time.monotonic() > deadline:
                        break
                    line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    if line.startswith("data:"):
                        data.append(line[5:].lstrip(" "))
                    elif not line and data:
                        try:
                            reply = json.loads("\n".join(data))
                        except ValueError:
                            reply = None
                        data = []
                        if isinstance(reply, dict) and "method" not in reply and reply.get("id") == msg["id"]:
                            return reply
                raise MCPError("Stream ended without a response.")
        except urllib.error.HTTPError as e:
            if e.code == 404 and self.session_id:
                self.session_id = None
                raise MCPError("Session expired. Run /mcp reload.") from e
            hint = " Check the server's auth headers." if e.code in (401, 403) else ""
            raise MCPError(f"HTTP {e.code}.{hint}") from e
        except (OSError, ValueError) as e:
            raise MCPError(f"HTTP error: {e}") from e

    def close(self) -> None:
        if not self.session_id:
            return
        try:
            with self._open(None, 3, method="DELETE"):
                pass
        except (OSError, ValueError):
            pass


# ---------------------------------------------------------------- client

class MCPClient:
    def __init__(self, name: str, spec: Dict[str, Any], workspace: Path):
        self.name = name
        self.next_id = 0
        if spec.get("url"):
            self.transport: Any = HttpTransport(spec)
        elif spec.get("command"):
            self.transport = StdioTransport(spec, workspace)
        else:
            raise MCPError("Server needs a 'command' or a 'url'.")
        try:
            init = self.request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "pocketcode", "version": __version__},
                },
                CONNECT_TIMEOUT,
            )
            if isinstance(self.transport, HttpTransport):
                self.transport.version = str(init.get("protocolVersion") or PROTOCOL_VERSION)
            self.transport.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            self.tools = self._list_tools() if "tools" in (init.get("capabilities") or {}) else []
        except BaseException:
            self.transport.close()
            raise

    def request(self, method: str, params: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        self.next_id += 1
        msg = {"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params}
        reply = self.transport.request(msg, timeout)
        if "error" in reply:
            err = reply["error"] if isinstance(reply["error"], dict) else {}
            raise MCPError(clean(err.get("message") or reply["error"]))
        result = reply.get("result")
        return result if isinstance(result, dict) else {}

    def _list_tools(self) -> List[Dict[str, Any]]:
        tools: List[Dict[str, Any]] = []
        cursor = None
        for _ in range(MAX_PAGES):
            res = self.request("tools/list", {"cursor": cursor} if cursor else {}, CONNECT_TIMEOUT)
            tools += [t for t in res.get("tools") or [] if isinstance(t, dict) and t.get("name")]
            cursor = res.get("nextCursor")
            if not cursor:
                break
        return tools


def _tool_name(server: str, tool: str) -> str:
    """Provider-safe name: [A-Za-z0-9_-], at most 64 chars."""
    raw = f"{PREFIX}{server}__{tool}"
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", raw)
    if safe != raw or len(safe) > 64:
        safe = f"{safe[:55]}_{hashlib.sha1(raw.encode()).hexdigest()[:8]}"
    return safe


def _format_result(result: Dict[str, Any]) -> str:
    parts: List[str] = []
    for block in result.get("content") or []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        resource = block.get("resource") if isinstance(block.get("resource"), dict) else {}
        if kind == "text":
            parts.append(str(block.get("text", "")))
        elif kind == "resource" and "text" in resource:
            parts.append(f"[{resource.get('uri', 'resource')}]\n{resource['text']}")
        elif kind == "resource_link":
            parts.append(f"[resource link: {block.get('uri', '?')}]")
        else:
            parts.append(f"[{kind} content omitted]")
    if not parts and result.get("structuredContent") is not None:
        parts.append(json.dumps(result["structuredContent"]))
    return "\n".join(parts) or "(no output)"


class MCPManager:
    """Connects servers lazily and exposes their tools to the agent."""

    def __init__(self, workspace: Path):
        self.workspace = workspace
        self.clients: Dict[str, MCPClient] = {}
        self.errors: Dict[str, str] = {}
        self.warnings: List[str] = []
        self.routes: Dict[str, Tuple[MCPClient, str]] = {}
        self.schemas: List[Dict[str, Any]] = []
        self.connected = False
        atexit.register(self.close)

    def connect(self) -> List[str]:
        """Connect once. Returns new messages to show the user."""
        if self.connected:
            return []
        self.connected = True
        servers, self.warnings = load_servers(self.workspace)
        messages = list(self.warnings)
        for name, spec in servers.items():
            if spec.get("disabled"):
                continue
            try:
                client = MCPClient(name, spec, self.workspace)
            except Exception as e:  # one bad server must not break the agent
                self.errors[name] = clean(e)
                messages.append(f"MCP '{clean(name)}' failed: {clean(e)}")
                continue
            self.clients[name] = client
            for tool in client.tools:
                public = _tool_name(name, str(tool["name"]))
                if public in self.routes:
                    continue
                schema = tool.get("inputSchema")
                schema = dict(schema) if isinstance(schema, dict) else {}
                schema.pop("$schema", None)
                schema.setdefault("type", "object")
                schema.setdefault("properties", {})
                self.routes[public] = (client, str(tool["name"]))
                self.schemas.append({
                    "name": public,
                    "description": str(tool.get("description") or tool["name"])[:1024],
                    "parameters": schema,
                })
        return messages

    def call(self, public_name: str, args: Dict[str, Any]) -> ToolResult:
        route = self.routes.get(public_name)
        if not route:
            return ToolResult(f"Error: unknown MCP tool '{public_name}'", is_error=True, summary="unknown")
        if "_raw" in args:
            return ToolResult(f"Error: invalid JSON arguments: {args['_raw']}", is_error=True, summary="bad args")
        client, tool = route
        try:
            result = client.request("tools/call", {"name": tool, "arguments": args}, CALL_TIMEOUT)
        except KeyboardInterrupt:
            return ToolResult("MCP call interrupted by user.", is_error=True, summary="interrupted")
        except MCPError as e:
            return ToolResult(f"MCP error: {e}", is_error=True, summary=clean(e)[:60])
        is_error = bool(result.get("isError"))
        return ToolResult(_truncate(_format_result(result)), is_error=is_error,
                          summary="error" if is_error else "ok")

    def close(self) -> None:
        for client in self.clients.values():
            client.transport.close()
        self.clients.clear()
        self.routes.clear()
        self.schemas.clear()
        self.errors.clear()
        self.connected = False


# ---------------------------------------------------------------- commands

USAGE = """MCP commands (use `pc mcp ...` or `/mcp ...`):
  list                      servers, status, tools
  add NAME URL [-H "K: V"]  add HTTP server
  add NAME [-e K=V] -- CMD [ARGS]
                            add stdio server
  remove NAME
  reload                    reconnect (REPL only)
  trust | untrust           allow this repo's .mcp.json"""


def parse_add(argv: List[str]) -> Tuple[str, Dict[str, Any]]:
    if not argv:
        raise MCPError("Usage: add NAME URL | add NAME -- CMD [ARGS]")
    name, rest = argv[0], argv[1:]
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name):
        raise MCPError("Name: 1-32 letters, digits, '-' or '_'.")
    env: Dict[str, str] = {}
    headers: Dict[str, str] = {}
    while rest and rest[0] in ("-e", "-H"):
        flag, value = rest[0], rest[1] if len(rest) > 1 else ""
        sep = "=" if flag == "-e" else ":"
        key, found, val = value.partition(sep)
        if not found or not key.strip():
            raise MCPError(f"{flag} needs KEY{sep}VALUE")
        (env if flag == "-e" else headers)[key.strip()] = val.strip()
        rest = rest[2:]
    if rest and rest[0] != "--" and rest[0].lower().startswith(("http://", "https://")):
        url, tail = rest[0], rest[1:]
        while len(tail) >= 2 and tail[0] == "-H" and ":" in tail[1]:
            key, _, val = tail[1].partition(":")
            headers[key.strip()] = val.strip()
            tail = tail[2:]
        if tail or env:
            raise MCPError("HTTP servers take only a URL and -H headers.")
        return name, {"url": url, **({"headers": headers} if headers else {})}
    if rest[:1] == ["--"]:
        rest = rest[1:]
    if not rest or headers:
        raise MCPError("stdio servers need a command (and use -e, not -H).")
    spec: Dict[str, Any] = {"command": rest[0], "args": rest[1:]}
    if env:
        spec["env"] = env
    return name, spec


def run_command(argv: List[str], manager: MCPManager, ui: Any) -> int:
    sub = argv[0].lower() if argv else "list"
    try:
        if sub == "add":
            name, spec = parse_add(argv[1:])
            path = add_server(name, spec)
            manager.close()
            ui.success(f"Added '{name}' to {path}")
        elif sub in ("remove", "rm") and len(argv) == 2:
            if not remove_server(argv[1]):
                ui.warn(f"No user server named '{argv[1]}'.")
                return 1
            manager.close()
            ui.success(f"Removed '{argv[1]}'.")
        elif sub in ("trust", "untrust"):
            project = manager.workspace / PROJECT_FILE
            if sub == "trust" and project.is_file():
                ui.write_line(clean(project.read_text(encoding="utf-8", errors="replace"))[:4000])
            ui.success(set_trust(manager.workspace, sub == "trust"))
            manager.close()
        elif sub in ("list", "reload"):
            if sub == "reload":
                manager.close()
            manager.connect()
            for warning in manager.warnings:
                ui.warn(warning)
            for name, client in manager.clients.items():
                ui.write_line(ui.bold(f"{clean(name)}: {len(client.tools)} tools"))
                for public, (owner, tool) in manager.routes.items():
                    if owner is client:
                        ui.write_line(ui.dim(f"  {clean(tool)}"))
            for name, error in manager.errors.items():
                ui.error(f"{clean(name)}: {error}")
            if not manager.clients and not manager.errors:
                ui.info("No MCP servers. Try: pc mcp add NAME -- CMD")
        else:
            ui.write_line(USAGE)
            return 0 if sub == "help" else 1
    except (MCPError, OSError) as e:
        ui.error(str(e))
        return 1
    return 0
