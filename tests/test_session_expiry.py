"""Expired game session: the worker exits with _SESSION_EXPIRED_EXIT instead of the stock
close (which SIGTERMed PID 1 and left the container idle until autoheal, ~36 min); the
supervisor waits a while, longer on repeats, then ends PID 1 so Docker restarts it."""
import os
import pty
import select
import signal
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import bot_launcher as bl


class _Exited(Exception):
    pass


@pytest.fixture
def no_exit(monkeypatch):
    codes = []

    def fake_exit(code):
        codes.append(code)
        raise _Exited(code)

    monkeypatch.setattr(bl.os, "_exit", fake_exit)
    return codes


def test_patched_close_exits_the_worker_only(no_exit):
    class Session:
        def __closeIkabot(self):
            raise AssertionError("stock close must not run")

        def expire(self):
            self.__closeIkabot()

    assert bl._patch_session_close(Session) is True
    with pytest.raises(_Exited):
        Session().expire()
    assert no_exit == [bl._SESSION_EXPIRED_EXIT]


def test_missing_stock_close_is_reported():
    class Session:
        pass

    assert bl._patch_session_close(Session) is False


def test_stock_session_still_has_the_close_we_patch():
    # Read the source: importing it needs the bot's runtime deps (requests), absent in CI.
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, "ikabot", "ikabot", "web", "session.py")
    if not os.path.exists(path):
        pytest.skip("local ikabot checkout predates ikabot/web/session.py")
    src = open(path, encoding="utf-8").read()
    if "def __printSessionRotated" not in src:
        pytest.skip("local ikabot predates the session-rotated close (7.8.0)")
    assert "class Session" in src
    assert "def __closeIkabot(self)" in src
    assert "self.__closeIkabot()" in src


@pytest.mark.parametrize("recent, low, high", [
    (0, 300, 600), (1, 600, 900), (2, 900, 1200), (3, 1200, 1500), (9, 1200, 1500),
])
def test_wait_grows_with_recent_expiries(recent, low, high):
    now = 1_800_000_000
    history = [now - 60 * (i + 1) for i in range(recent)]
    for _ in range(50):
        assert low <= bl._session_expired_wait(now, history) <= high


def test_longest_wait_stays_under_the_healthcheck():
    assert max(h for _, h in bl._SESSION_EXPIRED_WAITS) < 1800


def test_old_expiries_are_forgotten():
    now = 1_800_000_000
    history = [now - bl._EXPIRED_MEMORY_SECS - 1] * 5
    assert 300 <= bl._session_expired_wait(now, history) <= 600


def test_history_round_trip_keeps_only_recent(tmp_path):
    path = str(tmp_path / "session_expired.json")
    now = 1_800_000_000
    bl._save_expired_history([now - bl._EXPIRED_MEMORY_SECS - 5, now - 100], now, path)
    assert bl._load_expired_history(path) == [now - 100, now]


def test_unreadable_history_is_empty(tmp_path):
    bad = tmp_path / "x.json"
    bad.write_text("not json")
    assert bl._load_expired_history(str(bad)) == []
    assert bl._load_expired_history(str(tmp_path / "missing.json")) == []


def _quiet_restart(monkeypatch, tmp_path, shutting_down):
    monkeypatch.setattr(bl, "_EXPIRED_STATE_PATH", str(tmp_path / "s.json"))
    monkeypatch.setattr(bl, "_load_expired_history", lambda path=None: [])
    monkeypatch.setattr(bl, "_save_expired_history", lambda h, n, path=None: None)
    waited = []
    monkeypatch.setattr(bl._shutting_down, "wait", lambda secs: waited.append(secs) or shutting_down)
    return waited


def test_restart_ends_pid1_after_the_wait(monkeypatch, tmp_path, no_exit):
    waited = _quiet_restart(monkeypatch, tmp_path, shutting_down=False)
    with pytest.raises(_Exited):
        bl._restart_after_expired_session()
    assert 300 <= waited[0] <= 600
    assert no_exit == [bl._SESSION_EXPIRED_EXIT]


def test_shutdown_during_the_wait_does_not_exit(monkeypatch, tmp_path, no_exit):
    _quiet_restart(monkeypatch, tmp_path, shutting_down=True)
    bl._restart_after_expired_session()
    assert no_exit == []


class _DeadWorker:
    def __init__(self, code):
        self.exitcode = code

    def join(self):
        pass


def test_supervisor_restarts_instead_of_respawning(monkeypatch):
    calls = []
    monkeypatch.setattr(bl, "_restart_after_expired_session", lambda: calls.append("restart"))
    monkeypatch.setattr(bl, "_spawn_worker", lambda *a: calls.append("spawn"))
    bl._shutting_down.clear()
    bl._supervise(None, None, None, [_DeadWorker(bl._SESSION_EXPIRED_EXIT)])
    assert calls == ["restart"]


def test_supervisor_still_respawns_other_deaths(monkeypatch):
    calls = []
    holder = [_DeadWorker(1)]

    def spawn(*a):
        calls.append("spawn")
        bl._shutting_down.set()          # stop the loop after one respawn
        return _DeadWorker(1), None

    monkeypatch.setattr(bl, "_spawn_worker", spawn)
    monkeypatch.setattr(bl, "_restart_after_expired_session", lambda: calls.append("restart"))
    monkeypatch.setattr(bl._shutting_down, "wait", lambda secs: False)
    bl._shutting_down.clear()
    try:
        bl._supervise(None, None, None, holder)
    finally:
        bl._shutting_down.clear()
    assert calls == ["spawn"]


_WORKER_PROMPT = """
import getpass, os, sys
sys.path[:0] = {paths!r}
from empire_utils import detach_from_terminal
os.close(os.open("/dev/tty", os.O_RDWR))      # the test is void without a controlling tty
print("HAS_TTY", flush=True)
if {detach}:
    detach_from_terminal()
try:
    getpass.getpass("[Enter]")
except EOFError:
    print("EOF", flush=True)
"""


def _run_on_a_tty(detach, timeout):
    """Run the prompt in a forked child that has a controlling terminal, like the worker."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = _WORKER_PROMPT.format(paths=[os.path.join(root, "bot"), root], detach=detach)
    env = dict(os.environ, IKABOT_NO_FILE_LOG="1")
    # pty.fork() makes its child a session leader; the worker is not one, hence the extra process.
    outer = "import subprocess, sys; subprocess.run([sys.executable, '-c', sys.argv[1]])"
    pid, fd = pty.fork()
    if pid == 0:
        os.execve(sys.executable, [sys.executable, "-c", outer, code], env)
    out = b""
    deadline = time.time() + timeout
    try:
        while time.time() < deadline and b"EOF" not in out:
            if select.select([fd], [], [], 0.2)[0]:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                out += chunk
    finally:
        os.close(fd)                          # hangs up the terminal
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        os.waitpid(pid, 0)
    return out.decode(errors="replace")


def test_worker_prompt_gets_eof_instead_of_waiting_on_the_terminal():
    # Stock prints "press [Enter]" through getpass(), which reads /dev/tty, before closing.
    out = _run_on_a_tty(detach=True, timeout=30)
    assert "HAS_TTY" in out, out
    assert "EOF" in out, out


def test_the_prompt_does_block_without_detaching():
    out = _run_on_a_tty(detach=False, timeout=5)
    assert "HAS_TTY" in out and "[Enter]" in out, out
    assert "EOF" not in out
