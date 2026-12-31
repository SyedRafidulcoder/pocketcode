"""Phone remote for PocketCode: python3 -m pocketcode.remote [--root DIR] [--port 8765]"""
import argparse, base64, hmac, json, os, platform, re, secrets, socket, subprocess, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .agent import Agent
from .config import PROVIDERS, config_dir, load_config, sessions_dir
from .providers import complete
from .session import Session, list_sessions
from .tools import CANCEL, summarize_tool_call
from .ui import UI

ROOT = Path.cwd()
RUNS = {}
LOCK = threading.Lock()


class Run(UI):
    def __init__(self, sid, project):
        super().__init__(color=False)
        self.sid, self.project, self.events = sid, project, []
        self.busy, self.cancel, self.answer, self.gate = False, threading.Event(), "no", threading.Event()

    def emit(self, t, **kw):
        self.events.append(dict(t=t, **kw))

    def write(self, text): self.emit("text", text=text)
    def write_line(self, text=""):
        if text.strip(): self.emit("note", text=text.strip())
    def warn(self, text): self.emit("note", text=text)
    def info(self, text): self.emit("note", text=text)
    def error(self, text): self.emit("error", text=text)
    def tool_start(self, summary, is_write=False, is_exec=False): self.emit("tool", text=summary)
    def tool_done(self, summary, is_error=False): self.emit("done", text=summary, bad=is_error)
    def show_todos(self, todos):
        self.emit("todos", items=list(todos))

    def thought(self, text): self.emit("think", text=text[:4000], new=True)
    def thought_delta(self, text, fresh): self.emit("think", text=text, new=fresh)
    def stopped(self): return self.cancel.is_set()
    def choose_read_scope(self, workspace): return "workspace"
    def notify(self, title, content): pass

    def confirm_tool(self, tool_name, summary, preview):
        self.gate.clear()
        self.answer = "no"
        if not self.cancel.is_set():
            self.emit("ask", text=summary, preview=preview[:4000])
            self.gate.wait(900)
        self.emit("answered", text=self.answer)
        return self.answer, ""


def git(path, *args):
    p = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, timeout=180)
    if p.returncode:
        raise ValueError(p.stderr.strip()[:300] or "git failed")
    return p.stdout


def projects():
    found = [ROOT] if (ROOT / ".git").exists() else []
    found += sorted(p for p in ROOT.iterdir() if (p / ".git").exists())
    return {p.name: p for p in found}


def scratch():
    p = config_dir() / "chat"
    p.mkdir(parents=True, exist_ok=True)
    return p


def history(messages):
    out = []
    for m in messages:
        if m["role"] == "user":
            out.append({"t": "user", "text": m.get("content", "").split("\n\n<file ")[0]})
        elif m["role"] == "assistant":
            if m.get("reasoning"): out.append({"t": "think", "text": m["reasoning"], "new": True})
            if m.get("content"): out.append({"t": "text", "text": m["content"]})
            for c in m.get("tool_calls", []):
                args = c.get("arguments") if isinstance(c.get("arguments"), dict) else {}
                out.append({"t": "todos", "items": args.get("items") or []} if c["name"] == "manage_todos"
                           else {"t": "tool", "text": summarize_tool_call(c["name"], args)})
        elif m["role"] == "tool" and m.get("name") != "manage_todos":
            out.append({"t": "done", "text": str(m.get("content", ""))[:600], "bad": bool(m.get("is_error"))})
    return out


def load(sid):
    if not re.fullmatch(r"remote-[0-9a-f]{12}", sid):
        raise ValueError("bad conversation id")
    return Session.load(sid)


def autostop(token):
    time.sleep(20)
    if any(r.busy for r in RUNS.values()): return
    env = {**os.environ, "GH_TOKEN": token} if token else None
    p = subprocess.run(["gh", "codespace", "stop", "-c", os.environ["CODESPACE_NAME"]], env=env, capture_output=True, text=True, timeout=60)
    if p.returncode: print("Auto-stop failed:", p.stderr.strip()[:300], flush=True)


