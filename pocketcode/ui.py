"""Mobile-first ANSI UI, diff rendering, prompts, and Termux helpers."""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import sys
import textwrap
from typing import Optional, Tuple


class UI:
    def __init__(self, color: Optional[bool] = None, stream=None, err_stream=None):
        self.out = stream or sys.stdout
        self.err = err_stream or sys.stderr
        if color is None:
            no_color = os.environ.get("NO_COLOR") is not None
            is_tty = hasattr(self.out, "isatty") and self.out.isatty()
            self.color = is_tty and not no_color
        else:
            self.color = color

    def width(self) -> int:
        try:
            cols = shutil.get_terminal_size((60, 24)).columns
        except OSError:
            cols = 60
        return max(32, min(cols, 120))

    def c(self, text: str, code: str) -> str:
        if not self.color:
            return text
        return f"\033[{code}m{text}\033[0m"

    def bold(self, text: str) -> str:
        return self.c(text, "1")

    def dim(self, text: str) -> str:
        return self.c(text, "2")

    def green(self, text: str) -> str:
        return self.c(text, "32")

    def red(self, text: str) -> str:
        return self.c(text, "31")

    def yellow(self, text: str) -> str:
        return self.c(text, "33")

    def cyan(self, text: str) -> str:
        return self.c(text, "36")

    def magenta(self, text: str) -> str:
        return self.c(text, "35")

    def rule(self, char: str = "─") -> None:
        w = self.width()
        self.write_line(self.dim(char * min(w, 60)))

    def write(self, text: str) -> None:
        self.out.write(text)
        self.out.flush()

    def write_line(self, text: str = "") -> None:
        self.out.write(text + "\n")
        self.out.flush()

    def error(self, text: str) -> None:
        self.err.write(self.red("✗ ") + text + "\n")
        self.err.flush()

    def info(self, text: str) -> None:
        self.write_line(self.cyan("ℹ ") + text)

    def success(self, text: str) -> None:
        self.write_line(self.green("✓ ") + text)

    def warn(self, text: str) -> None:
        self.write_line(self.yellow("! ") + text)

    def _gradient_line(self, text: str, palette: Tuple[int, ...]) -> str:
        if not self.color or not text:
            return text
        n = len(text)
        p = len(palette)
        out = []
        for i, ch in enumerate(text):
            if ch == " ":
                out.append(ch)
            else:
                color_idx = palette[int(i * p / max(n, 1)) % p]
                out.append(f"\033[38;5;{color_idx}m{ch}")
        out.append("\033[0m")
        return "".join(out)

    def banner(self, version: str, termux: bool = False) -> None:
        w = self.width()
        env = "termux" if termux else "mobile cli"
        # Cyan -> sky blue -> indigo -> purple -> magenta (256-color, stripped when color=False)
        palette_top = (51, 45, 39, 75, 99, 135)
        palette_bot = (45, 39, 75, 99, 141, 177)
        phone_color = "38;5;51"

        self.write_line()
        if w >= 63:
            phone = [
                " .-----. ",
                " | >_  | ",
                " | ... | ",
                " |_____| ",
                " '-(o)-' ",
            ]
            word = [
                r"  ____            _        _    ____          _      ",
                r" |  _ \ ___   ___| | _____| |_ / ___|___   __| | ___ ",
                " | |_) / _ \\ / __| |/ / _ \\ __| |   / _ \\ / _` |/ _ \\",
                r" |  __/ (_) | (__|   <  __/ |_| |__| (_) | (_| |  __/",
                r" |_|   \___/ \___|_|\_\___|\__|\____\___/ \__,_|\___|",
            ]
            for idx, (ph, wd) in enumerate(zip(phone, word)):
                pal = palette_top if idx < 2 else palette_bot
                if idx == 1 and self.color:
                    ph_s = self.c(" | ", phone_color) + self.bold(self.green(">_")) + self.c("  | ", phone_color)
                else:
                    ph_s = self.c(ph, phone_color)
                self.write_line(ph_s + self._gradient_line(wd, pal))
            self.write_line(self.dim(f"          pocket coding agent  *  v{version}  *  {env}"))
        elif w >= 43:
            phone = [
                " .-----. ",
                " | >_  | ",
                " | ... | ",
                " |_____| ",
                " '-(o)-' ",
            ]
            word = [
                r"  ___   ___   ___ _  ______ _____ ",
                r" | _ \ / _ \ / __| |/ / __|_   _| ",
                r" |  _/| (_) | (__| ' <| _|  | |   ",
                r" |_|   \___/ \___|_|\_\___| |_|   ",
            ]
            for idx, (ph, wd) in enumerate(zip(phone[:4], word)):
                pal = palette_top if idx < 2 else palette_bot
                if idx == 1 and self.color:
                    ph_s = self.c(" | ", phone_color) + self.bold(self.green(">_")) + self.c("  | ", phone_color)
                else:
                    ph_s = self.c(ph, phone_color)
                self.write_line(ph_s + self._gradient_line(wd, pal))
            self.write_line(
                self.c(phone[4], phone_color)
                + self._gradient_line("  C O D E", palette_bot)
                + self.dim(f"  *  v{version}  *  {env}")
            )
        else:
            rows = [
                (" .---. ", r" ____   ____ "),
                (" |>_ | ", r"|  _ \ / ___|"),
                (" |...| ", r"| |_) | |    "),
                (" '(o)' ", r"|  __/| |___ "),
                ("       ", r"|_|    \____|"),
            ]
            for idx, (ph, wd) in enumerate(rows):
                pal = palette_top if idx < 2 else palette_bot
                if idx == 1 and self.color:
                    ph_s = self.c(" |", phone_color) + self.bold(self.green(">_")) + self.c(" | ", phone_color)
                else:
                    ph_s = self.c(ph, phone_color)
                self.write_line(ph_s + self._gradient_line(wd, pal))
            self.write_line(self.dim(f" PocketCode v{version} [{env}]"))
        self.write_line()

    def show_todos(self, todos: list) -> None:
        if not todos:
            self.info("No tasks yet.")
            return
        self.write_line(self.bold("Tasks:"))
        for item in todos:
            status = str(item.get("status", "pending")).lower()
            text = str(item.get("text", "")).strip()
            if status == "done":
                badge = self.green("[x]")
                label = self.dim(text)
            elif status == "in_progress":
                badge = self.yellow("[*]")
                label = self.bold(text)
            else:
                badge = self.dim("[ ]")
                label = text
            self.write_line(f"  {badge} {label}")

    def header(
        self,
        version: str,
        provider: str,
        model: str,
        mode: str,
        cwd_label: str,
        termux: bool,
        has_key: bool = True,
    ) -> None:
        w = self.width()
        self.banner(version=version, termux=termux)
        meta = f"{provider}/{model} · mode:{mode}"
        if not has_key:
            meta += " · no key"
        if len(meta) > w:
            meta = f"{model} · {mode}" + ("" if has_key else " · no key")
        self.write_line(self.dim(meta))
        self.write_line(self.dim(f"dir: {cwd_label}"))
        if not has_key:
            self.write_line(
                self.yellow("no key: ")
                + self.dim("local commands work now; run /key or /setup for AI chat.")
            )
        else:
            self.write_line(self.dim("Type /help for commands, Ctrl+D to quit."))
        self.rule()

    def tool_start(self, summary: str, is_write: bool = False, is_exec: bool = False) -> None:
        if is_exec:
            badge = self.yellow("▸ ")
        elif is_write:
            badge = self.magenta("✎ ")
        else:
            badge = self.cyan("● ")
        self.write_line(badge + self.bold(summary))

    def tool_done(self, summary: str, is_error: bool = False) -> None:
        if is_error:
            self.write_line("  " + self.red(f"✗ {summary or 'error'}"))
        else:
            self.write_line("  " + self.dim(f"└ {summary or 'ok'}"))

    def render_diff_or_preview(self, text: str) -> None:
        if not text:
            return
        max_w = max(30, self.width() - 2)
        lines = text.splitlines()
        self.write_line(self.dim("  ┌ preview"))
        for line in lines:
            clipped = line if len(line) <= max_w else line[: max_w - 1] + "…"
            if line.startswith("+") and not line.startswith("+++"):
                self.write_line("  " + self.green(clipped))
            elif line.startswith("-") and not line.startswith("---"):
                self.write_line("  " + self.red(clipped))
            elif line.startswith("@@"):
                self.write_line("  " + self.cyan(clipped))
            else:
                self.write_line("  " + self.dim(clipped))
        self.write_line(self.dim("  └"))

    def confirm_tool(self, tool_name: str, summary: str, preview: str) -> Tuple[str, str]:
        """Prompt user for mobile-friendly approval.

        Returns (decision, note) where decision is one of:
        'yes', 'no', 'always', 'note'.
        """
        self.render_diff_or_preview(preview)
        prompt = (
            f"  Allow {self.bold(tool_name)}? "
            f"[{self.green('y')}]es [{self.red('n')}]o [{self.cyan('a')}]lways [s]kip+note: "
        )
        while True:
            try:
                self.write(prompt)
                raw = sys.stdin.readline()
                if not raw:
                    return ("no", "")
                ans = raw.strip().lower()
            except KeyboardInterrupt:
                self.write_line()
                return ("no", "")
            if ans in ("y", "yes", ""):
                return ("yes", "")
            if ans in ("n", "no"):
                return ("no", "")
            if ans in ("a", "always"):
                return ("always", "")
            if ans in ("s", "skip", "e"):
                try:
                    self.write("  Note to model: ")
                    note = sys.stdin.readline().strip()
                except KeyboardInterrupt:
                    self.write_line()
                    note = ""
                return ("note", note)
            self.write_line(self.dim("  Tap y, n, a, or s."))

    def print_wrapped(self, text: str, prefix: str = "") -> None:
        w = max(30, self.width() - len(prefix))
        for para in text.splitlines():
            if not para.strip():
                self.write_line()
                continue
            for line in textwrap.wrap(para, width=w, replace_whitespace=False, drop_whitespace=False):
                self.write_line(prefix + line)

    def copy_to_clipboard(self, text: str) -> Tuple[bool, str]:
        """Copy text via termux-clipboard-set, xclip/xsel/pbcopy, or OSC 52 fallback."""
        candidates = [
            (["termux-clipboard-set"], "termux-clipboard-set"),
            (["pbcopy"], "pbcopy"),
            (["wl-copy"], "wl-copy"),
            (["xclip", "-selection", "clipboard"], "xclip"),
            (["xsel", "--clipboard", "--input"], "xsel"),
        ]
        for cmd, name in candidates:
            if shutil.which(cmd[0]):
                try:
                    subprocess.run(cmd, input=text, text=True, check=True, timeout=5)
                    return True, name
                except (subprocess.SubprocessError, OSError):
                    continue
        # OSC 52 terminal clipboard escape sequence fallback
        if hasattr(self.out, "isatty") and self.out.isatty():
            encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
            self.out.write(f"\033]52;c;{encoded}\a")
            self.out.flush()
            return True, "OSC 52"
        return False, "none"

    def paste_from_clipboard(self) -> Tuple[bool, str]:
        """Read text from termux-clipboard-get or desktop clipboard tools."""
        candidates = [
            ["termux-clipboard-get"],
            ["pbpaste"],
            ["wl-paste", "-n"],
            ["xclip", "-selection", "clipboard", "-o"],
            ["xsel", "--clipboard", "--output"],
        ]
        for cmd in candidates:
            if shutil.which(cmd[0]):
                try:
                    proc = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=5)
                    return True, proc.stdout
                except (subprocess.SubprocessError, OSError):
                    continue
        return False, ""

    def notify(self, title: str, content: str) -> None:
        """Fire a Termux notification if termux-api is installed."""
        if not shutil.which("termux-notification"):
            return
        try:
            subprocess.run(
                ["termux-notification", "--title", title, "--content", content[:160]],
                timeout=5,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except (subprocess.SubprocessError, OSError):
            pass
