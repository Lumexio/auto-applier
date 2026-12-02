"""Telling whether the daemon or a sign-in window is still running, without ever signalling it.

On Windows ``os.kill(pid, 0)`` is not an existence check: 0 is CTRL_C_EVENT, so it tries to send Ctrl+C to that process group (and
usually fails, which made a running daemon look stopped). worker_control.process_alive asks Windows instead (OpenProcess /
GetExitCodeProcess) and only uses os.kill(pid, 0) where it is harmless (POSIX).
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
from unittest.mock import patch

import pytest

import worker_control
from gui import login
from state import StateStore


def never_signal(*_a, **_k):
    raise AssertionError("os.kill must never be used to check a process on Windows")


def finished_pid() -> int:
    done = subprocess.Popen([sys.executable, "-c", "pass"])
    done.wait()
    return done.pid


def test_a_live_process_is_alive_and_a_finished_one_is_not():
    assert worker_control.process_alive(os.getpid()) is True
    assert worker_control.process_alive(finished_pid()) is False
    assert worker_control.process_alive(0) is False and worker_control.process_alive(None) is False
    assert worker_control.process_alive("junk") is False


@pytest.mark.skipif(os.name != "nt", reason="the Windows-only hazard")
def test_on_windows_no_signal_is_ever_sent(tmp_path):
    with patch("os.kill", never_signal):
        assert worker_control.process_alive(os.getpid()) is True
        store = StateStore(tmp_path / "s.db")
        assert store.acquire_lock(pid=os.getpid(), host=socket.gethostname())
        store.close()
        assert worker_control.worker_pid(tmp_path, tmp_path / "s.db") == os.getpid()
        (tmp_path / login.STATE).write_text(json.dumps({"state": "open", "pid": os.getpid()}))
        assert login.status(tmp_path)["state"] == "open"


def test_the_running_daemon_is_seen_as_running(tmp_path):
    store = StateStore(tmp_path / "s.db")
    assert store.acquire_lock(pid=os.getpid(), host=socket.gethostname())
    store.close()
    assert worker_control.worker_pid(tmp_path, tmp_path / "s.db") == os.getpid()


def test_a_lock_left_by_a_dead_daemon_is_not_a_running_one(tmp_path):
    dead = finished_pid()
    StateStore(tmp_path / "s.db").close()
    with sqlite3.connect(tmp_path / "s.db") as conn:
        conn.execute("INSERT INTO daemon_lock(id, holder_pid, holder_host, acquired_at, heartbeat_at) VALUES (1, ?, ?, 't', 't')",
                     (dead, socket.gethostname()))
    assert worker_control.worker_pid(tmp_path, tmp_path / "s.db") is None


def test_the_sign_in_window_state_follows_its_process(tmp_path):
    (tmp_path / login.STATE).write_text(json.dumps({"state": "open", "pid": os.getpid()}))
    assert login.status(tmp_path)["state"] == "open"
    (tmp_path / login.STATE).write_text(json.dumps({"state": "continuing", "pid": finished_pid()}))
    assert login.status(tmp_path)["state"] == "error"
