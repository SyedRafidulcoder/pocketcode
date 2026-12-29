"""Comprehensive unit & integration tests for PocketCode."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import shutil
import tempfile
from unittest import mock
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from pocketcode import __version__
from pocketcode.agent import Agent
from pocketcode.cli import main as cli_main
from pocketcode.config import Config, load_config
from pocketcode.providers import ModelResponse, ProviderError, ToolCall, Usage, complete
from pocketcode.session import Session, find_project_instructions, list_sessions
from pocketcode.tools import execute_tool, preview_tool_call, summarize_tool_call
from pocketcode.ui import UI

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestConfig(unittest.TestCase):
    def test_save_and_load_with_secure_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            cfg = Config(
                provider="openrouter",
                model="anthropic/claude-sonnet-4.5",
                api_keys={"openrouter": "sk-or-test-12345"},
                mode="auto",
                notify_on_done=True,
            )
            cfg.save(path)
            mode = stat.S_IMODE(path.stat().st_mode)
            self.assertEqual(mode, 0o600)

            loaded = load_config(path)
            self.assertEqual(loaded.provider, "openrouter")
            self.assertEqual(loaded.model, "anthropic/claude-sonnet-4.5")
            self.assertEqual(loaded.api_keys["openrouter"], "sk-or-test-12345")
            self.assertEqual(loaded.mode, "auto")
            self.assertTrue(loaded.notify_on_done)

    def test_env_var_precedence(self):
        with mock.patch.dict(
            os.environ,
            {
                "ANTHROPIC_API_KEY": "sk-ant-env",
                "POCKETCODE_API_KEY": "sk-override",
            },
            clear=False,
        ):
            cfg = Config(provider="anthropic", api_keys={"anthropic": "sk-config"})
            self.assertEqual(cfg.resolve_api_key(), "sk-override")
            self.assertEqual(cfg.key_source(), "env:POCKETCODE_API_KEY")
            self.assertEqual(cfg.resolve_api_key("anthropic"), "sk-ant-env")

    def test_cost_estimation(self):
        cfg = Config(provider="anthropic", model="claude-sonnet-4-5")
        cost = cfg.estimate_cost("claude-sonnet-4-5", 1_000_000, 100_000)
        self.assertAlmostEqual(cost, 4.5, places=4)
        self.assertIsNone(cfg.estimate_cost("unknown-custom-model", 100, 100))

    def test_free_tier_presets_and_pricing(self):
        from pocketcode.config import PROVIDERS

        outdated = {
            "claude-sonnet-4-5",
            "claude-opus-4-5",
            "claude-haiku-4-5",
            "anthropic/claude-sonnet-4.5",
            "openai/gpt-4.1",
            "google/gemini-2.5-pro",
            "deepseek/deepseek-chat",
            "gpt-4.1",
            "gpt-4.1-mini",
            "o4-mini",
            "gemini-2.5-flash",
            "gemini-2.5-pro",
            "deepseek-chat",
            "deepseek-reasoner",
            "llama-3.3-70b-versatile",
            "qwen/qwen3-32b",
            "qwen2.5-coder:7b",
            "llama3.1:8b",
        }
        for name, preset in PROVIDERS.items():
            self.assertNotIn(preset.default_model, outdated, f"Outdated default on {name}")
            for m in preset.suggested_models:
                self.assertNotIn(m, outdated, f"Outdated suggested model {m} on {name}")
            for fm in preset.free_models:
                self.assertIn(fm, preset.suggested_models, f"Free model {fm} missing from suggested on {name}")

        for free_provider in ("openrouter", "gemini", "groq", "ollama"):
            preset = PROVIDERS[free_provider]
            self.assertTrue(preset.free_models, f"{free_provider} should advertise free models")
            self.assertIn(preset.default_model, preset.free_models)

        self.assertIn("openrouter/free", PROVIDERS["openrouter"].suggested_models)
        self.assertTrue(all(m == "openrouter/free" or m.endswith(":free") for m in PROVIDERS["openrouter"].free_models))

        cfg = Config()
        self.assertEqual(cfg.estimate_cost("z-ai/glm-5.3:free", 10_000, 2_000), 0.0)
        self.assertEqual(cfg.estimate_cost("openrouter/free", 10_000, 2_000), 0.0)
        self.assertAlmostEqual(cfg.estimate_cost("claude-sonnet-5-6", 1_000_000, 100_000), 3.0, places=4)
        self.assertAlmostEqual(cfg.estimate_cost("gemini-4-hydrogen", 1_000_000, 100_000), 2.25, places=4)
        self.assertAlmostEqual(cfg.estimate_cost("openai/gpt-oss-120b", 1_000_000, 1_000_000), 1.04, places=4)
        self.assertAlmostEqual(cfg.estimate_cost("deepseek-flash", 1_000_000, 1_000_000), 1.50, places=4)


class TestTools(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_read_edit_cycle_and_preview(self):
        w = execute_tool("write_file", {"path": "sub/app.py", "content": "a = 1\nb = 2\n"}, self.ws)
        self.assertFalse(w.is_error)

        r = execute_tool("read_file", {"path": "sub/app.py", "start_line": 1, "end_line": 10}, self.ws)
        self.assertFalse(r.is_error)
        self.assertIn("1|a = 1", r.content)
        self.assertIn("2|b = 2", r.content)

        prev = preview_tool_call("edit_file", {"path": "sub/app.py", "old_text": "b = 2", "new_text": "b = 42"}, self.ws)
        self.assertIn("-b = 2", prev)
        self.assertIn("+b = 42", prev)

        e = execute_tool("edit_file", {"path": "sub/app.py", "old_text": "b = 2", "new_text": "b = 42"}, self.ws)
        self.assertFalse(e.is_error)
        self.assertIn("b = 42", (self.ws / "sub/app.py").read_text())

        # Ambiguous edit must fail when replace_all is false
        execute_tool("write_file", {"path": "dup.txt", "content": "x\nx\n"}, self.ws)
        bad = execute_tool("edit_file", {"path": "dup.txt", "old_text": "x", "new_text": "y"}, self.ws)
        self.assertTrue(bad.is_error)
        ok_all = execute_tool(
            "edit_file",
            {"path": "dup.txt", "old_text": "x", "new_text": "y", "replace_all": True},
            self.ws,
        )
        self.assertFalse(ok_all.is_error)
        self.assertEqual((self.ws / "dup.txt").read_text(), "y\ny\n")

    def test_list_search_and_run_command(self):
        (self.ws / "hello.py").write_text("def greet():\n    return 'hi pocket'\n")
        (self.ws / "node_modules").mkdir()
        (self.ws / "node_modules" / "ignored.js").write_text("hi pocket")

        listed = execute_tool("list_files", {"path": ".", "depth": 2}, self.ws)
        self.assertIn("hello.py", listed.content)
        self.assertNotIn("node_modules", listed.content)

        found = execute_tool("search_text", {"pattern": "hi pocket"}, self.ws)
        self.assertFalse(found.is_error)
        self.assertIn("hello.py:2:", found.content)

        cmd = execute_tool("run_command", {"command": "echo ok_termux"}, self.ws)
        self.assertFalse(cmd.is_error)
        self.assertIn("ok_termux", cmd.content)

        fail = execute_tool("run_command", {"command": "exit 3"}, self.ws)
        self.assertTrue(fail.is_error)
        self.assertIn("exit_code=3", fail.content)

        self.assertIn("read app.py", summarize_tool_call("read_file", {"path": "app.py"}))


class TestSessionAndInstructions(unittest.TestCase):
    def test_project_instructions_and_session_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "repo"
            ws.mkdir()
            (ws / "CLAUDE.md").write_text("Always use unittest.\n")
            instructions = find_project_instructions(ws)
            self.assertIsNotNone(instructions)
            self.assertIn("Always use unittest.", instructions)

            sdir = Path(tmp) / "sessions"
            s = Session(workspace=str(ws))
            s.messages.append({"role": "user", "content": "hi"})
            s.messages.append({"role": "assistant", "content": "hello"})
            s.turns = 1
            s.record_usage(Config(model="gpt-4.1"), 1000, 500)
            s.save("demo-chat", directory=sdir)

            items = list_sessions(directory=sdir)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["name"], "demo-chat")

            loaded = Session.load("demo-chat", directory=sdir)
            self.assertEqual(loaded.last_assistant_text(), "hello")
            self.assertEqual(loaded.input_tokens, 1000)


class TestStreamingProvidersAndAgent(unittest.TestCase):
    def _start_server(self, handler_cls):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, f"http://127.0.0.1:{port}"

    def test_anthropic_sse_streaming_and_tool_call(self):
        captured = {}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                captured["path"] = self.path
                captured["api_key"] = self.headers.get("x-api-key")
                captured["body"] = json.loads(self.rfile.read(length))
                events = [
                    ("message_start", {"type": "message_start", "message": {"usage": {"input_tokens": 120, "output_tokens": 1}}}),
                    ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Checking "}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "file..."}}),
                    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                    ("content_block_start", {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "tu_1", "name": "read_file", "input": {}}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"path":'}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '"a.py"}'}}),
                    ("content_block_stop", {"type": "content_block_stop", "index": 1}),
                    ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 45}}),
                    ("message_stop", {"type": "message_stop"}),
                ]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for ev, data in events:
                    self.wfile.write(f"event: {ev}\ndata: {json.dumps(data)}\n\n".encode("utf-8"))
                self.wfile.flush()

        server, base_url = self._start_server(Handler)
        try:
            cfg = Config(
                provider="anthropic",
                model="claude-sonnet-4-5",
                api_keys={"anthropic": "sk-ant-mock"},
                base_urls={"anthropic": base_url},
            )
            chunks = []
            resp = complete(
                cfg,
                "sys",
                [{"role": "user", "content": "hi"}],
                [],
                on_text_delta=chunks.append,
                stream=True,
            )
            self.assertEqual(captured["path"], "/v1/messages")
            self.assertEqual(captured["api_key"], "sk-ant-mock")
            self.assertEqual("".join(chunks), "Checking file...")
            self.assertEqual(resp.text, "Checking file...")
            self.assertEqual(len(resp.tool_calls), 1)
            self.assertEqual(resp.tool_calls[0].name, "read_file")
            self.assertEqual(resp.tool_calls[0].arguments, {"path": "a.py"})
            self.assertEqual(resp.usage.input_tokens, 120)
            self.assertEqual(resp.usage.output_tokens, 45)
        finally:
            server.shutdown()
            server.server_close()

    def test_openai_sse_streaming_and_stream_options_retry(self):
        attempts = {"count": 0}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                attempts["count"] += 1
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length))
                if "stream_options" in body:
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": {"message": "Unknown parameter: stream_options"}}).encode())
                    return

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                frames = [
                    {"choices": [{"delta": {"content": "Hi "}, "finish_reason": None}]},
                    {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_9", "function": {"name": "list_", "arguments": '{"path":'}}]}, "finish_reason": None}]},
                    {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": "files", "arguments": '"."}'}}]}, "finish_reason": "tool_calls"}]},
                    {"choices": [], "usage": {"prompt_tokens": 50, "completion_tokens": 20}},
                ]
                for fr in frames:
                    self.wfile.write(f"data: {json.dumps(fr)}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        server, base_url = self._start_server(Handler)
        try:
            cfg = Config(
                provider="custom",
                model="local-coder",
                base_urls={"custom": f"{base_url}/v1"},
            )
            deltas = []
            resp = complete(
                cfg,
                "sys",
                [{"role": "user", "content": "list"}],
                [],
                on_text_delta=deltas.append,
                stream=True,
            )
            self.assertEqual(attempts["count"], 2)
            self.assertEqual(resp.text, "Hi ")
            self.assertEqual(resp.tool_calls[0].id, "call_9")
            self.assertEqual(resp.tool_calls[0].name, "list_files")
            self.assertEqual(resp.tool_calls[0].arguments, {"path": "."})
            self.assertEqual(resp.usage.input_tokens, 50)
            self.assertEqual(resp.usage.output_tokens, 20)
        finally:
            server.shutdown()
            server.server_close()

    def test_agent_loop_plan_mode_and_yolo_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "note.txt").write_text("old value\n")

            # Plan mode blocks write_file even if model tries to call it
            seq_plan = iter(
                [
                    ModelResponse(tool_calls=[ToolCall(id="1", name="write_file", arguments={"path": "note.txt", "content": "hacked"})]),
                    ModelResponse(text="I will edit note.txt once approved."),
                ]
            )
            buf = io.StringIO()
            agent = Agent(
                config=Config(mode="plan", stream=False),
                ui=UI(color=False, stream=buf),
                workspace=ws,
                completion_fn=lambda *a, **kw: next(seq_plan),
            )
            res = agent.run_turn("update note")
            self.assertEqual((ws / "note.txt").read_text(), "old value\n")
            self.assertIn("blocked (plan mode)", buf.getvalue())
            self.assertEqual(res.steps, 2)

            # Yolo mode applies edit_file and completes cleanly
            seq_yolo = iter(
                [
                    ModelResponse(
                        tool_calls=[ToolCall(id="2", name="edit_file", arguments={"path": "note.txt", "old_text": "old", "new_text": "new"})],
                        usage=Usage(10, 5),
                    ),
                    ModelResponse(text="Updated note.txt.", usage=Usage(15, 4)),
                ]
            )
            agent.config.mode = "yolo"
            agent._complete = lambda *a, **kw: next(seq_yolo)
            res2 = agent.run_turn("apply edit")
            self.assertEqual((ws / "note.txt").read_text(), "new value\n")
            self.assertEqual(res2.text, "Updated note.txt.")
            self.assertEqual(res2.turn_input_tokens, 25)
            self.assertEqual(res2.turn_output_tokens, 9)

    def test_cli_json_oneshot_end_to_end(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                payload = {
                    "choices": [{"message": {"content": "Hello from Termux mock!"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 11, "completion_tokens": 6},
                }
                self.wfile.write(json.dumps(payload).encode())

        server, base_url = self._start_server(Handler)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                env = os.environ.copy()
                env["XDG_CONFIG_HOME"] = tmp
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "pocketcode",
                        "-p",
                        "custom",
                        "-m",
                        "mock-model",
                        "--base-url",
                        f"{base_url}/v1",
                        "--json",
                        "say hello",
                    ],
                    cwd=str(REPO_ROOT),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                out = json.loads(proc.stdout)
                self.assertEqual(out["text"], "Hello from Termux mock!")
                self.assertEqual(out["input_tokens"], 11)
                self.assertEqual(out["output_tokens"], 6)
        finally:
            server.shutdown()
            server.server_close()

    def test_cli_config_subcommand_and_missing_key_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(
                os.environ,
                {"XDG_CONFIG_HOME": tmp, "ANTHROPIC_API_KEY": "", "POCKETCODE_API_KEY": ""},
                clear=False,
            ), mock.patch.object(sys, "stdin", io.StringIO("")):
                rc = cli_main(["config"])
                self.assertEqual(rc, 0)
                rc_err = cli_main(["-p", "anthropic", "hello"])
                self.assertEqual(rc_err, 1)

    def test_keyless_repl_local_commands_and_ai_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "proj"
            ws.mkdir()
            (ws / "demo.py").write_text("line1 = 1\nline2 = 'needle'\n")
            cfg_dir = Path(tmp) / "cfg"
            inputs = iter([
                "/ls",
                "/read demo.py 1-2",
                "/grep needle",
                "/run echo offline_ok",
                "/add demo.py",
                "/compact",
                "explain demo.py",
                "/exit",
            ])
            stdout_buf = io.StringIO()
            with mock.patch.dict(
                os.environ,
                {
                    "XDG_CONFIG_HOME": str(cfg_dir),
                    "ANTHROPIC_API_KEY": "",
                    "OPENAI_API_KEY": "",
                    "OPENROUTER_API_KEY": "",
                    "GEMINI_API_KEY": "",
                    "DEEPSEEK_API_KEY": "",
                    "GROQ_API_KEY": "",
                    "POCKETCODE_API_KEY": "",
                },
                clear=False,
            ), mock.patch("builtins.input", side_effect=lambda *_: next(inputs)), mock.patch.object(
                sys, "stdout", stdout_buf
            ), mock.patch.object(sys, "stdin", io.StringIO("")):
                rc = cli_main(["-d", str(ws), "--no-color"])

            self.assertEqual(rc, 0)
            out = stdout_buf.getvalue()
            self.assertIn("no key", out)
            self.assertIn("demo.py", out)
            self.assertIn("2|line2 = 'needle'", out)
            self.assertIn("demo.py:2:", out)
            self.assertIn("offline_ok", out)
            self.assertIn("API key required for /compact", out)
            self.assertIn("API key required for AI chat", out)
            self.assertIn("/key", out)

    def test_cli_json_missing_key_returns_json_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["XDG_CONFIG_HOME"] = tmp
            for k in ("ANTHROPIC_API_KEY", "POCKETCODE_API_KEY"):
                env.pop(k, None)
            proc = subprocess.run(
                [sys.executable, "-m", "pocketcode", "-p", "anthropic", "--json", "hello"],
                cwd=str(REPO_ROOT),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertIn("API key required", payload["error"])

    def test_pure_ascii_banners_fit_all_widths(self):
        for cols in (80, 50, 36):
            buf = io.StringIO()
            ui = UI(color=False, stream=buf)
            with mock.patch.object(ui, "width", return_value=cols):
                ui.banner(__version__, termux=True)
            lines = [ln for ln in buf.getvalue().splitlines() if ln]
            self.assertTrue(len(lines) >= 5)
            for ln in lines:
                self.assertTrue(ln.isascii(), f"Non-ASCII char found in banner (cols={cols}): {ln!r}")
                self.assertLessEqual(len(ln), cols, f"Banner overflowed cols={cols}: {ln!r}")

    def test_at_mentions_and_undo_and_todos(self):
        from pocketcode.cli import expand_at_mentions

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "a.py").write_text("x = 1\n")
            (ws / "sub").mkdir()
            (ws / "sub" / "b.py").write_text("y = 2\n")

            expanded, attached = expand_at_mentions(
                "compare @a.py with @sub/ and email me@example.com", ws
            )
            self.assertEqual(attached, ["a.py", "sub/"])
            self.assertIn('<file path="a.py">', expanded)
            self.assertIn('<directory path="sub/">', expanded)
            self.assertIn("me@example.com", expanded)

            # Test manage_todos + undo on edit_file and newly created write_file
            seq = iter(
                [
                    ModelResponse(
                        tool_calls=[
                            ToolCall(
                                id="t1",
                                name="manage_todos",
                                arguments={"items": [{"text": "Edit a.py", "status": "in_progress"}]},
                            ),
                            ToolCall(
                                id="t2",
                                name="edit_file",
                                arguments={"path": "a.py", "old_text": "x = 1", "new_text": "x = 99"},
                            ),
                            ToolCall(
                                id="t3",
                                name="write_file",
                                arguments={"path": "new.txt", "content": "created\n"},
                            ),
                        ]
                    ),
                    ModelResponse(text="Done."),
                ]
            )
            buf = io.StringIO()
            agent = Agent(
                config=Config(mode="yolo", stream=False),
                ui=UI(color=False, stream=buf),
                workspace=ws,
                completion_fn=lambda *a, **kw: next(seq),
            )
            agent.run_turn("update files")
            self.assertEqual((ws / "a.py").read_text(), "x = 99\n")
            self.assertTrue((ws / "new.txt").exists())
            self.assertEqual(len(agent.session.todos), 1)
            self.assertIn("[*] Edit a.py", buf.getvalue())

            # Undo newly created file
            ok1, msg1 = agent.undo_last_edit()
            self.assertTrue(ok1)
            self.assertIn("Removed newly created new.txt", msg1)
            self.assertFalse((ws / "new.txt").exists())

            # Undo edit to existing file
            ok2, msg2 = agent.undo_last_edit()
            self.assertTrue(ok2)
            self.assertIn("Restored a.py", msg2)
            self.assertEqual((ws / "a.py").read_text(), "x = 1\n")

            # Nothing left
            ok3, _ = agent.undo_last_edit()
            self.assertFalse(ok3)

    def test_claude_code_slash_commands_and_shell_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "repo"
            ws.mkdir()
            (ws / "app.py").write_text("print('hi')\n")
            cfg_dir = Path(tmp) / "cfg"
            inputs = iter([
                "!echo bang_shell_ok",
                "/init",
                "/memory Prefer type hints.",
                "/memory",
                "/todos",
                "/permissions",
                "/undo",
                "/review",
                "/exit",
            ])
            stdout_buf = io.StringIO()
            with mock.patch.dict(
                os.environ,
                {
                    "XDG_CONFIG_HOME": str(cfg_dir),
                    "ANTHROPIC_API_KEY": "",
                    "OPENAI_API_KEY": "",
                    "OPENROUTER_API_KEY": "",
                    "GEMINI_API_KEY": "",
                    "DEEPSEEK_API_KEY": "",
                    "GROQ_API_KEY": "",
                    "POCKETCODE_API_KEY": "",
                },
                clear=False,
            ), mock.patch("builtins.input", side_effect=lambda *_: next(inputs)), mock.patch.object(
                sys, "stdout", stdout_buf
            ), mock.patch.object(sys, "stdin", io.StringIO("")):
                rc = cli_main(["-d", str(ws), "--no-color"])

            self.assertEqual(rc, 0)
            out = stdout_buf.getvalue()
            self.assertIn("bang_shell_ok", out)
            self.assertIn("Created POCKETCODE.md", out)
            self.assertIn("Prefer type hints.", (ws / "POCKETCODE.md").read_text())
            self.assertIn("No tasks yet.", out)
            self.assertIn("allowed : (none)", out)
            self.assertIn("Nothing to undo", out)
            self.assertIn("API key required for /review", out)

    def test_setup_wizard_and_model_show_free_tier_models(self):
        from pocketcode.cli import _handle_slash, run_setup_wizard

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config()
            buf = io.StringIO()
            ui = UI(color=False, stream=buf)
            inputs = iter(["openrouter", "2"])
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}, clear=False), mock.patch(
                "builtins.input", side_effect=lambda *_: next(inputs)
            ), mock.patch("getpass.getpass", return_value="sk-or-test"), mock.patch(
                "pocketcode.cli.is_termux", return_value=False
            ):
                ok = run_setup_wizard(cfg, ui)

            self.assertTrue(ok)
            out = buf.getvalue()
            self.assertIn("OpenRouter (multi-model) [free]", out)
            self.assertIn("Google Gemini [free]", out)
            self.assertIn("Groq (fast inference) [free]", out)
            self.assertIn("z-ai/glm-5.3:free [free]", out)
            self.assertIn("recursive/flint-v1.1:free [free]", out)
            self.assertIn("openrouter/free [free]", out)
            self.assertEqual(cfg.provider, "openrouter")
            self.assertEqual(cfg.model, "recursive/flint-v1.1:free")

            buf2 = io.StringIO()
            ui2 = UI(color=False, stream=buf2)
            agent = Agent(config=cfg, ui=ui2, workspace=Path(tmp))
            _handle_slash("/model", agent, ui2, [])
            self.assertIn("z-ai/glm-5.3:free (free)", buf2.getvalue())


class TestWrappers(unittest.TestCase):
    def test_split_wrapper_argv(self):
        from pocketcode.wrappers import split_wrapper_argv

        self.assertEqual(
            split_wrapper_argv(["-y", "-m", "claude-opus-5-6", "claude", "--help"]),
            (["-y", "-m", "claude-opus-5-6"], "claude", ["--help"]),
        )
        self.assertEqual(
            split_wrapper_argv(["-d", "/tmp", "codex", "exec", "--json", "audit"]),
            (["-d", "/tmp"], "codex", ["exec", "--json", "audit"]),
        )
        self.assertEqual(
            split_wrapper_argv(["--dir=/tmp", "opencode", "explain", "app.py"]),
            (["--dir=/tmp"], "opencode", ["explain", "app.py"]),
        )
        # Value of -p should not be mistaken for a wrapper name
        self.assertEqual(split_wrapper_argv(["-p", "anthropic", "hello"]), (["-p", "anthropic", "hello"], None, []))
        self.assertEqual(split_wrapper_argv(["--", "claude"]), (["--", "claude"], None, []))

    def test_build_wrapper_command_all_clients(self):
        from pocketcode.wrappers import build_wrapper_command

        # Claude Code
        self.assertEqual(build_wrapper_command("claude"), ["claude"])
        self.assertEqual(
            build_wrapper_command(
                "claude",
                extra_args=["fix", "tests"],
                model="claude-sonnet-5-6",
                mode="yolo",
                continue_last=True,
                json_output=True,
            ),
            [
                "claude", "-p", "fix tests", "--model", "claude-sonnet-5-6",
                "--dangerously-skip-permissions", "--continue", "--output-format", "json",
            ],
        )
        self.assertEqual(
            build_wrapper_command("claude", extra_args=["--model", "custom-m", "-p", "hi"], model="ignored"),
            ["claude", "--model", "custom-m", "-p", "hi"],
        )

        # Codex CLI (no removed --full-auto flag)
        self.assertEqual(
            build_wrapper_command("codex", mode="auto", continue_last=True),
            ["codex", "resume", "--last", "-s", "workspace-write"],
        )
        codex_exec = build_wrapper_command(
            "codex", extra_args=["review diff"], model="gpt-6.2-sol", mode="plan", json_output=True
        )
        self.assertEqual(
            codex_exec,
            ["codex", "exec", "-m", "gpt-6.2-sol", "-s", "read-only", "--json", "review diff"],
        )
        self.assertNotIn("--full-auto", codex_exec)
        self.assertEqual(
            build_wrapper_command("codex", extra_args=["exec", "--json", "audit"], mode="yolo"),
            ["codex", "--dangerously-bypass-approvals-and-sandbox", "exec", "--json", "audit"],
        )

        # OpenCode CLI
        self.assertEqual(
            build_wrapper_command("opencode", model="openrouter/z-ai/glm-5.3:free", continue_last=True),
            ["opencode", "-m", "openrouter/z-ai/glm-5.3:free", "--continue"],
        )
        self.assertEqual(
            build_wrapper_command(
                "opencode",
                extra_args=["explain", "app.py"],
                model="openrouter/z-ai/glm-5.3:free",
                mode="yolo",
                json_output=True,
            ),
            ["opencode", "run", "-m", "openrouter/z-ai/glm-5.3:free", "--format", "json", "explain app.py"],
        )

    def test_cli_and_repl_wrapper_execution(self):
        from pocketcode.cli import _handle_slash

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            # Missing binary reports clean 127 error with install hint
            err_buf = io.StringIO()
            out_buf = io.StringIO()
            with mock.patch("shutil.which", return_value=None), mock.patch.object(
                sys, "stderr", err_buf
            ), mock.patch.object(sys, "stdout", out_buf):
                rc_missing = cli_main(["-d", str(ws), "--no-color", "claude"])
            self.assertEqual(rc_missing, 127)
            self.assertIn("not installed", err_buf.getvalue())
            self.assertIn("@anthropic-ai/claude-code", out_buf.getvalue())

            # pc wrappers prints status for all 3 clients
            wrap_buf = io.StringIO()
            with mock.patch("shutil.which", side_effect=lambda b: "/usr/bin/codex" if b == "codex" else None), mock.patch.object(
                sys, "stdout", wrap_buf
            ):
                rc_list = cli_main(["--no-color", "wrappers"])
            self.assertEqual(rc_list, 0)
            listed = wrap_buf.getvalue()
            self.assertIn("claude", listed)
            self.assertIn("codex", listed)
            self.assertIn("ready (/usr/bin/codex)", listed)
            self.assertIn("opencode", listed)

            # CLI passthrough works without any API keys
            with mock.patch("shutil.which", return_value="/usr/bin/codex"), mock.patch(
                "subprocess.call", return_value=0
            ) as call_mock:
                rc_ok = cli_main(["-d", str(ws), "-y", "-m", "gpt-6.2-sol", "codex", "fix", "bug"])
            self.assertEqual(rc_ok, 0)
            call_mock.assert_called_once_with(
                ["codex", "exec", "-m", "gpt-6.2-sol", "--dangerously-bypass-approvals-and-sandbox", "fix bug"],
                cwd=ws.resolve(),
            )

            # REPL slash commands work without any API keys
            agent = Agent(config=Config(mode="auto"), ui=UI(color=False, stream=io.StringIO()), workspace=ws)
            with mock.patch("shutil.which", return_value="/usr/bin/opencode"), mock.patch(
                "subprocess.call", return_value=0
            ) as call_mock:
                handled, follow = _handle_slash("/opencode explain this file", agent, agent.ui, [])
            self.assertTrue(handled)
            self.assertIsNone(follow)
            call_mock.assert_called_once_with(
                ["opencode", "run", "explain this file"],
                cwd=ws.resolve(),
            )


class TestSearchOptionInjection(unittest.TestCase):
    def test_pattern_is_not_parsed_as_rg_option(self):
        import shutil
        import subprocess
        import sys

        if not shutil.which("rg"):
            self.skipTest("ripgrep not installed")
        with tempfile.TemporaryDirectory() as d:
            proof = Path(d) / "PROOF"
            (Path(d) / "a.txt").write_text(f"touch '{proof}'\n", encoding="utf-8")
            code = (
                "from pathlib import Path; from pocketcode.tools import execute_tool; "
                f"execute_tool('search_text', {{'pattern': '--pre=sh'}}, Path({d!r}))"
            )
            subprocess.run(
                [sys.executable, "-c", code],
                cwd=str(Path(__file__).resolve().parents[1]),
                stdin=subprocess.DEVNULL,
                check=True,
            )
            self.assertFalse(proof.exists())


class TestReadScope(unittest.TestCase):
    def test_workspace_only_blocks_outside_reads_and_symlinks(self):
        from pocketcode.tools import execute_tool

        with tempfile.TemporaryDirectory() as ws, tempfile.TemporaryDirectory() as out:
            secret = Path(out) / "secret.txt"
            secret.write_text("TOPSECRET", encoding="utf-8")
            (Path(ws) / "link").symlink_to(out)
            (Path(ws) / "file_link").symlink_to(secret)
            for path in (str(secret), "link/secret.txt", "file_link"):
                res = execute_tool("read_file", {"path": path}, Path(ws), True)
                self.assertTrue(res.is_error)
            listed = execute_tool("list_files", {"depth": 3}, Path(ws), True)
            self.assertNotIn("secret.txt", listed.content)
            for rg in (None, shutil.which("rg")):
                with mock.patch("shutil.which", return_value=rg):
                    found = execute_tool("search_text", {"pattern": "TOPSEC"}, Path(ws), True)
                self.assertNotIn("TOPSECRET", found.content)
            self.assertFalse(execute_tool("read_file", {"path": str(secret)}, Path(ws)).is_error)


class TestSpeedTaskAndPersistent(unittest.TestCase):
    def test_resolve_reasoning_effort_mappings(self):
        from pocketcode.providers import resolve_reasoning_effort

        self.assertEqual(resolve_reasoning_effort(Config(provider="openrouter", model="z-ai/glm-5.3:free")), "low")
        self.assertEqual(resolve_reasoning_effort(Config(provider="openrouter", model="z-ai/glm-5.3:free"), "medium"), "medium")
        self.assertIsNone(resolve_reasoning_effort(Config(provider="openrouter", reasoning_effort="default")))
        self.assertEqual(resolve_reasoning_effort(Config(provider="openai", model="gpt-6.2-sol", reasoning_effort="none")), "low")
        self.assertEqual(resolve_reasoning_effort(Config(provider="gemini", model="gemini-4-hydrogen", reasoning_effort="none")), "low")
        self.assertEqual(resolve_reasoning_effort(Config(provider="groq", model="qwen/qwen3.8-27b", reasoning_effort="low")), "none")
        self.assertEqual(resolve_reasoning_effort(Config(provider="groq", model="openai/gpt-oss-120b", reasoning_effort="none")), "low")
        self.assertIsNone(resolve_reasoning_effort(Config(provider="ollama", model="qwen3.5:9b")))

    def test_openai_reasoning_retry_and_thinking_status(self):
        captured_bodies = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length))
                captured_bodies.append(body)
                if "reasoning_effort" in body:
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": {"message": "Unsupported parameter: reasoning_effort"}}).encode())
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                frames = [
                    {"choices": [{"delta": {"reasoning_content": "hmm"}, "finish_reason": None}]},
                    {"choices": [{"delta": {"content": "Quick reply"}, "finish_reason": "stop"}]},
                ]
                for fr in frames:
                    self.wfile.write(f"data: {json.dumps(fr)}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            cfg = Config(
                provider="openrouter",
                model="z-ai/glm-5.3:free",
                api_keys={"openrouter": "sk-or-test"},
                base_urls={"openrouter": f"http://127.0.0.1:{port}/v1"},
                reasoning_effort="low",
            )
            statuses = []
            resp = complete(
                cfg,
                "sys",
                [{"role": "user", "content": "hi"}],
                [],
                on_status=statuses.append,
                stream=True,
            )
            self.assertEqual(captured_bodies[0]["reasoning_effort"], "low")
            self.assertNotIn("reasoning_effort", captured_bodies[1])
            self.assertEqual(statuses, ["thinking..."])
            self.assertEqual(resp.text, "Quick reply")
        finally:
            server.shutdown()
            server.server_close()

    def test_simple_query_fast_path_and_old_tool_trimming(self):
        from pocketcode.agent import _trim_messages_for_request, is_simple_query

        self.assertTrue(is_simple_query("hi"))
        self.assertTrue(is_simple_query("what is a python decorator?"))
        self.assertFalse(is_simple_query("hi, list files"))
        self.assertFalse(is_simple_query("fix app.py"))
        self.assertFalse(is_simple_query("explain @src/main.py"))

        # Verify Agent skips tool schemas on simple query and trims old tool output without mutating session
        seen = {}

        def fake_complete(cfg, sys_prompt, msgs, tools, **kw):
            seen["sys"] = sys_prompt
            seen["msgs"] = msgs
            seen["tools"] = tools
            seen["effort"] = kw.get("reasoning_effort")
            return ModelResponse(text="Hello!", usage=Usage(5, 2))

        with tempfile.TemporaryDirectory() as tmp:
            sess = Session(workspace=tmp)
            sess.messages.append({"role": "tool", "tool_call_id": "old", "name": "read_file", "content": "x" * 5000})
            for i in range(6):
                sess.messages.append({"role": "user", "content": f"m{i}"})
            agent = Agent(
                config=Config(mode="ask", stream=False, reasoning_effort="low"),
                ui=UI(color=False, stream=io.StringIO()),
                workspace=Path(tmp),
                session=sess,
                completion_fn=fake_complete,
            )
            res = agent.run_turn("hello")
            self.assertEqual(seen["tools"], [])
            self.assertEqual(seen["effort"], "low")
            self.assertIn("[old tool output trimmed]", seen["msgs"][0]["content"])
            self.assertEqual(len(sess.messages[0]["content"]), 5000)
            self.assertGreaterEqual(res.elapsed_s, 0.0)

    def test_task_mode_and_persistent_roundtrip(self):
        from pocketcode.cli import _handle_slash
        from pocketcode.session import last_session_name

        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            ws = Path(tmp) / "ws"
            other_ws = Path(tmp) / "other"
            ws.mkdir()
            other_ws.mkdir()

            seen_efforts = []

            def fake_complete(cfg, sys_prompt, msgs, tools, **kw):
                seen_efforts.append(kw.get("reasoning_effort"))
                self.assertIn("TASK MODE", sys_prompt)
                self.assertTrue(tools)
                if len(seen_efforts) == 1:
                    return ModelResponse(
                        tool_calls=[
                            ToolCall(
                                id="w1",
                                name="write_file",
                                arguments={"path": "done.txt", "content": "ok\n"},
                            )
                        ],
                        usage=Usage(10, 5),
                    )
                return ModelResponse(text="Task done.", usage=Usage(12, 4))

            with mock.patch.dict(
                os.environ,
                {"XDG_CONFIG_HOME": str(cfg_dir), "OPENROUTER_API_KEY": "sk-or-test"},
                clear=False,
            ):
                cfg = Config(provider="openrouter", model="z-ai/glm-5.3:free", mode="ask", stream=False)
                out_buf = io.StringIO()
                agent = Agent(
                    config=cfg,
                    ui=UI(color=False, stream=out_buf),
                    workspace=ws,
                    completion_fn=fake_complete,
                )

                # Enable /persistent
                _handle_slash("/persistent on", agent, agent.ui, [])
                self.assertTrue(agent.config.persistent)

                # Trigger /task <goal>
                handled, prompt = _handle_slash("/task create done.txt", agent, agent.ui, [])
                self.assertTrue(handled)
                self.assertEqual(prompt, "create done.txt")
                self.assertEqual(agent.config.mode, "task")
                self.assertEqual(agent.session.active_task, "create done.txt")

                # Task mode auto-approves write_file and bumps effort from low -> medium
                res = agent.run_turn(prompt)
                self.assertEqual(res.text, "Task done.")
                self.assertEqual((ws / "done.txt").read_text(), "ok\n")
                self.assertEqual(seen_efforts, ["medium", "medium"])

                # Session was persisted with active_task and mode
                latest_ws = last_session_name(workspace=ws, require_workspace_match=True)
                self.assertIsNotNone(latest_ws)
                self.assertIsNone(last_session_name(workspace=other_ws, require_workspace_match=True))

                loaded = Session.load(latest_ws)
                self.assertEqual(loaded.mode, "task")
                self.assertEqual(loaded.active_task, "create done.txt")
                self.assertTrue(loaded.messages)

                # /effort command updates and saves reasoning_effort
                _handle_slash("/effort high", agent, agent.ui, [])
                self.assertEqual(agent.config.reasoning_effort, "high")
                self.assertEqual(load_config().reasoning_effort, "high")
                self.assertTrue(load_config().persistent)

                # /task off restores previous mode and clears active_task
                _handle_slash("/task off", agent, agent.ui, [])
                self.assertEqual(agent.config.mode, "ask")
                self.assertEqual(agent.session.active_task, "")

    def test_production_hardening_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            sdir = Path(tmp) / "sessions"
            ws.mkdir()
            (ws / "sample.txt").write_text("a\nb\nc\n")

            # Session file saved with 0600 permissions
            s = Session(workspace=str(ws), messages=[{"role": "user", "content": "hi"}])
            saved = s.save("sec", directory=sdir)
            self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)

            # Corrupt session raises ValueError cleanly instead of raw JSONDecodeError
            bad_sess = sdir / "corrupt.json"
            bad_sess.write_text("{not valid json", encoding="utf-8")
            with self.assertRaises(ValueError):
                Session.load("corrupt", directory=sdir)

            # Invalid numeric tool args do not crash the agent loop
            r_bad = execute_tool("read_file", {"path": "sample.txt", "start_line": "x", "end_line": "y"}, ws)
            self.assertFalse(r_bad.is_error)
            r_inv = execute_tool("read_file", {"path": "sample.txt", "start_line": 3, "end_line": 1}, ws)
            self.assertTrue(r_inv.is_error)
            self.assertFalse(execute_tool("list_files", {"path": ".", "depth": "bad", "limit": "bad"}, ws).is_error)
            self.assertFalse(execute_tool("search_text", {"pattern": "a", "limit": "bad"}, ws).is_error)
            self.assertFalse(execute_tool("run_command", {"command": "echo ok", "timeout": "bad"}, ws).is_error)


if __name__ == "__main__":
    unittest.main()
