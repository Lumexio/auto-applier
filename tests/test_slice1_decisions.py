"""Slice 1, step 2: every skipped, parked, waiting or finished job says why in plain language, with the picture that shows it.

Offline only: no network, no Ollama, no browser.
"""

from __future__ import annotations

import os
import sqlite3
import time
from datetime import timedelta

import pending
from decisions import DROP_REASONS, explain
from stage2_filter.rank import stage2_run
from stage3_apply.ats_handlers.base import NeedsHumanInput
from state import ApplicationTransaction, StateStore
from tests.test_p0_safety import tmp_cwd
from tests.test_tui_data import NOW, add_app, project, runs
from tui import data, render

# ---- the wording ------------------------------------------------------------------------------------------------


def test_the_six_required_phrases():
    assert explain("skipped", "not_a_fit", "not a fit (20%): salary below minimum of 60000") == "Salary below minimum"
    assert explain("skipped", "not_a_fit", "not somewhere you can work: 'Berlin' is not open to MX") == "Location ineligible"
    assert explain("skipped", None, "Login required") == "Waiting for login"
    assert explain("needs_review", "needs_answers", "1 required question(s) need your answer: How many years of Go experience?") == "Missing experience answer"
    assert explain("submitted") == "Application confirmed"
    assert explain("unconfirmed", None, "clicked submit, no confirmation") == "Unconfirmed — queued for second look"


def test_every_other_outcome_has_its_own_sentence():
    cases = {
        ("skipped", None, "CAPTCHA encountered: hcaptcha"): "Blocked by CAPTCHA",
        ("skipped", "closed", "posting closed"): "Posting closed",
        ("skipped", "declined", "you chose to skip this posting"): "Declined by you",
        ("skipped", None, None): "Skipped by you",
        ("skipped", "not_a_fit", "not a fit (12%): needs 10 years of Java"): "Not a fit: needs 10 years of Java",
        ("needs_review", "needs_answers", "1 required question(s) need your answer: Are you willing to travel?"): "Missing answer: Are you willing to travel?",
        ("needs_review", "probation", "new site"): "Held: new site on probation",
        ("needs_review", "fit_disagreement", "the fit models disagree"): "Fit disagreement — your call",
        ("needs_review", "salary_review", "Confirm annual salary"): "Salary not confirmed — check before applying",
        ("needs_review", "location_review", "Confirm this job is remote"): "Location not confirmed — check before applying",
        ("needs_review", "stopped", "Stopped before submission"): "Stopped before submitting",
        ("needs_review", "rejected_by_form", "email is invalid"): "Form rejected the submission: email is invalid",
        ("needs_review", None, "no automated submit: external_application_required"): "Apply by hand on the company's site",
        ("needs_review", None, "interrupted: outcome unknown, verify manually"): "Interrupted — check whether it went through",
        ("failed", None, "no apply button found"): "Failed: no apply button found",
        ("duplicate", None, None): "Already applied",
        ("submitted", None, "applied by hand (marked in the web interface)"): "Applied by you",
        ("submitted", None, "confirmed on a later look: thank you page"): "Application confirmed (on a second look)",
        ("in_progress", None, None): "Applying now",
    }
    for (status, code, message), want in cases.items():
        assert explain(status, code, message) == want, (status, code, message)
    # look-alikes that must not be labelled salary / experience
    assert explain("skipped", "not_a_fit", "not a fit (40%): requires minimum 8 years, salary not listed") == "Not a fit: requires minimum 8 years, salary not listed"
    assert explain("needs_review", "needs_answers", "1 required question(s) need your answer: What year did you graduate?") == "Missing answer: What year did you graduate?"
    assert explain("needs_review", "needs_answers", "1 required question(s) need your answer: Do you have experience with Kubernetes?").startswith("Missing answer:")
    assert explain("needs_review", "needs_answers", "1 required question(s) need your answer: Years of professional experience") == "Missing experience answer"
    assert explain("weird_status", None, None) == "weird status"                                    # unknown: still a sentence, never a crash
    assert len(explain("failed", None, "x" * 500)) <= 140


# ---- written by the code paths ----------------------------------------------------------------------------------


