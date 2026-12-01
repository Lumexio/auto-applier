from pathlib import Path
from unittest.mock import patch

import pytest
from daemon import Daemon
from state import StateStore
import worker_control as controls


def test_running_worker_controls_only_queue_commands_and_never_spawn(tmp_path):
    db = tmp_path / 'state.db'
    store = StateStore(db)
    assert store.acquire_lock()
    with patch.object(controls.subprocess, 'Popen') as spawn:
        assert 'already running' in controls.control(tmp_path, db, 'start')
        assert 'Run requested' in controls.control(tmp_path, db, 'run_now')
        assert (tmp_path / controls.RUN_NOW).exists()
        assert 'Stopping' in controls.control(tmp_path, db, 'stop')
        assert (tmp_path / controls.STOP).exists()
        with pytest.raises(ValueError, match='stopping'):
            controls.control(tmp_path, db, 'run_now')
        spawn.assert_not_called()
    store.release_lock()
    store.close()


def test_start_is_deduplicated_and_only_runs_the_project_worker(tmp_path):
    db = tmp_path / 'state.db'
    (tmp_path / 'daemon.py').write_text('# fake worker')
    with patch.object(controls.subprocess, 'Popen') as spawn:
        assert 'Started' in controls.control(tmp_path, db, 'start')
        assert 'starting' in controls.control(tmp_path, db, 'start')
        spawn.assert_called_once()
        args, kwargs = spawn.call_args
        assert args[0][-1] == str(tmp_path / 'daemon.py')
        assert kwargs['cwd'] == tmp_path
        assert kwargs.get('shell', False) is False
    with pytest.raises(ValueError):
        controls.control(tmp_path, db, 'anything_else')


def test_worker_sleep_wakes_on_run_request_and_stops_on_stop_request(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    d = Daemon()
    Path(controls.RUN_NOW).touch()
    d._sleep(3600)
    assert d.running
    assert not Path(controls.RUN_NOW).exists()
    Path(controls.STOP).touch()
    d._sleep(3600)
    assert not d.running
    d.state.close()
