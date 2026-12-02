"""Slice 1, step 3: what happened after you applied (submitted -> replied -> interview -> offer / rejected), with dated notes.

Offline only: no network, no Ollama, no browser.
"""

from __future__ import annotations

import contextlib
import io
import sqlite3
from datetime import timedelta

import pytest

import tracker
from state import LIFECYCLE_STAGES, ApplicationTransaction, StateStore
from tests.test_p0_safety import tmp_cwd
from tests.test_tui_data import NOW, add_app, project, runs
from tui import data, render


def _store(tmp_path):
    store = StateStore(tmp_path / "s.db")
    run_id = store.start_run("stage3", "h")
    for jid in ("j1", "j2"):
        store.conn.execute(
            "INSERT INTO jobs(id, run_id, title, company, company_norm, apply_url, apply_url_canon, source, score, created_at, updated_at)"
            " VALUES (?, ?, 'Backend Dev', ?, ?, ?, ?, 's', 0.5, 't', 't')", (jid, run_id, f"Co {jid}", f"co {jid}", f"https://a/{jid}", f"https://a/{jid}"))
    store.conn.commit()
    return store, run_id


def _stage(store, job_id):
    return store.conn.execute("SELECT lifecycle FROM applications WHERE job_id = ?", (job_id,)).fetchone()["lifecycle"]


# ---- the rules ------------------------------------------------------------------------------------------------------


def test_a_confirmed_submit_starts_the_lifecycle(tmp_path):
    store, run_id = _store(tmp_path)
    tx = ApplicationTransaction(store, "j1", run_id, "autonomous")
    tx.mark("in_progress")
    assert _stage(store, "j1") is None
    tx.mark("submitted")
    assert _stage(store, "j1") == "submitted"
    assert [(e["kind"], e["stage"]) for e in store.lifecycle_events("j1")] == [("stage", "submitted")]
    tx.mark("submitted")                                                                 # marked twice: still one start event
    assert len(store.lifecycle_events("j1")) == 1
    store.close()


def test_stages_move_any_way_and_every_move_is_kept_with_its_note(tmp_path):
    store, run_id = _store(tmp_path)
    ApplicationTransaction(store, "j1", run_id, "autonomous").mark("submitted")
    assert store.set_lifecycle("j1", "interview", "Technical screen Friday 10am") == "submitted"     # returns where it was
    assert store.set_lifecycle("j1", "replied") == "interview"                                     # a correction backwards is allowed
    store.add_lifecycle_note("j1", "Sent the take-home")
    assert store.set_lifecycle("j1", "offer", "") == "replied"
    events = store.lifecycle_events("j1")
    assert [(e["kind"], e["stage"], e["note"]) for e in events] == [
        ("stage", "submitted", ""), ("stage", "interview", "Technical screen Friday 10am"), ("stage", "replied", ""),
        ("note", "replied", "Sent the take-home"), ("stage", "offer", ""),
    ]
    assert all(e["occurred_at"] for e in events) and _stage(store, "j1") == "offer"
    store.close()


def test_only_real_submissions_can_be_tracked_and_stages_are_checked(tmp_path):
    store, run_id = _store(tmp_path)
    ApplicationTransaction(store, "j1", run_id, "autonomous").mark("unconfirmed", error="no confirmation")
    with pytest.raises(ValueError, match="not a submitted application"):
        store.set_lifecycle("j1", "interview")
    with pytest.raises(ValueError, match="not a submitted application"):
        store.set_lifecycle("nope", "interview")
    with pytest.raises(ValueError, match="not a submitted application"):
        store.add_lifecycle_note("j1", "hello")
    ApplicationTransaction(store, "j2", run_id, "autonomous").mark("submitted")
    with pytest.raises(ValueError, match="one of"):
        store.set_lifecycle("j2", "hired")
    with pytest.raises(ValueError, match="empty"):
        store.add_lifecycle_note("j2", "   ")
    assert store.lifecycle_events("j1") == [] and _stage(store, "j2") == "submitted"
    store.close()