def _store(tmp_path):
    store = StateStore(tmp_path / "s.db")
    run_id = store.start_run("stage3", "h")
    store.conn.execute(
        "INSERT INTO jobs(id, run_id, title, company, company_norm, apply_url, apply_url_canon, source, score, created_at, updated_at)"
        " VALUES ('j1', ?, 'Dev', 'Acme', 'acme', 'https://a/1', 'https://a/1', 's', 0.5, 't', 't')", (run_id,))
    store.conn.commit()
    return store, run_id


def _app(store):
    return dict(store.conn.execute("SELECT * FROM applications WHERE job_id = 'j1'").fetchone())


def test_mark_writes_the_reason_for_each_stage3_outcome(tmp_path):
    store, run_id = _store(tmp_path)
    tx = ApplicationTransaction(store, "j1", run_id, "autonomous")
    question = NeedsHumanInput([{"label": "How many years of experience do you have with Go?"}])
    steps = [                                                                         # the arguments stage 3 passes for each outcome
        ("skipped", {"error": "Login required"}, "Waiting for login"),
        ("needs_review", {"error": str(question)[:300], "error_code": "needs_answers"}, "Missing experience answer"),
        ("skipped", {"error": "not somewhere you can work: 'Berlin' is not open to MX", "error_code": "not_a_fit"}, "Location ineligible"),
        ("unconfirmed", {"error": "no confirmation seen"}, "Unconfirmed — queued for second look"),
        ("submitted", {}, "Application confirmed"),
    ]
    for status, kwargs, want in steps:
        tx.mark(status, **kwargs)
        assert _app(store)["decision_reason"] == want, status
    store.close()


def test_the_hand_decisions_write_their_reason_too(tmp_path):
    store, run_id = _store(tmp_path)
    ApplicationTransaction(store, "j1", run_id, "autonomous").mark("needs_review", error="something odd")
    assert store.skip_by_hand("j1") and _app(store)["decision_reason"] == "Declined by you"
    store.conn.execute("UPDATE applications SET status = 'needs_review', decision_screenshot = 'applications/j1/failure.png' WHERE job_id = 'j1'")
    assert store.mark_applied_by_hand("j1") and _app(store)["decision_reason"] == "Applied by you"
    assert _app(store)["decision_screenshot"] is None                                   # the old failure page no longer describes it
    store.conn.execute("UPDATE applications SET status = 'unconfirmed' WHERE job_id = 'j1'")
    assert store.confirm_unconfirmed("j1", "thank-you page") and _app(store)["decision_reason"] == "Application confirmed (on a second look)"
    assert store.finalize_fit_skip("j1", "not a fit (10%): salary below minimum") and _app(store)["decision_reason"] == "Salary below minimum"
    store.conn.execute("UPDATE applications SET status = 'in_progress', started_at = '2000-01-01T00:00:00+00:00' WHERE job_id = 'j1'")
    assert store.recover_stale_in_progress(10) == 1
    assert _app(store)["decision_reason"] == "Interrupted — check whether it went through"
    store.close()


# ---- the picture --------------------------------------------------------------------------------------------------


