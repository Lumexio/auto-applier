"""Local worker controls used by the authenticated dashboard."""
from pathlib import Path
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import json

_LOCK = threading.Lock()
RUN_NOW = '.worker-run-now'
STOP = '.worker-stop'
STARTING = '.worker-starting'


def process_alive(pid):
    """Is process ``pid`` still running? Never sends it anything.

    On Windows ``os.kill(pid, 0)`` is NOT an existence check: 0 is CTRL_C_EVENT, so it tries to send Ctrl+C to that process group
    (and usually fails, which made a running daemon look stopped). Windows is asked directly instead (tui.data.pid_alive:
    OpenProcess + GetExitCodeProcess); when it cannot tell, the process counts as alive, so nothing is started twice beside it."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == 'nt':
        from tui.data import pid_alive
        return pid_alive(pid) is not False
    try:
        os.kill(pid, 0)                                   # POSIX: signal 0 only checks that the process exists
    except PermissionError:
        return True                                       # it exists; it belongs to someone else
    except OSError:
        return False
    return True


def worker_pid(root, db_path):
    if not Path(db_path).is_file():
        return None
    try:
        with sqlite3.connect(f'file:{Path(db_path).resolve()}?mode=ro', uri=True) as con:
            row = con.execute('SELECT holder_pid, holder_host FROM daemon_lock WHERE id=1').fetchone()
        if row and row[1] == socket.gethostname() and process_alive(row[0]):
            return int(row[0])
    except (OSError, sqlite3.Error, ValueError):
        pass
    return None


def control(root, db_path, action):
    root = Path(root).resolve()
    if action not in ('start', 'stop', 'run_now'):
        raise ValueError('Unknown worker control')
    with _LOCK:
        pid = worker_pid(root, db_path)
        if action == 'stop':
            try:
                login_state = json.loads((root / '.login-session.json').read_text())
                if login_state.get('state') in ('starting', 'open', 'continuing'):
                    (root / '.login-no-resume').touch()
                if login_state.get('state') == 'continuing' and pid and pid == int(login_state.get('pid') or 0):
                    # The lock is held by the sign-in window finishing one job, not by the worker: a stop file would be read by
                    # nobody and would stop the next daemon at its first step. It ends by itself and does not restart the worker.
                    return ('A "Sign in and continue" job is finishing in the bot\'s browser; it ends by itself and automatic '
                            'applications will not restart afterwards.')
            except (OSError, ValueError):
                pass
        if action != 'stop':
            try:
                login = json.loads((root / '.login-session.json').read_text())
                if login.get('state') in ('starting', 'open', 'continuing') and process_alive(login.get('pid')):
                    # continuing: a "Sign in and continue" job is running in the bot's browser
                    raise ValueError('Finish the sign-in window and click Save and close before starting applications.')
            except (OSError, KeyError, json.JSONDecodeError):
                pass
        if action == 'stop':
            if pid:
                (root / STOP).touch()
                return 'Stopping automatic applications after the current step. No further application will be started.'
            return 'Automatic applications are already stopped.'
        if (root / STOP).exists() and pid:
            raise ValueError('The worker is stopping. Wait until it shows stopped, then start it again.')
        if action == 'run_now' and pid:
            (root / RUN_NOW).touch()
            return 'Run requested. If a search is active, one more run will follow it.'
        if pid:
            return 'Automatic applications are already running.'
        starting = root / STARTING
        if starting.exists() and time.time() - starting.stat().st_mtime < 20:
            return 'The worker is starting.'
        if not (root / 'daemon.py').is_file():
            raise ValueError('The worker program is missing from this project.')
        (root / STOP).unlink(missing_ok=True)
        (root / RUN_NOW).unlink(missing_ok=True)
        starting.touch()
        try:
            with (root / 'worker-launch.log').open('a') as log:
                subprocess.Popen([sys.executable, '-u', str(root / 'daemon.py')], cwd=root,
                                 stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        except Exception:
            starting.unlink(missing_ok=True)
            raise
        return 'Started automatic applications. The first search runs now.'
