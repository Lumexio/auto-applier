"""Start or stop the local Mac dashboard and job-search worker."""
from pathlib import Path
import os
import signal
import sqlite3
import subprocess
import sys
import urllib.request
import webbrowser

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)

def worker_pid():
    db = ROOT / 'state.db'
    if not db.exists():
        return None
    with sqlite3.connect(f'file:{db}?mode=ro', uri=True) as con:
        row = con.execute('SELECT holder_pid FROM daemon_lock WHERE id=1').fetchone()
    if row and row[0]:
        try:
            cmd = subprocess.check_output(['ps', '-p', str(row[0]), '-o', 'command='], text=True)
            if 'daemon.py' in cmd:
                return row[0]
        except subprocess.CalledProcessError:
            pass
    return None

if '--stop' in sys.argv:
    pid = worker_pid()
    if pid:
        os.kill(pid, signal.SIGTERM)
        print('Stopping the worker after its current step. The dashboard stays open.')
    else:
        print('The worker is already stopped.')
    raise SystemExit

try:
    urllib.request.urlopen('http://127.0.0.1:8765/api/ping', timeout=2).close()
except OSError:
    with (ROOT / 'dashboard.log').open('a') as log:
        subprocess.Popen([sys.executable, '-u', '-m', 'gui'], cwd=ROOT,
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
if not worker_pid():
    with (ROOT / 'worker-launch.log').open('a') as log:
        proc = subprocess.Popen([sys.executable, '-u', 'daemon.py'], cwd=ROOT,
                                stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        print(f'Started worker, process {proc.pid}.')
else:
    print('Worker already running.')
webbrowser.open('http://127.0.0.1:8765/')
print('Auto Applier is running. Keep this Mac awake and connected for scheduled searches.')