def test_a_submission_written_by_an_older_daemon_keeps_its_start_and_is_counted(tmp_path):
    store, run_id = _store(tmp_path)
    ApplicationTransaction(store, "j1", run_id, "autonomous").mark("submitted")
    store.conn.execute("UPDATE applications SET lifecycle = NULL, submitted_at = '2026-11-01T09:00:00+00:00' WHERE job_id = 'j1'")
    store.conn.execute("DELETE FROM lifecycle_events")                                  # what a not-yet-restarted daemon leaves behind
    store.conn.commit()
    assert store.lifecycle_counts()["submitted"] == 1                                    # counted, and listed under its stage
    assert [r["job_id"] for r in store.lifecycle_jobs(stage="submitted")] == ["j1"]
    store.set_lifecycle("j1", "replied", "Recruiter emailed")
    assert [(e["stage"], e["occurred_at"][:10]) for e in store.lifecycle_events("j1")][0] == ("submitted", "2026-11-01")
    assert [e["stage"] for e in store.lifecycle_events("j1")] == ["submitted", "replied"]
    with pytest.raises(ValueError, match="longer than"):
        store.add_lifecycle_note("j1", "x" * 1001)
    assert store.lifecycle_jobs(job_prefix="") == []                                     # an empty id matches nothing
    store.close()


def test_hand_and_later_confirmations_start_it_too(tmp_path):
    store, run_id = _store(tmp_path)
    ApplicationTransaction(store, "j1", run_id, "autonomous").mark("needs_review", error="no automated submit: x")
    assert store.mark_applied_by_hand("j1") and _stage(store, "j1") == "submitted"
    ApplicationTransaction(store, "j2", run_id, "autonomous").mark("unconfirmed", error="?")
    assert store.confirm_unconfirmed("j2", "thank-you page") and _stage(store, "j2") == "submitted"
    assert store.lifecycle_counts() == {stage: (2 if stage == "submitted" else 0) for stage in LIFECYCLE_STAGES}
    store.close()


# ---- the migration --------------------------------------------------------------------------------------------------

OLD = """
CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL, finished_at TEXT, status TEXT NOT NULL,
                   stage TEXT, error_code TEXT, error_message TEXT, config_hash TEXT NOT NULL, profile_hash TEXT);
CREATE TABLE applications (id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, run_id INTEGER NOT NULL, status TEXT NOT NULL,
                   mode TEXT NOT NULL, ats TEXT, ats_id TEXT, started_at TEXT NOT NULL, submitted_at TEXT, finished_at TEXT, error_code TEXT,
                   error_message TEXT, artifacts_dir TEXT, approved_by_user INTEGER, approval_at TEXT, checkpoint_step TEXT,
                   attempts INTEGER NOT NULL DEFAULT 0, UNIQUE(job_id));
INSERT INTO runs(started_at, status, config_hash) VALUES ('2026-01-01', 'completed', 'x');
INSERT INTO applications(job_id, run_id, status, mode, started_at, submitted_at) VALUES ('s', 1, 'submitted', 'autonomous', '2026-01-02', '2026-01-03T10:00:00+00:00');
INSERT INTO applications(job_id, run_id, status, mode, started_at) VALUES ('f', 1, 'failed', 'autonomous', '2026-01-02');
"""


def test_an_existing_database_gets_its_submissions_tracked_without_losing_anything(tmp_path):
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as conn:
        conn.executescript(OLD)
    for _ in range(2):                                                                    # opened twice: nothing doubled
        store = StateStore(db)
        try:
            assert dict(store.conn.execute("SELECT job_id, lifecycle FROM applications").fetchall()) == {"s": "submitted", "f": None}
            events = store.lifecycle_events("s")
            assert [(e["stage"], e["occurred_at"]) for e in events] == [("submitted", "2026-01-03T10:00:00+00:00")]
        finally:
            store.close()


# ---- the command ----------------------------------------------------------------------------------------------------