def interruptible(cancel, *args, on_text_delta=None, on_thinking_delta=None, **kwargs):
    """Run a completion on its own thread so Stop takes effect even while the API is silent."""
    out, finished = {}, threading.Event()

    def guard(fn):
        def call(*a):
            if cancel.is_set(): raise KeyboardInterrupt  # also closes the connection
            if fn: fn(*a)
        return call

    def request():
        try:
            out["result"] = complete(*args, on_text_delta=guard(on_text_delta),
                                     on_thinking_delta=guard(on_thinking_delta), **kwargs)
        except BaseException as e:
            out["error"] = e
        finally:
            finished.set()

    if cancel.is_set(): raise KeyboardInterrupt
    threading.Thread(target=request, daemon=True).start()
    while not finished.wait(0.1):
        if cancel.is_set(): raise KeyboardInterrupt
    if cancel.is_set(): raise KeyboardInterrupt
    if "error" in out: raise out["error"]
    return out["result"]


def start(body):
    name = body.get("project") or ""
    project = projects()[name] if name else scratch()
    cfg = load_config()
    provider = body.get("provider") or cfg.provider
    if provider not in PROVIDERS: raise ValueError("unknown provider")
    cfg.provider, cfg.model = provider, body.get("model") or PROVIDERS[provider].default_model
    mode, effort = body.get("mode", "ask"), body.get("effort", "low")
    if mode not in ("ask", "auto", "yolo", "plan") or effort not in ("none", "low", "medium", "high"):
        raise ValueError("bad mode or effort")
    cfg.mode, cfg.reasoning_effort, cfg.persistent = mode, effort, True
    if body.get("key"): cfg.api_keys[provider] = str(body["key"])
    text = body["text"]
    for f in body.get("files", [])[:5]:
        data = base64.b64decode(f["data"])[:60000].decode("utf-8", "replace")
        text += f"\n\n<file name={json.dumps(f['name'])}>\n{data}\n</file>"
    for ref in re.findall(r"@([\w./-]+)", body["text"]):
        target = (project / ref).resolve()
        if target.is_file() and project.resolve() in target.parents:
            text += f"\n\n<file name={json.dumps(ref)}>\n{target.read_text(errors='replace')[:20000]}\n</file>"
    with LOCK:
        if any(r.busy and r.project == name for r in RUNS.values()):
            raise ValueError("A task is already running in this project.")
        sid = body.get("id") or "remote-" + uuid.uuid4().hex[:12]
        session = load(sid) if body.get("id") else Session(name=sid, workspace=str(project.resolve()))
        if session.workspace != str(project.resolve()):
            raise ValueError("That conversation belongs to another project.")
        branch = name and body.get("branch")
        if branch and branch != git(project, "branch", "--show-current").strip():
            if branch not in branches(project): raise ValueError("unknown branch")
            git(project, "checkout", branch)
        run = RUNS.get(sid) or Run(sid, name)
        if sid not in RUNS: run.events = history(session.messages)
        cancel = threading.Event()
        RUNS[sid], run.busy, run.cancel = run, True, cancel
    run.emit("user", text=body["text"])

    def work():
        CANCEL.check = cancel.is_set
        try:
            agent = Agent(cfg, run, project, session=session, completion_fn=lambda *a, **k: interruptible(cancel, *a, **k))
            result = agent.run_turn(text)
            if result.error: run.error(result.error)
            run.emit("note", text=f"{result.turn_input_tokens + result.turn_output_tokens} tokens, {result.elapsed_s:.0f}s")
        except Exception as e:
            run.error(str(e))
        finally:
            run.busy = False
            if body.get("autostop") and os.environ.get("CODESPACE_NAME"):
                threading.Thread(target=autostop, args=(body.get("gh"),), daemon=True).start()

    threading.Thread(target=work, daemon=True).start()
    return {"id": sid}


def branches(project):
    return git(project, "for-each-ref", "--format=%(refname:short)", "refs/heads").split()


