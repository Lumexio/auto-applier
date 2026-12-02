"""Slice 1, step 4: the daily digest (python digest.py [--days N] [--json], the web panel, the line in pending.py).

Offline only: no network, no Ollama, no browser. Every timestamp is fixed so the --days window is tested on both sides of its edge.
"""

from __future__ import annotations

import contextlib
import io
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import digest
import pending
from state import ApplicationTransaction, StateStore
from tests.test_p0_safety import tmp_cwd
from tests.test_tui_data import project
from tui import data

NOW = datetime(2026, 12, 2, 18, 0, tzinfo=timezone.utc)


def at(**delta) -> str:
    return (NOW - timedelta(**delta)).isoformat()


def _job(store, run_id, jid, title, company, priority=None, why=None, url=None):
    url = url or f"https://{company.lower()}.example/{jid}"
    store.conn.execute(
        "INSERT INTO jobs(id, run_id, title, company, company_norm, apply_url, apply_url_canon, source, score, created_at, updated_at, priority, rank_explanation)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, 's', 0.5, 't', 't', ?, ?)",
        (jid, run_id, title, company, company.lower(), url, url, priority, why))


def _app(store, run_id, jid, status, when, *, code=None, message=None):
    ApplicationTransaction(store, jid, run_id, "autonomous").mark(status, error=message, error_code=code)
    store.conn.execute("UPDATE applications SET started_at = ?, finished_at = ?, submitted_at = ? WHERE job_id = ?",
                       (when, when, when if status == "submitted" else None, jid))


def seeded(root) -> None:
    store = StateStore(root / "state.db")
    run_id = store.start_run("stage3", "h")
    # submitted inside the window (two), and one two days ago (outside --days 1, inside --days 3)
    _job(store, run_id, "s-hi", "Backend Engineer", "Acme", 0.91, "High priority: matches 6/7 skills (Python, Vue, SQL, ...), remote (US), meets $60k floor")
    _job(store, run_id, "s-lo", "Data Engineer", "Beta", 0.52, "Medium priority: matches 3/7 skills (Python, SQL)")
    _job(store, run_id, "s-old", "Platform Engineer", "Gamma", 0.99, "High priority: old one")
    for jid, hours in (("s-hi", 2), ("s-lo", 5), ("s-old", 48)):
        _app(store, run_id, jid, "submitted", at(hours=hours))
    store.conn.execute("DELETE FROM lifecycle_events")                                     # the start events are dated by the tests below
    # blocked / skipped inside the window (five), and one three days ago
    _job(store, run_id, "b-login1", "Dev", "Delta", url="https://www.linkedin.com/jobs/view/1")
    _job(store, run_id, "b-login2", "Dev 2", "Delta2", url="https://www.linkedin.com/jobs/view/2")
    _job(store, run_id, "b-captcha", "Dev 3", "Eps")
    _job(store, run_id, "b-q", "Dev 4", "Zeta")
    _job(store, run_id, "b-fit", "Dev 5", "Eta")
    _job(store, run_id, "b-old", "Dev 6", "Theta")
    _app(store, run_id, "b-login1", "skipped", at(hours=1), message="Login required")
    _app(store, run_id, "b-login2", "skipped", at(hours=3), message="Login required")
    _app(store, run_id, "b-captcha", "skipped", at(hours=4), message="CAPTCHA encountered: hcaptcha")
    _app(store, run_id, "b-q", "needs_review", at(hours=6), code="needs_answers",
         message="1 required question(s) need your answer: How many years of Go experience?")
    _app(store, run_id, "b-fit", "needs_review", at(hours=7), code="fit_disagreement", message="the fit models disagree")
    _app(store, run_id, "b-old", "skipped", at(days=3), message="CAPTCHA encountered: x")
    store.add_pending_questions("b-q", [{"label": "How many years of Go experience?"}])
    # stage 2 drops: one inside, one outside the window
    store.log_stage2_drop({"title": "Cheap job", "company": "Low", "apply_url": "https://low.example/1"}, "salary", "posted 30000")
    store.log_stage2_drop({"title": "Far job", "company": "Away", "apply_url": "https://away.example/1"}, "location", "Berlin")
    store.conn.execute("UPDATE stage2_drops SET last_seen_at = ? WHERE company = 'Low'", (at(hours=8),))
    store.conn.execute("UPDATE stage2_drops SET last_seen_at = ? WHERE company = 'Away'", (at(days=5),))
    # after you applied: an interview inside the window, a reply outside
    store.set_lifecycle("s-old", "replied", "Recruiter emailed")
    store.set_lifecycle("s-hi", "interview", "Technical screen Friday 10am")
    store.conn.execute("UPDATE lifecycle_events SET occurred_at = ? WHERE stage = 'submitted'", (at(days=10),))
    store.conn.execute("UPDATE lifecycle_events SET occurred_at = ? WHERE stage = 'replied'", (at(days=2),))
    store.conn.execute("UPDATE lifecycle_events SET occurred_at = ? WHERE stage = 'interview'", (at(hours=1),))
    # an outreach draft waiting for approval
    store.conn.execute(
        "INSERT INTO outreach_queue(job_id, company, job_title, recruiter_name, recruiter_url, drafted_text, message_text, created_at)"
        " VALUES ('s-hi', 'Acme', 'Backend Engineer', 'Sam', 'https://www.linkedin.com/in/sam', 'hi', 'hi', ?)", (at(hours=1),))
    store.conn.commit()
    store.close()


