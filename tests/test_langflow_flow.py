"""The Langflow flow: every step of a daemon cycle and every tool around it, each node calling the same code the daemon calls.

Offline, in a scratch project folder (never the real profile or database). The nodes that open the bot's browser must refuse while the
daemon holds its lock; the applier must stay a dry run unless switched off; the flow file must match the components.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

import langflow_components as lc
from state import ApplicationTransaction, StateStore
from tests.test_p0_safety import tmp_cwd

PROFILE = {"name": "Alex Doe", "email": "alex@example.com", "skills": ["Python", "SQL"], "min_salary": 50000}
FLOW = Path(__file__).resolve().parent.parent / "auto_applier_flow.json"


@pytest.fixture
def project(monkeypatch):
    monkeypatch.delenv("AUTO_APPLIER_HOME", raising=False)
    with tmp_cwd() as tmp:
        (tmp / "profile.json").write_text(json.dumps(PROFILE), encoding="utf-8")
        (tmp / "config.yaml").write_text("stage3: {in_progress_stale_minutes: 10}\nstage1: {target_urls: []}\n", encoding="utf-8")
        yield tmp


def _db(tmp: Path) -> StateStore:
    return StateStore(tmp / "state.db")


def _job(store, run_id, jid, url="https://boards.greenhouse.io/acme/jobs/1"):
    store.conn.execute(
        "INSERT INTO jobs(id, run_id, title, company, company_norm, apply_url, apply_url_canon, source, score, created_at, updated_at)"
        " VALUES (?, ?, 'Backend Dev', 'Acme', 'acme', ?, ?, 's', 0.5, 't', 't')", (jid, run_id, url, url))
    store.conn.commit()


def _daemon_elsewhere(tmp: Path) -> None:
    store = _db(tmp)
    assert store.acquire_lock(pid=999_999_999, host="another-host")                      # a daemon holds the lock
    store.close()


# ---- the flow file ---------------------------------------------------------------------------------------------------------------


def test_the_flow_file_has_every_component_wired_in_cycle_order():
    flow = json.loads(FLOW.read_text(encoding="utf-8"))
    ids = {n["id"] for n in flow["data"]["nodes"]}
    assert ids == {node_id for _, node_id, _, _ in lc.LAYOUT} and len(ids) == len(lc.COMPONENTS) == 14
    edges = {(e["source"], e["target"]) for e in flow["data"]["edges"]}
    assert ("JobDiscovery_1", "JobFilter_1") in edges and ("JobFilter_1", "AutoApplier_1") in edges
    assert ("Recovery_1", "AutoApplier_1") in edges and ("AutoApplier_1", "SecondLook_1") in edges
    fresh = lc.generate_flow_json(output_path="")                                          # the committed file is the generated one
    assert [n["id"] for n in fresh["data"]["nodes"]] == [n["id"] for n in flow["data"]["nodes"]]
    applier = next(n for n in flow["data"]["nodes"] if n["id"] == "AutoApplier_1")
    assert applier["data"]["node"]["template"]["dry_run"]["value"] is True                 # a dry run unless you switch it off


# ---- profile, facts, recovery ----------------------------------------------------------------------------------------------------


def test_profile_and_fact_sheet(project):
    assert lc.CandidateProfileComponent().build()["name"] == "Alex Doe"
    (project / "facts.yaml").write_text("contact:\n  email: alex@example.com\nwork_authorization:\n  needs_sponsorship: false\n", encoding="utf-8")
    store = _db(project)
    store.add_pending_questions("j1", [{"label": "How many years of Go experience?"}])
    store.close()
    sheet = lc.FactSheetComponent().build()
    assert sheet["sections"] == ["contact", "work_authorization"] and sheet["open_questions"] == ["How many years of Go experience?"]


def test_interrupted_applications_are_shown_and_resolved_only_when_asked(project):
    store = _db(project)
    run_id = store.start_run("stage3", "h")
    _job(store, run_id, "j1")
    tx = ApplicationTransaction(store, "j1", run_id, "autonomous")
    tx.mark("in_progress")
    tx.record_target("https://boards.greenhouse.io/acme/jobs/1")
    store.conn.execute("UPDATE applications SET started_at = ?", ((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),))
    store.conn.commit()
    store.close()
    shown = lc.InterruptedApplicationsComponent().build()
    assert [r["job_id"] for r in shown["interrupted"]] == ["j1"] and shown["resolved"] is None
    store = _db(project)
    assert store.conn.execute("SELECT status FROM applications").fetchone()[0] == "in_progress"         # only shown
    store.close()
    done = lc.InterruptedApplicationsComponent().build(resolve_now=True)
    assert done["resolved"] == {"unconfirmed": 0, "requeued": 1, "parked": 0}


# ---- discover, filter, apply -----------------------------------------------------------------------------------------------------


def test_discovery_reads_configured_boards_and_refuses_the_browser_while_the_daemon_runs(project):
    (project / "config.yaml").write_text("stage1:\n  target_urls: ['https://boards.greenhouse.io/acme', 'https://jobs.example.com/careers']\n",
                                         encoding="utf-8")
    _daemon_elsewhere(project)
    posting = {"id": "1", "title": "Backend Dev", "company": "Acme", "apply_url": "https://boards.greenhouse.io/acme/jobs/1"}
    with patch("scraper.fetch_greenhouse_jobs", return_value=[posting]) as api, \
            patch("scraper.fetch_browser_jobs", side_effect=AssertionError("the browser must not open")):
        out = lc.JobDiscoveryComponent().discover().data
    assert api.call_args[0][0] == "acme" and out["count"] == 1
    assert next(s for s in out["sources"] if "example.com" in s["target"])["error"].startswith("The daemon is running")


def test_the_filter_ranks_with_a_reason_for_each_job(project):
    desc = "Python SQL " + "filler " * 60
    raw = [{"id": "a", "title": "Software Engineer", "company": "Acme", "apply_url": "https://a.example/1", "source": "t", "description": desc},
           {"id": "b", "title": "Software Engineer", "company": "Low", "apply_url": "https://b.example/1", "source": "t", "salary_max": 1000}]
    node = lc.JobFilterComponent()
    node.jobs_data, node.profile_data = {"jobs": raw}, PROFILE
    out = node.filter_jobs().data
    assert [j["id"] for j in out["jobs"]] == ["a"] and out["top"][0]["why"].split(" priority:")[0] in {"High", "Medium", "Low"}
    assert out["diagnostics"]["removed_salary"] == 1


def test_the_applier_is_a_dry_run_by_default_and_refuses_while_the_daemon_runs(project):
    jobs = [{"id": "j1", "title": "Dev", "company": "Acme", "apply_url": "https://boards.greenhouse.io/acme/jobs/1"}]
    seen = {}

    def fake_stage3(jobs, profile, state=None, run_id=None, config=None, **_k):
        seen.update(mode=config["stage3"]["mode"], profile_mode=profile["mode"], outreach=config["outreach"]["enabled"], n=len(jobs))

    with patch("stage3_apply.run.stage3_run", fake_stage3):
        out = lc.AutoApplierComponent().build(jobs)
    assert out["status"] == "done" and seen == {"mode": "dry_run", "profile_mode": "dry_run", "outreach": False, "n": 1}
    assert out["outcomes"][0]["status"] == "not attempted"
    store = _db(project)
    assert store.conn.execute("SELECT COUNT(*) FROM daemon_lock").fetchone()[0] == 0          # the lock is given back
    store.close()

    _daemon_elsewhere(project)
    with patch("stage3_apply.run.stage3_run", side_effect=AssertionError("must not run beside the daemon")):
        refused = lc.AutoApplierComponent().build(jobs, dry_run=False)
    assert refused["status"] == "refused" and refused["reason"].startswith("The daemon is running")


# ---- after applying ---------------------------------------------------------------------------------------------------------------


def test_second_look_waiting_needs_you_outreach_tracker_digest_paths_and_metrics(project):
    store = _db(project)
    run_id = store.start_run("stage3", "h")
    for jid in ("s1", "u1", "w1"):
        _job(store, run_id, jid, f"https://boards.greenhouse.io/acme/jobs/{jid}")
    ApplicationTransaction(store, "s1", run_id, "autonomous").mark("submitted")
    ApplicationTransaction(store, "u1", run_id, "autonomous").mark("unconfirmed", error="no confirmation")
    tx = ApplicationTransaction(store, "w1", run_id, "autonomous")
    tx.mark("skipped", error="Login required")
    tx.record_login_url("https://boards.greenhouse.io/login")
    store.conn.execute("INSERT INTO outreach_queue(job_id, company, job_title, recruiter_name, recruiter_url, drafted_text, message_text, created_at)"
                       " VALUES ('s1', 'Acme', 'Dev', 'Sam', 'https://www.linkedin.com/in/sam', 'hi', 'hi there', 't')")
    store.conn.execute("INSERT INTO site_paths(signature, steps, success_count, drift_count, last_verified_at, updated_at)"
                       " VALUES ('greenhouse|acme', '[{\"do\": \"fill\"}]', 2, 1, 't', 't')")
    store.conn.commit()
    store.close()

    assert [r["job_id"] for r in lc.SecondLookComponent().build()["unconfirmed"]] == ["u1"]
    waiting = lc.WaitingForLoginComponent().build()["jobs"]
    assert waiting[0]["continue"] == "python daemon.py --resume-login w1"
    kinds = {a["kind"] for a in lc.NeedsYouComponent().build()["actions"]}
    assert {"login", "outreach"} <= kinds
    assert lc.OutreachQueueComponent().build()["drafts"][0]["message"] == "hi there"

    tracked = lc.ApplicationTrackerComponent().build(job_id="s1", stage="interview", note="Friday 10am")
    assert tracked["changed"] == "s1: submitted -> interview" and tracked["counts"]["interview"] == 1
    assert lc.ApplicationTrackerComponent().build(job_id="u1", stage="offer")["changed"].startswith("Not changed")

    digest = lc.DailyDigestComponent().build(days=7)
    assert digest["text"].startswith("DIGEST · last 7 days") and digest["submitted"]["count"] == 1
    assert lc.ReusablePathsComponent().build()["paths"] == [
        {"site": "greenhouse|acme", "steps": 1, "confirmed": 2, "drift": 1, "last_confirmed": "t"}]
    metrics = lc.StateMonitorComponent().build()
    assert (metrics["submitted"], metrics["unconfirmed"], metrics["skipped"]) == (1, 1, 1)
    assert metrics["after_you_applied"]["interview"] == 1 and metrics["outreach_by_state"] == {"awaiting": 1}


def test_second_look_run_now_refuses_while_the_daemon_runs(project):
    _daemon_elsewhere(project)
    with patch("reverify.run", side_effect=AssertionError("must not open the browser beside the daemon")):
        out = lc.SecondLookComponent().build(run_now=True)
    assert out["ran"]["refused"].startswith("The daemon is running")