def _run(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        try:
            code = tracker.main(list(argv))
        except SystemExit as e:                                                             # argparse refusing an argument
            code = e.code
    return code, out.getvalue()


def test_the_tracker_command():
    with tmp_cwd() as tmp:
        store = project(tmp)
        _, new = runs(store)
        add_app(store, new, "acme-123", "submitted", timedelta(hours=-3), title="Backend Engineer", company="Acme")
        add_app(store, new, "acme-456", "submitted", timedelta(hours=-2), title="Data Engineer", company="Acme")
        add_app(store, new, "beta-9", "submitted", timedelta(hours=-2), title="Platform Engineer", company="Beta")
        add_app(store, new, "gone-1", "failed", timedelta(hours=-1), message="no apply button found")
        store.close()

        code, out = _run("status", "acme-1", "interview", "--note", "Technical screen Friday 10am")      # a prefix is enough
        assert code == 0 and "Backend Engineer @ Acme: submitted -> interview" in out
        code, out = _run("note", "acme-123", "Prepared system design notes")
        assert code == 0
        code, out = _run("show", "acme-123")
        assert code == 0 and "Technical screen Friday 10am" in out and "Prepared system design notes" in out and "interview" in out
        code, out = _run("list", "--stage", "interview")
        assert code == 0 and "acme-123" in out and "beta-9" not in out
        code, out = _run("funnel")
        assert code == 0 and "submitted 2" in out and "interview 1" in out

        assert _run("status", "gone-1", "replied")[0] == 1                                  # not a submission
        assert _run("status", "zzz", "replied")[0] == 1                                     # unknown job
        code, out = _run("status", "acme", "replied")                                       # two jobs start with it: say which, change nothing
        assert code == 1 and "acme-123" in out and "acme-456" in out
        assert _run("status", "acme-123", "hired")[0] == 2                                  # not a stage (argparse refuses it)


# ---- shown to you ---------------------------------------------------------------------------------------------------


def test_the_dashboard_shows_the_pipeline_and_a_jobs_history():
    with tmp_cwd() as tmp:
        store = project(tmp)
        _, new = runs(store)
        add_app(store, new, "a1", "submitted", timedelta(hours=-3))
        add_app(store, new, "a2", "submitted", timedelta(hours=-2), company="Beta")
        store.conn.execute("UPDATE applications SET lifecycle = 'submitted', submitted_at = '2026-11-01T09:00:00+00:00'")   # sent before today
        store.conn.commit()
        store.set_lifecycle("a1", "interview", "Friday 10am")
        store.close()

        snap = data.snapshot(tmp, now=NOW, with_ollama=False)
        assert snap.pipeline == {"submitted": 1, "replied": 0, "interview": 1, "rejected": 0, "offer": 0}
        assert "After you applied" in render.render_funnel(snap).plain and "interview 1" in render.render_funnel(snap).plain
        detail = data.job_detail(tmp, "a1")
        assert [e["stage"] for e in detail["lifecycle"]] == ["submitted", "interview"]       # the start is filled in, dated when it was sent
        assert "Friday 10am" in render.render_job(detail).plain


def test_the_dashboard_copes_with_a_database_without_the_pipeline():
    with tmp_cwd() as tmp:
        (tmp / "config.yaml").write_text("daemon: {interval_seconds: 3600}\n", encoding="utf-8")
        with sqlite3.connect(tmp / "state.db") as conn:
            conn.executescript(OLD)
        snap = data.snapshot(tmp, now=NOW, with_ollama=False)
        assert snap.pipeline == {}
        assert data.job_detail(tmp, "s")["lifecycle"] == []


def test_the_web_buttons_move_a_stage_and_refuse_nonsense():
    from gui.service import ActionError
    from tests.test_p11_gui import project as gui_project

    with gui_project() as desk:
        submitted = desk.inbox()["submitted"]
        assert submitted, "the GUI fixture has a submitted application"
        job_id = submitted[0]["job_id"]
        assert submitted[0]["lifecycle"] == "submitted"
        done = desk.act("lifecycle", {"job_id": job_id, "stage": "replied", "note": "Recruiter emailed"})
        assert done["ok"] and "replied" in done["message"]
        assert [e["note"] for e in desk.job(job_id)["lifecycle"]][-1] == "Recruiter emailed"
        assert [r for r in desk.inbox()["submitted"] if r["job_id"] == job_id][0]["lifecycle"] == "replied"
        assert desk.overview()["pipeline"]["replied"] == 1
        for bad in ({"job_id": job_id, "stage": "hired"}, {"job_id": "nope", "stage": "replied"}, {"job_id": job_id, "stage": "offer", "note": "x" * 5000}):
            with pytest.raises(ActionError):
                desk.act("lifecycle", bad)
