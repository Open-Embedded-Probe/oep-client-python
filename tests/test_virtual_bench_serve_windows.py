"""virtual_bench_serve on Windows: the module imports without the Unix-only modules (tty / termios / fcntl / pty), and
stdin's command lines come through a socket pair (Windows' select waits on sockets only)."""
import os
import select
import subprocess
import sys
import time

from oep_client import virtual_bench_serve as vbs

PLATFORM = sys.platform

BLOCK = """
import sys, importlib.abc
class Block(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path, target=None):
        if name in ("termios", "tty", "fcntl", "pty"):
            raise ModuleNotFoundError(f"No module named {name!r}")
sys.meta_path.insert(0, Block())
for name in ("termios", "tty", "fcntl", "pty"):
    sys.modules.pop(name, None)
import oep_client.virtual_bench_serve
"""


def test_imports_without_unix_only_modules():
    subprocess.run([sys.executable, "-c", BLOCK], check=True)


def test_stdin_lines_through_a_socket_pair(monkeypatch):
    r, w = os.pipe()
    runs = []
    monkeypatch.setattr(vbs.Commands, "run", lambda self, line: runs.append(line))
    with os.fdopen(r, "rb") as stdin:
        monkeypatch.setattr(sys, "stdin", stdin)
        monkeypatch.setattr(sys, "platform", "win32")
        c = vbs.Commands(ep=None)
        monkeypatch.setattr(sys, "platform", PLATFORM)
        assert c.sock is not None and c.watch() == [c.sock]
        os.write(w, b"alpha\nbeta")
        os.close(w)
        ended, start = False, time.monotonic()
        while not ended and time.monotonic() - start < 5:
            readable, _, _ = select.select(c.watch(), [], [], 0.1)
            ended = c.poll(readable)
    assert runs == [b"alpha", b"beta"]
    assert ended and c.sock is None