def _build(root, days=1):
    conn = data._connect(root / "state.db")
    try:
        return digest.build(conn, now=NOW, days=days)
    finally:
        conn.close()


# ---- the content ------------------------------------------------------------------------------------------------------


def test_the_window_includes_what_happened_since_and_nothing_older():
    with tmp_cwd() as tmp:
        project(tmp).close()
        seeded(tmp)
        d = _build(tmp, days=1)
        assert d["since"] == at(days=1) and d["days"] == 1
        assert [s["job_id"] for s in d["submitted"]["items"]] == ["s-hi", "s-lo"]                   # highest priority first; s-old is outside
        assert d["submitted"]["top"][0]["rank_explanation"].startswith("High priority: matches 6/7")
        groups = {(g["reason"], g["where"]): g for g in d["blocked"]["groups"]}
        assert groups[("Waiting for login", "applying")]["count"] == 2
        assert groups[("Blocked by CAPTCHA", "applying")]["count"] == 1                             # b-old is outside
        assert groups[("Salary below minimum", "filtering")]["count"] == 1                          # Away is outside
        assert ("Location ineligible", "filtering") not in groups
        assert d["blocked"]["count"] == 6
        assert [g["count"] for g in d["blocked"]["groups"]] == sorted((g["count"] for g in d["blocked"]["groups"]), reverse=True)
        assert [(e["stage"], e["note"]) for e in d["pipeline"]["events"]] == [("interview", "Technical screen Friday 10am")]
        assert d["pipeline"]["counts"] == {"interview": 1}

        wide = _build(tmp, days=3)
        assert [s["job_id"] for s in wide["submitted"]["items"]] == ["s-old", "s-hi", "s-lo"]
        assert {e["stage"] for e in wide["pipeline"]["events"]} == {"interview", "replied"}


def test_the_actions_say_exactly_what_to_do():
    with tmp_cwd() as tmp:
        project(tmp).close()
        seeded(tmp)
        actions = {a["kind"]: a for a in _build(tmp)["actions"]}
        assert actions["questions"]["count"] == 1 and "python answers.py" in actions["questions"]["command"]
        assert actions["questions"]["items"] == ["How many years of Go experience?"]
        assert actions["login"]["count"] == 2 and actions["login"]["items"] == ["linkedin.com (2 jobs)"]
        assert actions["fit"]["count"] == 1 and "python fit_review.py list" in actions["fit"]["command"]
        assert actions["outreach"]["count"] == 1 and "python outreach_queue.py list" in actions["outreach"]["command"]
        assert "apply_by_hand" not in actions                                                     # nothing of that kind: not listed


# ---- the formats ------------------------------------------------------------------------------------------------------


def test_the_text_reads_in_four_numbered_sections():
    with tmp_cwd() as tmp:
        project(tmp).close()
        seeded(tmp)
        text = digest.format_text(_build(tmp))
        assert text.splitlines()[0] == "DIGEST · last 24 hours (since 2026-12-01 18:00 UTC)"
        for heading in ("1. Applications submitted: 2", "2. Blocked or skipped: 6", "3. After you applied: 1 interview", "4. Needs you:"):
            assert heading in text, heading
        assert "• Backend Engineer @ Acme — High priority: matches 6/7 skills" in text
        assert "• Waiting for login ×2 (while applying)" in text and "• Salary below minimum ×1 (filtered out)" in text
        assert "interview  Backend Engineer @ Acme — Technical screen Friday 10am" in text
        assert "• 1 question the forms asked — python answers.py pending" in text


