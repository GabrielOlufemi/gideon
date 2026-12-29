import codecs
import locale
import os
import signal
import subprocess
import sys
import threading
import time

from rich.panel import Panel
from rich.padding import Padding
from rich.live import Live
from rich.text import Text

from gideon.tools.pathsafe import BASE_PATH
from gideon.display import COLORS, LEFT_ONLY, INDENT

BASH_TIMEOUT_SECONDS = 120
LIVE_MAX_LINES = 30


RUN_BASH_SCHEMA = {
    "type": "function",
    "function": {
        "name": "run_bash",
        "description": (
            "Run a shell command in the project's root directory and return its "
            "exit code, stdout, and stderr. Use this for things read_file, "
            "write_file, and list_directories can't do — running tests, installing "
            "packages, checking git status, running scripts, and similar tasks. "
            "This command always requires the user's explicit approval before it "
            "runs, so prefer the more targeted file tools when they're sufficient."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": (
                        "A single shell command line to execute, exactly as you'd "
                        "type it in a terminal (e.g. 'pytest', 'git status', "
                        "'pip install requests'). Multiple commands can be chained "
                        "with '&&' or ';'."
                    )
                },
                "description": {
                    "type": "string",
                    "description": (
                        "A very brief 1-2 sentence explanation of what this "
                        "command does and why it's being run. Helps the user "
                        "understand what they're approving."
                    )
                }
            },
            "required": ["command", "description"]
        }
    }
}


class _Output:
    """Collects a stream's text, keeping only the start and end if it's huge."""

    HEAD = 30_000
    TAIL = 20_000

    def __init__(self):
        self.head = ""
        self.tail = ""
        self.omitted = 0

    def add(self, text: str) -> None:
        room = self.HEAD - len(self.head)
        self.head += text[:room]
        self.tail += text[room:]
        extra = len(self.tail) - self.TAIL
        if extra > 0:
            self.tail = self.tail[extra:]
            self.omitted += extra

    def text(self) -> str:
        gap = f"\n[... {self.omitted:,} characters omitted ...]\n" if self.omitted else ""
        return (self.head + gap + self.tail).replace("\r\n", "\n")

    def last_lines(self, count: int) -> list[str]:
        recent = self.tail if len(self.tail) > 10_000 else self.head[-10_000:] + self.tail
        return recent.splitlines()[-count:]


def _reader(pipe, output: _Output) -> None:
    """Read a pipe as data arrives. Bytes that aren't valid text are replaced."""
    decoder = codecs.getincrementaldecoder(locale.getpreferredencoding(False))(errors="replace")
    try:
        while True:
            data = os.read(pipe.fileno(), 65536)
            if not data:
                break
            output.add(decoder.decode(data))
        output.add(decoder.decode(b"", final=True))
    except OSError:
        pass
    finally:
        pipe.close()


def _kill_tree(process: subprocess.Popen) -> None:
    """Kill the shell and everything it started."""
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True)
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except OSError:
        pass
    process.kill()
    process.wait()


def run_bash(command: str) -> str:

    try:
        process = subprocess.Popen(
            command,
            shell=True,
            cwd=BASE_PATH,
            stdin=subprocess.DEVNULL,  # nobody can type into it, so don't let it wait
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=sys.platform != "win32",  # lets us kill its children too
        )
    except Exception as e:
        return f"Error running '{command}': {e}"

    out, err = _Output(), _Output()
    threads = [
        threading.Thread(target=_reader, args=(process.stdout, out), daemon=True),
        threading.Thread(target=_reader, args=(process.stderr, err), daemon=True),
    ]
    for t in threads:
        t.start()

    start = time.time()
    timed_out = False

    # Build the live display panel
    text = Text("", style="default")
    panel = Padding(
        Panel(text, box=LEFT_ONLY, border_style=COLORS["accent"], padding=(0, 1)),
        INDENT,
    )

    try:
        with Live(panel, refresh_per_second=15, transient=True) as live:
            while process.poll() is None:
                if time.time() - start > BASH_TIMEOUT_SECONDS:
                    _kill_tree(process)
                    timed_out = True
                    break
                _render_panel(live, panel, text, out, err)
                time.sleep(0.05)

            for t in threads:
                t.join(timeout=2)
            _render_panel(live, panel, text, out, err)
    except KeyboardInterrupt:
        _kill_tree(process)
        raise

    status = (
        f"Error: command timed out after {BASH_TIMEOUT_SECONDS} seconds"
        if timed_out else f"exit code: {process.returncode}"
    )
    return f"{status}\nstdout: {out.text()}\nstderr: {err.text()}"


def _render_panel(
    live: Live,
    panel: Padding,
    text: Text,
    out: _Output,
    err: _Output,
) -> None:
    """Show the tail of stdout+stderr in the live panel."""
    lines = (out.last_lines(LIVE_MAX_LINES) + err.last_lines(LIVE_MAX_LINES))[-LIVE_MAX_LINES:]
    text.truncate(0)
    text.append("\n".join(lines))
    live.update(panel)
