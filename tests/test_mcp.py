import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
from pathlib import Path
from unittest import mock

from pocketcode import mcp
from pocketcode.agent import Agent
from pocketcode.config import Config
from pocketcode.providers import ModelResponse, ToolCall
from pocketcode.ui import UI

HANDLER = r'''
def reply(m):
    method = m["method"]
    if method == "initialize":
        return {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}}
    if method == "tools/list":
        if not m["params"]:
            return {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}], "nextCursor": "2"}
        return {"tools": [{"name": "dot.name"}]}
    return {"content": [{"type": "text", "text": "got " + m["params"]["arguments"].get("x", "")}]}
'''
STDIO = HANDLER + r'''
import json, sys
for line in sys.stdin:
    m = json.loads(line)
    if "id" in m and "method" in m:
        print(json.dumps({"jsonrpc": "2.0", "id": 99, "method": "ping"}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": reply(m)}), flush=True)
'''
exec(HANDLER)


class Http(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        m = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "id" not in m:
            self.send_response(202)
            self.end_headers()
            return
        body = "event: message\ndata: " + json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": reply(m)}) + "\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(body.encode())


class McpTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.ws / "cfg")})
        env.start()
        self.addCleanup(env.stop)

    def manager(self):
        m = mcp.MCPManager(self.ws)
        self.addCleanup(m.close)
        return m

    def check(self, manager):
        self.assertEqual(manager.connect(), [])
        self.assertEqual(len(manager.schemas), 2)
        self.assertRegex(manager.schemas[1]["name"], r"^[A-Za-z0-9_-]{1,64}$")
        self.assertEqual(manager.call("mcp__t__echo", {"x": "hi"}).content, "got hi")

    def test_stdio(self):
        mcp.add_server("t", {"command": sys.executable, "args": ["-c", STDIO]})
        self.check(self.manager())

    def test_http(self):
        server = HTTPServer(("127.0.0.1", 0), Http)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        mcp.add_server("t", {"url": f"http://127.0.0.1:{server.server_port}/mcp"})
        self.check(self.manager())

    def test_project_file_needs_trust_and_edit_revokes(self):
        f = self.ws / ".mcp.json"
        f.write_text('{"mcpServers": {"p": {"command": "x"}}}')
        self.assertEqual(mcp.load_servers(self.ws)[0], {})
        mcp.set_trust(self.ws, True)
        self.assertIn("p", mcp.load_servers(self.ws)[0])
        f.write_text('{"mcpServers": {"p": {"command": "evil"}}}')
        self.assertEqual(mcp.load_servers(self.ws)[0], {})

    def test_bad_server_does_not_raise(self):
        mcp.add_server("bad", {"command": "definitely-not-a-command"})
        self.assertEqual(len(self.manager().connect()), 1)

    def test_parse_add(self):
        self.assertEqual(mcp.parse_add(["a", "-e", "K=v", "--", "c", "-y"])[1],
                         {"command": "c", "args": ["-y"], "env": {"K": "v"}})
        self.assertEqual(mcp.parse_add(["a", "https://h/mcp", "-H", "A: b"])[1]["headers"], {"A": "b"})

    def test_agent_denies_without_approval_and_runs_in_yolo(self):
        mcp.add_server("t", {"command": sys.executable, "args": ["-c", STDIO]})
        for mode, expected in (("ask", "Permission denied"), ("yolo", "got hi"), ("plan", "Blocked")):
            replies = [ModelResponse(tool_calls=[ToolCall("1", "mcp__t__echo", {"x": "hi"})]),
                       ModelResponse(text="done")]
            agent = Agent(Config(mode=mode), UI(color=False, stream=StringIO()), self.ws,
                          non_interactive=True, completion_fn=lambda *a, **k: replies.pop(0),
                          mcp=self.manager())
            agent.run_turn("please run the tool")
            self.assertIn(expected, agent.session.messages[-2]["content"])


if __name__ == "__main__":
    unittest.main()