def route(path, q, body):
    if path == "/info":
        cfg = load_config()
        chats = []
        for s in list_sessions():
            if s["name"].startswith("remote-"):
                first = next((e["text"] for e in history(load(s["name"]).messages) if e["t"] == "user"), "New task")
                chats.append({"id": s["name"], "title": first[:70], "project": "" if Path(s["workspace"]) == scratch().resolve() else Path(s["workspace"]).name,
                              "time": next((f.stat().st_mtime for f in sessions_dir().glob(s["name"] + ".*")), 0)})
        known = {c["id"] for c in chats}
        for r in RUNS.values():
            if r.sid not in known:
                chats.insert(0, {"id": r.sid, "title": r.events[0]["text"][:70], "project": r.project})
        return {"device": platform.node(), "chats": chats, "projects": list(projects()),
                "provider": cfg.provider,
                "providers": [{"id": n, "label": p.label, "models": list(p.suggested_models) or [p.default_model],
                               "ready": not p.requires_key or bool(cfg.resolve_api_key(n))}
                              for n, p in PROVIDERS.items()]}
    if path == "/repo":
        p = projects()[q["project"]]
        return {"branches": branches(p), "current": git(p, "branch", "--show-current").strip(),
                "files": git(p, "ls-files").splitlines()[:400]}
    if path == "/clone":
        m = re.fullmatch(r"https://[\w.-]+(/[\w.-]+)+?/?", body["url"])
        name = body["url"].rstrip("/").split("/")[-1].removesuffix(".git")
        if not m or name in ("", ".", "..") or name.startswith("-"): raise ValueError("Use an https git URL.")
        git(ROOT, "clone", "--", body["url"], str(ROOT / name))
        return {"name": name}
    if path == "/run":
        return start(body)
    if path == "/events":
        run = RUNS.get(q["id"])
        events = run.events if run else history(load(q["id"]).messages)
        return {"events": events[int(q.get("after", 0)):], "busy": bool(run and run.busy)}
    if path in ("/approve", "/stop"):
        run = RUNS.get(body["id"])
        if not run: return {}
        if path == "/stop": run.cancel.set()
        run.answer = body.get("answer") if body.get("answer") in ("yes", "always") else "no"
        run.gate.set()
        return {}
    raise ValueError("not found")


class Handler(BaseHTTPRequestHandler):
    token = ""

    def reply(self, code, data):
        raw = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_OPTIONS(self):
        self.reply(200, {})

    def handle_api(self):
        given = self.headers.get("Authorization", "").removeprefix("Bearer ").encode()
        if not hmac.compare_digest(given, self.token.encode()):
            time.sleep(1)
            return self.reply(401, {"error": "Wrong pairing code."})
        try:
            url = urlparse(self.path)
            size = int(self.headers.get("Content-Length") or 0)
            if size > 2_000_000: raise ValueError("Attachments are too large.")
            body = json.loads(self.rfile.read(size)) if size else {}
            self.reply(200, route(url.path, {k: v[0] for k, v in parse_qs(url.query).items()}, body))
        except KeyError as e:
            self.reply(400, {"error": f"Missing or unknown: {e}"})
        except Exception as e:
            self.reply(400, {"error": str(e)})

    do_GET = do_POST = handle_api

    def log_message(self, *args): pass


def main():
    global ROOT
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".", help="folder holding your git repos")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()
    ROOT = Path(args.root).expanduser().resolve()
    ROOT.mkdir(parents=True, exist_ok=True)
    tf = config_dir() / "remote_token"
    if not tf.exists():
        tf.parent.mkdir(parents=True, exist_ok=True)
        tf.touch(mode=0o600)
        tf.write_text(secrets.token_urlsafe(18))
    Handler.token = tf.read_text().strip()
    if Path(".pocketcode_token").exists(): Handler.token = Path(".pocketcode_token").read_text().strip()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
    except OSError:
        ip = "127.0.0.1"
    name = os.environ.get("CODESPACE_NAME")
    domain = os.environ.get("GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN", "app.github.dev")
    addr = f"https://{name}-{args.port}.{domain}" if name else f"http://{ip}:{args.port}"
    print(f"Address:      {addr}\nPairing code: {Handler.token}\nProjects in:  {ROOT}")
    print("Plain HTTP: use only on a trusted network, or through Tailscale or an HTTPS tunnel.")
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