def test_the_picture_from_this_attempt_is_linked_and_an_older_one_is_not(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store, run_id = _store(tmp_path)
    folder = tmp_path / "applications" / "j1"
    folder.mkdir(parents=True)
    old = folder / "form_snapshot.png"
    old.write_bytes(b"png")
    an_hour_ago = time.time() - 3600
    os.utime(old, (an_hour_ago, an_hour_ago))

    tx = ApplicationTransaction(store, "j1", run_id, "autonomous", evidence_dir=folder)
    tx.mark("failed", error="no apply button found")
    assert _app(store)["decision_screenshot"] is None                                  # last attempt's form, not this one: no picture

    (folder / "failure.png").write_bytes(b"png")
    tx.mark("skipped", error="Login required")
    assert _app(store)["decision_screenshot"] == "applications/j1/failure.png"

    (folder / "failure.png").unlink()
    old.write_bytes(b"png2")                                                         # this attempt's form snapshot
    tx.mark("submitted")
    assert _app(store)["decision_screenshot"] == "applications/j1/form_snapshot.png"
    store.close()


# ---- stage 2's drop log -------------------------------------------------------------------------------------------


def test_stage2_logs_salary_and_location_drops_once_per_posting(tmp_state_store):
    run_id = tmp_state_store.start_run("stage2", config_hash="t")
    raw = [
        {"id": "cheap", "title": "Software Engineer", "company": "Cheap", "apply_url": "https://c.com/1?ref=x", "source": "t", "salary_max": 30000},
        {"id": "far", "title": "Software Engineer", "company": "Far", "apply_url": "https://f.com/1", "source": "t", "location": "Berlin, Germany (On-site)"},
        {"id": "ok", "title": "Software Engineer", "company": "Fine", "apply_url": "https://o.com/1", "source": "t", "location": "Remote"},
    ]
    profile = {"skills": ["Python"], "min_salary": 60000}
    facts = {"location": {"country": "MX"}, "work_authorization": {"authorized_countries": ["MX"]}}
    cfg = {"stage2": {"location": {"enabled": True}}}
    for _ in range(2):                                                                   # the same postings seen again next cycle
        stage2_run([dict(j) for j in raw], profile, state=tmp_state_store, run_id=run_id, config=cfg, facts=facts)
    rows = {r["company"]: r for r in tmp_state_store.stage2_drops()}
    assert set(rows) == {"Cheap", "Far"}
    assert rows["Cheap"]["reason"] == DROP_REASONS["salary"] == "Salary below minimum"
    assert rows["Far"]["reason"] == DROP_REASONS["location"] == "Location ineligible"
    assert "Berlin" in rows["Far"]["detail"] and rows["Cheap"]["seen_count"] == 2


def test_the_drop_log_forgets_old_rows(tmp_state_store):
    tmp_state_store.log_stage2_drop({"title": "T", "company": "C", "apply_url": "https://x/1"}, "salary", "")
    tmp_state_store.conn.execute("UPDATE stage2_drops SET last_seen_at = '2000-01-01T00:00:00+00:00'")
    tmp_state_store.log_stage2_drop({"title": "T2", "company": "C2", "apply_url": "https://x/2"}, "location", "")
    assert [r["company"] for r in tmp_state_store.stage2_drops()] == ["C2"]


# ---- the in-place migration -------------------------------------------------------------------------------------

OLD = """
CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL, finished_at TEXT, status TEXT NOT NULL,
                   stage TEXT, error_code TEXT, error_message TEXT, config_hash TEXT NOT NULL, profile_hash TEXT);
CREATE TABLE applications (id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, run_id INTEGER NOT NULL, status TEXT NOT NULL,
                   mode TEXT NOT NULL, ats TEXT, ats_id TEXT, started_at TEXT NOT NULL, submitted_at TEXT, finished_at TEXT, error_code TEXT,
                   error_message TEXT, artifacts_dir TEXT, approved_by_user INTEGER, approval_at TEXT, checkpoint_step TEXT,
                   attempts INTEGER NOT NULL DEFAULT 0, UNIQUE(job_id));
INSERT INTO runs(started_at, status, config_hash) VALUES ('2026-01-01', 'completed', 'x');
INSERT INTO applications(job_id, run_id, status, mode, started_at, error_message) VALUES ('a', 1, 'skipped', 'autonomous', 't', 'Login required');
INSERT INTO applications(job_id, run_id, status, mode, started_at) VALUES ('b', 1, 'submitted', 'autonomous', 't');
"""


def test_existing_applications_get_their_reason_backfilled(tmp_path):
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as conn:
        conn.executescript(OLD)
    store = StateStore(db)
    try:
        got = dict(store.conn.execute("SELECT job_id, decision_reason FROM applications").fetchall())
        assert got == {"a": "Waiting for login", "b": "Application confirmed"}
        assert store.conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 2
        store.conn.execute("UPDATE applications SET decision_reason = NULL")              # a backfill cut short by a crash
        store.conn.commit()
    finally:
        store.close()
    again = StateStore(db)                                                                # finishes on the next start
    try:
        assert dict(again.conn.execute("SELECT job_id, decision_reason FROM applications").fetchall()) == got
    finally:
        again.close()


def test_stage2_survives_a_locked_drop_log(tmp_state_store, monkeypatch):
    def locked(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(tmp_state_store, "log_stage2_drops", locked)
    run_id = tmp_state_store.start_run("stage2", config_hash="t")
    raw = [{"id": "cheap", "title": "Software Engineer", "company": "Cheap", "apply_url": "https://c.com/1", "source": "t", "salary_max": 1}]
    jobs, diag = stage2_run(raw, {"skills": ["Python"], "min_salary": 60000}, state=tmp_state_store, run_id=run_id)
    assert jobs == [] and diag.removed_salary == 1                                        # the cycle carries on


# ---- shown to you ---------------------------------------------------------------------------------------------------


def test_pending_tui_and_job_detail_show_reason_ranking_and_picture():
    with tmp_cwd() as tmp:
        store = project(tmp)
        _, new = runs(store)
        add_app(store, new, "p1", "needs_review", timedelta(hours=-2), title="Odd one", company="Cco", message="something unexpected")
        store.conn.execute("UPDATE applications SET decision_screenshot = 'applications/p1/failure.png' WHERE job_id = 'p1'")
        store.conn.execute("UPDATE jobs SET rank_explanation = 'High priority: matches 5/6 skills (Python), remote (US)' WHERE id = 'p1'")
        add_app(store, new, "p2", "needs_review", timedelta(hours=-1), title="Hand", company="Dco", message="no automated submit: x")
        store.conn.commit()

        rows = {r.job_id: r for r in data.parked_for_you(tmp)}
        assert rows["p1"].reason == "Needs review: something unexpected"                    # not stored (direct insert): worked out on the fly
        assert rows["p1"].screenshot == "applications/p1/failure.png"
        assert rows["p1"].rank_explanation.startswith("High priority")
        assert rows["p2"].reason == "Apply by hand on the company's site"

        snap = data.snapshot(tmp, now=NOW, with_ollama=False)
        text = pending.render(snap, data.parked_for_you(tmp), color=False, width=140, now=NOW)
        assert "Needs review: something unexpected" in text
        assert "applications/p1/failure.png" in text and "High priority: matches 5/6 skills" in text

        detail = data.job_detail(tmp, "p1")
        assert detail["job"]["rank_explanation"].startswith("High priority")
        shown = render.render_job(detail).plain
        assert "Why  Needs review: something unexpected" in shown
        assert "Ranked  High priority" in shown and "applications/p1/failure.png" in shown
        assert {r.job_id: r.reason for r in snap.recent}["p2"] == "Apply by hand on the company's site"
        store.close()


def test_the_web_job_view_gives_the_reason_ranking_and_a_servable_picture():
    from tests.test_p11_gui import project as gui_project

    with gui_project() as desk:
        with sqlite3.connect(desk.db_path) as conn:
            conn.execute("UPDATE applications SET decision_screenshot = 'applications/p1/form_snapshot.png' WHERE job_id = 'p1'")
            conn.execute("UPDATE jobs SET rank_explanation = 'Medium priority: matches 3/6 skills' WHERE id = 'p1'")
        d = desk.job("p1")
        assert d["reason"] and d["rank_explanation"] == "Medium priority: matches 3/6 skills"
        assert d["decision_picture"] == "form_snapshot.png" and desk.file("p1", d["decision_picture"]) is not None
        with sqlite3.connect(desk.db_path) as conn:                                       # a path that is not one of the job's pictures
            conn.execute("UPDATE applications SET decision_screenshot = '../../secrets.png' WHERE job_id = 'p1'")
        assert desk.job("p1")["decision_picture"] == ""
        inbox = desk.inbox()
        rows = [r for key in ("apply_by_hand", "verify", "other", "unconfirmed", "failed", "submitted", "skipped") for r in inbox[key]]
        assert rows and all(r["reason"] for r in rows)


def test_the_dashboard_reads_a_database_that_was_never_migrated():
    with tmp_cwd() as tmp:
        (tmp / "config.yaml").write_text("daemon: {interval_seconds: 3600}\n", encoding="utf-8")
        with sqlite3.connect(tmp / "state.db") as conn:
            conn.executescript(OLD)
            conn.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, title TEXT, company TEXT, apply_url TEXT, url TEXT, score REAL, reason TEXT)")
            conn.execute("UPDATE applications SET status = 'needs_review', error_message = 'something odd' WHERE job_id = 'a'")
        rows = data.parked_for_you(tmp)                                                     # no decision_* or ranking columns: still works
        assert [(r.job_id, r.reason, r.screenshot) for r in rows] == [("a", "Needs review: something odd", "")]
        assert data.job_detail(tmp, "a")["app"]["status"] == "needs_review"