def test_an_empty_window_still_says_so():
    with tmp_cwd() as tmp:
        project(tmp).close()
        text = digest.format_text(_build(tmp, days=7))
        assert "last 7 days" in text.splitlines()[0]
        assert "1. Applications submitted: 0" in text and "Nothing is waiting for you." in text


def test_the_command_prints_text_or_json_and_checks_days():
    with tmp_cwd() as tmp:
        project(tmp).close()
        seeded(tmp)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            assert digest.main(["--json", "--days", "1"], now=NOW) == 0
        payload = json.loads(out.getvalue())
        assert set(payload) >= {"generated_at", "since", "days", "submitted", "blocked", "pipeline", "actions"}
        assert payload["submitted"]["count"] == 2
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            assert digest.main([], now=NOW) == 0
        assert out.getvalue().startswith("DIGEST · last 24 hours")
        err = io.StringIO()
        with contextlib.redirect_stdout(err), contextlib.redirect_stderr(err):
            try:
                code = digest.main(["--days", "0"], now=NOW)
            except SystemExit as e:
                code = e.code
        assert code == 2


def test_an_older_database_without_the_new_tables_still_gives_a_digest():
    with tmp_cwd() as tmp:
        with sqlite3.connect(tmp / "state.db") as conn:
            conn.executescript("""
                CREATE TABLE jobs (id TEXT PRIMARY KEY, title TEXT, company TEXT, apply_url TEXT, score REAL);
                CREATE TABLE applications (job_id TEXT, status TEXT, error_code TEXT, error_message TEXT, started_at TEXT, finished_at TEXT, submitted_at TEXT);
                INSERT INTO jobs VALUES ('x', 'Dev', 'Old', 'https://old.example/1', 0.7);
                INSERT INTO applications VALUES ('x', 'submitted', NULL, NULL, '2026-12-02T12:00:00+00:00', '2026-12-02T12:00:00+00:00', '2026-12-02T12:00:00+00:00');
            """)
        d = _build(tmp)
        assert d["submitted"]["count"] == 1 and d["pipeline"]["events"] == [] and d["actions"] == []
        assert digest.format_text(d)


def test_terminal_control_characters_from_postings_are_removed():
    with tmp_cwd() as tmp:
        store = project(tmp)
        run_id = store.start_run("stage3", "h")
        _job(store, run_id, "evil", "Dev\x1b]0;pwned\x07\x1b[2J", "Bad\x9bCo", 0.5, "Low priority: x")
        _app(store, run_id, "evil", "submitted", at(hours=1))
        store.conn.commit()
        store.close()
        text = digest.format_text(_build(tmp))
        assert "\x1b" not in text and "\x07" not in text and "\x9b" not in text
        assert "Dev]0;pwned[2J @ BadCo" in text


def test_a_real_database_error_is_not_reported_as_an_empty_digest():
    class Broken:
        row_factory = None

        def execute(self, *_a, **_k):
            raise sqlite3.OperationalError("database is locked")

    try:
        digest.build(Broken(), now=NOW)
        raise AssertionError("a locked database must not read as 'nothing happened'")
    except sqlite3.OperationalError as e:
        assert "locked" in str(e)


def test_a_project_path_with_odd_characters_opens():
    with tmp_cwd() as tmp:
        odd = tmp / "my #1 search 100%"                                                   # '?' cannot be in a Windows folder name
        odd.mkdir()
        StateStore(odd / "state.db").close()
        conn = digest.open_read_only(odd / "state.db")
        try:
            assert digest.build(conn, now=NOW)["submitted"]["count"] == 0
        finally:
            conn.close()


# ---- shown to you -----------------------------------------------------------------------------------------------------


def test_pending_shows_a_one_line_summary():
    with tmp_cwd() as tmp:
        project(tmp).close()
        seeded(tmp)
        line = digest.summary_line(_build(tmp))
        assert line == "last 24 hours: 2 submitted · 6 blocked or skipped · 1 update after applying   (python digest.py)"
        snap = data.snapshot(tmp, now=NOW, with_ollama=False)
        text = pending.render(snap, data.parked_for_you(tmp), color=False, width=140, now=NOW, digest_line=line)
        assert line in text


def test_the_web_digest_endpoint():
    from gui.service import ActionError
    from tests.test_p11_gui import project as gui_project

    with gui_project() as desk:
        d = desk.digest("7")
        assert d["days"] == 7 and {"submitted", "blocked", "pipeline", "actions", "text"} <= set(d)
        for bad in ("0", "-1", "abc", "400", None):
            try:
                desk.digest(bad)
                raise AssertionError(f"{bad!r} should be refused")
            except ActionError:
                pass
