"""Langflow components for the auto-applier: the whole daemon cycle, step by step, plus every tool around it.

    python run_langflow.py run --port 7860        then import auto_applier_flow.json (regenerate it: python langflow_components.py)

The flow mirrors one daemon cycle and the tools you use between cycles:

  Profile ............ Candidate Profile, Fact Sheet & Answers
  0  recover ......... Interrupted Applications (crash recovery: unconfirmed after a submit click, retried if nothing was clicked)
  1  discover ........ Job Discovery (your configured boards, or one board)
  2  filter & rank ... Filter & Priority Ranker (salary, location, exclusions, scams; composite priority with its reason; drop log)
  3  apply ........... Auto Applier (fit gate, answers from your facts, bounded agent, saved paths, probation, the submit gate)
  4  second look ..... Second Look (unconfirmed applications re-checked on sites that remember them)
  after .............. Waiting for Login, Needs You, Recruiter Outreach Queue, After You Applied (tracker), Daily Digest,
                       Reusable Paths, Application Metrics

Every node calls the same code the daemon and the command-line tools call, with your config (config.yaml + config.local.yaml), so
dry run, probation, the fit gate, the agent's limits and the attempt limit all apply. The Auto Applier defaults to dry run. Nodes that
open the bot's browser take the daemon lock first and refuse while the daemon runs (one browser profile, one user at a time). Nothing
here sends a recruiter message or decides a fit dispute: those stay your decisions (gui.bat or the commands each node names).
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

# Ensure the Python 3.14 dataclass patch is applied if running directly
import run_langflow

run_langflow._apply_python314_dataclass_patch()

try:
    from langflow.custom import Component
    from langflow.io import BoolInput, DataInput, DropdownInput, IntInput, Output, StrInput
    from langflow.schema import Data
except ImportError:                                            # minimal stand-ins so the module imports without Langflow
    class Component:  # type: ignore[no-redef]
        display_name = ""
        description = ""
        name = ""
        inputs = []
        outputs = []

    class _Field:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    Output = StrInput = BoolInput = DataInput = DropdownInput = IntInput = _Field  # type: ignore[misc,assignment]

    class Data:  # type: ignore[no-redef]
        def __init__(self, data=None):
            self.data = data or {}

from flow_helpers import (
    DAEMON_RUNNING,
    browser_lock,
    jobs_of,
    open_store,
    outcomes,
    payload,
    profile_of,
    project_config,
    project_root,
    state_db_path,
)

# Prepended to each component's source in the flow file: Langflow compiles every node on its own, in a sandbox.
COMMON_HEADER = """from __future__ import annotations
import copy
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

# The project's modules must be importable inside Langflow: start it from the project folder or set AUTO_APPLIER_HOME.
for _p in [Path.cwd(), Path(os.environ.get("AUTO_APPLIER_HOME", "."))]:
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from langflow.custom import Component
from langflow.io import BoolInput, DataInput, DropdownInput, IntInput, Output, StrInput
from langflow.schema import Data

from flow_helpers import DAEMON_RUNNING, browser_lock, jobs_of, open_store, outcomes, payload, profile_of, project_config, project_root, state_db_path

"""

import copy  # noqa: E402  (also in COMMON_HEADER: the components below use these names)
from dataclasses import asdict  # noqa: E402


def _run(component: Any, method: str, **inputs: Any) -> Any:
    """Call a component outside Langflow (tests, scripts): set its inputs, run one output, return the plain data."""
    for key, value in inputs.items():
        setattr(component, key, value)
    return payload(getattr(component, method)())


# =============================================================================================================== profile

class CandidateProfileComponent(Component):
    """profile.json: name, contact, skills, salary floor, mode. Generated from your résumés (me/) when missing."""

    display_name = "Candidate Profile"
    description = "Loads profile.json (generated from your résumés in me/ when missing or when Reload is on)."
    name = "CandidateProfileComponent"
    icon = "User"

    inputs = [BoolInput(name="reload_from_resume", display_name="Reload from Resume", value=False)]
    outputs = [Output(name="profile", display_name="Profile Data", method="build_profile")]

    def build_profile(self) -> Data:
        path = project_root() / "profile.json"
        if getattr(self, "reload_from_resume", False) or not path.is_file():
            from profile_gen import parse_resume_to_profile

            prof = parse_resume_to_profile()
            path.write_text(json.dumps(prof, indent=2), encoding="utf-8")
        else:
            prof = json.loads(path.read_text(encoding="utf-8"))
        return Data(data=prof)

    def build(self, reload_from_resume: bool = False) -> dict[str, Any]:
        self.reload_from_resume = reload_from_resume
        return payload(self.build_profile())


ProfileComponent = CandidateProfileComponent                  # older name


class FactSheetComponent(Component):
    """What the bot may say about you: facts.yaml, the answers you saved, and the questions waiting for an answer."""

    display_name = "Fact Sheet & Answers"
    description = "facts.yaml (the only source of answers), your saved answers, and the form questions still waiting for you."
    name = "FactSheetComponent"
    icon = "BookOpen"

    inputs = []
    outputs = [Output(name="fact_sheet", display_name="Fact Sheet", method="fact_sheet")]

    def fact_sheet(self) -> Data:
        from facts import load_facts

        cfg = project_config()
        facts_path = project_root() / str((cfg.get("paths") or {}).get("facts", "facts.yaml"))
        try:
            facts = load_facts(facts_path) if facts_path.is_file() else {}
        except Exception as e:                                      # a broken facts.yaml is reported, not raised
            facts = {"_error": f"{type(e).__name__}: {e}"}
        with open_store(cfg) as store:
            answers = store.list_answers()
            pending = store.list_pending()
        questions = sorted({str(p.get("question_text") or "") for p in pending if p.get("question_text")})
        return Data(data={
            "facts_file": str(facts_path), "sections": sorted(k for k in facts if not str(k).startswith("_")),
            "error": facts.get("_error", ""), "saved_answers": len(answers), "open_questions": questions[:30],
            "commands": ["python answers.py pending", 'python answers.py set "<question>" "<answer>" --requeue'],
        })

    def build(self) -> dict[str, Any]:
        return _run(self, "fact_sheet")


# =============================================================================================================== 0 recover

class InterruptedApplicationsComponent(Component):
    """Step 0 of a cycle: applications a crash or a killed process left half-done."""

    display_name = "Interrupted Applications"
    description = ("Crash recovery (step 0 of every cycle). After a submit click: unconfirmed, never resent. Nothing clicked forward: "
                   "tried again. Anything else: parked for you. Shows them; 'Resolve now' applies those rules.")
    name = "InterruptedApplicationsComponent"
    icon = "LifeBuoy"

    inputs = [BoolInput(name="resolve_now", display_name="Resolve Now", value=False)]
    outputs = [Output(name="report", display_name="Recovery Report", method="recover")]

    def recover(self) -> Data:
        cfg = project_config()
        minutes = int((cfg.get("stage3") or {}).get("in_progress_stale_minutes", 10))
        with open_store(cfg) as store:
            rows = store.conn.execute(
                "SELECT a.job_id, a.started_at, a.checkpoint_step, a.clicked_submit_at IS NOT NULL AS clicked, j.title, j.company "
                "FROM applications a LEFT JOIN jobs j ON j.id = a.job_id "
                "WHERE a.status = 'in_progress' AND datetime(a.started_at) < datetime('now', ?)", (f"-{minutes} minutes",)).fetchall()
            stale = [dict(r) for r in rows]
            resolved = store.recover_interrupted(minutes) if getattr(self, "resolve_now", False) else None
        return Data(data={"stale_minutes": minutes, "interrupted": stale, "resolved": resolved})

    def build(self, resolve_now: bool = False) -> dict[str, Any]:
        return _run(self, "recover", resolve_now=resolve_now)


# =============================================================================================================== 1 discover

class JobDiscoveryComponent(Component):
    """Step 1: postings from your configured boards (stage1.target_urls), or from one board."""

    display_name = "Job Discovery"
    description = ("Step 1. Reads your configured boards (stage1.target_urls) like the daemon, or one board. Greenhouse/Lever use their "
                   "public APIs; other boards open the bot's browser (refused while the daemon runs).")
    name = "JobDiscoveryComponent"
    icon = "Globe"

    inputs = [
        DropdownInput(name="source", display_name="Source", options=["configured boards", "greenhouse", "lever", "browser"],
                      value="configured boards"),
        StrInput(name="board", display_name="Board (token or URL)", value="",
                 info="Only for a single board: a Greenhouse/Lever company token, or a job-board URL."),
    ]
    outputs = [Output(name="jobs", display_name="Discovered Jobs", method="discover")]

    def discover(self) -> Data:
        from daemon import parse_ats_target
        from scraper import fetch_browser_jobs, fetch_greenhouse_jobs, fetch_lever_jobs

        cfg = project_config()
        source = (getattr(self, "source", None) or "configured boards").lower()
        board = str(getattr(self, "board", "") or "").strip()
        if source == "configured boards":
            targets = [("auto", str(t)) for t in (cfg.get("stage1") or {}).get("target_urls", [])]
        else:
            targets = [(source, board)] if board else []
        api, browser = [], []
        for kind, target in targets:
            ats = parse_ats_target(target) if kind == "auto" else ((kind, target) if kind in ("greenhouse", "lever") else None)
            (api if ats else browser).append((target, ats))

        jobs: list[dict[str, Any]] = []
        sources: list[dict[str, Any]] = []
        for target, (kind, token) in api:
            try:
                found = fetch_greenhouse_jobs(token) if kind == "greenhouse" else fetch_lever_jobs(token)
                jobs.extend(found)
                sources.append({"target": target, "count": len(found)})
            except Exception as e:
                sources.append({"target": target, "error": f"{type(e).__name__}: {e}"[:200]})
        if browser:
            with browser_lock(cfg) as held:
                for target, _ in browser:
                    if not held:
                        sources.append({"target": target, "error": DAEMON_RUNNING})
                        continue
                    b = cfg.get("browser") or {}
                    try:
                        found = fetch_browser_jobs(target, user_data_dir=b.get("user_data_dir", "./.browser_profile"),
                                                   browser_type=b.get("type", "firefox"))
                        jobs.extend(found)
                        sources.append({"target": target, "count": len(found)})
                    except Exception as e:
                        sources.append({"target": target, "error": f"{type(e).__name__}: {e}"[:200]})
        return Data(data={"jobs": jobs, "count": len(jobs), "sources": sources})

    def build(self, source: str = "configured boards", board: str = "") -> list[dict[str, Any]]:
        return _run(self, "discover", source=source, board=board).get("jobs", [])


JobScraperComponent = JobDiscoveryComponent                    # older name


# =============================================================================================================== 2 filter & rank

class JobFilterComponent(Component):
    """Step 2: the daemon's filter and ranking, with your config."""

    display_name = "Filter & Priority Ranker"
    description = ("Step 2. Drops what you cannot or would not take (salary floor, location, exclusions, scams, weak matches), logs "
                   "why, and orders the rest by composite priority (skills, location/work mode, salary) with a plain reason for each.")
    name = "JobFilterComponent"
    icon = "Filter"

    inputs = [
        DataInput(name="jobs_data", display_name="Discovered Jobs"),
        DataInput(name="profile_data", display_name="Candidate Profile"),
    ]
    outputs = [Output(name="filtered_jobs", display_name="Ranked Jobs", method="filter_jobs")]

    def filter_jobs(self) -> Data:
        from stage2_filter.rank import stage2_run

        cfg = project_config()
        jobs, prof = jobs_of(getattr(self, "jobs_data", None)), profile_of(getattr(self, "profile_data", None))
        with open_store(cfg) as store:
            run_id = store.start_run("stage2", "langflow", None)
            ranked, diag = stage2_run(jobs, prof, state=store, run_id=run_id, config=cfg)
            store.finish_run(run_id, "completed")
        top = [{"title": j.get("title"), "company": j.get("company"), "priority": j.get("priority"),
                "why": j.get("rank_explanation")} for j in ranked[:10]]
        return Data(data={"jobs": ranked, "count": len(ranked), "top": top, "diagnostics": asdict(diag)})

    def build(self, jobs: list[dict[str, Any]], profile: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        return _run(self, "filter_jobs", jobs_data={"jobs": jobs}, profile_data=profile or None).get("jobs", [])


# =============================================================================================================== 3 apply

class AutoApplierComponent(Component):
    """Step 3: the daemon's stage 3 on the ranked jobs, with every gate it has."""

    display_name = "Auto Applier"
    description = ("Step 3 (dry run by default). Per job: fit gate, answers only from your facts, the bounded agent (step/retry/time "
                   "limits) or a saved path, probation for new sites, then the submit gate. Returns each job's outcome, reason and "
                   "screenshot. Refused while the daemon runs (it owns the browser).")
    name = "AutoApplierComponent"
    icon = "Play"

    inputs = [
        DataInput(name="filtered_jobs_data", display_name="Ranked Jobs"),
        DataInput(name="profile_data", display_name="Candidate Profile"),
        DataInput(name="after_recovery", display_name="Run After (recovery)", required=False,
                  info="Optional: connect Interrupted Applications so it runs first."),
        BoolInput(name="dry_run", display_name="Dry Run (nothing is submitted)", value=True),
        BoolInput(name="enable_outreach", display_name="Recruiter Outreach (drafts wait for your OK)", value=False),
        IntInput(name="max_jobs", display_name="Max Jobs (0 = all)", value=0),
        DropdownInput(name="browser", display_name="Browser Engine", options=["from config", "firefox", "chromium"], value="from config"),
    ]
    outputs = [Output(name="application_results", display_name="Application Results", method="run_apply")]

    def run_apply(self) -> Data:
        from stage3_apply.run import stage3_run

        cfg = copy.deepcopy(project_config())
        jobs, prof = jobs_of(getattr(self, "filtered_jobs_data", None)), profile_of(getattr(self, "profile_data", None))
        limit = int(getattr(self, "max_jobs", 0) or 0)
        if limit > 0:
            jobs = jobs[:limit]
        dry = bool(getattr(self, "dry_run", True))
        if dry:
            cfg.setdefault("stage3", {})["mode"] = "dry_run"           # authoritative for stage 3, whatever the profile says
            prof = {**prof, "mode": "dry_run"}
        if not getattr(self, "enable_outreach", False):
            cfg.setdefault("outreach", {})["enabled"] = False
        engine = str(getattr(self, "browser", "from config") or "from config")
        if engine != "from config":
            cfg.setdefault("browser", {})["type"] = engine
        if not jobs:
            return Data(data={"status": "nothing to do", "processed": 0, "outcomes": []})
        with browser_lock(cfg) as held:
            if not held:
                return Data(data={"status": "refused", "reason": DAEMON_RUNNING, "processed": 0, "outcomes": []})
            with open_store(cfg) as store:
                run_id = store.start_run("stage3", "langflow", None)
                try:
                    stage3_run(jobs, prof, state=store, run_id=run_id, config=cfg, interactive=False)   # a node cannot ask "Submit?"
                    store.finish_run(run_id, "completed")
                except Exception as e:
                    store.finish_run(run_id, "failed", error=str(e)[:300])
                    raise
                results = outcomes(store, [str(j.get("id")) for j in jobs if j.get("id")])
        return Data(data={"status": "done", "mode": "dry_run" if dry else (prof.get("mode") or cfg.get("stage3", {}).get("mode")),
                          "processed": len(jobs), "outcomes": results})

    def build(self, jobs: list[dict[str, Any]], dry_run: bool = True) -> dict[str, Any]:
        return _run(self, "run_apply", filtered_jobs_data={"jobs": jobs}, dry_run=dry_run)


# =============================================================================================================== 4 second look

class SecondLookComponent(Component):
    """Step 4: applications sent but never confirmed, looked at again where the site remembers them."""

    display_name = "Second Look"
    description = ("Step 4 (reverify). Unconfirmed applications are never resent; on sites that remember applications (LinkedIn "
                   "shows 'Applied') the posting is read again and the application upgraded to submitted. 'Run now' opens the browser "
                   "(refused while the daemon runs).")
    name = "SecondLookComponent"
    icon = "ScanSearch"

    inputs = [
        DataInput(name="after", display_name="Run After (apply)", required=False),
        BoolInput(name="run_now", display_name="Run Now", value=False),
    ]
    outputs = [Output(name="report", display_name="Second-Look Report", method="second_look")]

    def second_look(self) -> Data:
        import reverify

        cfg = project_config()
        ran = None
        if getattr(self, "run_now", False):
            with browser_lock(cfg) as held:
                if held:
                    with open_store(cfg) as store:
                        ran = asdict(reverify.run(store, cfg))
                else:
                    ran = {"refused": DAEMON_RUNNING}
        with open_store(cfg) as store:
            rows = store.unconfirmed_with_checks()
        waiting = [{"job_id": r.get("job_id"), "title": r.get("title"), "company": r.get("company"), "looks_without_proof": r.get("misses", 0)}
                   for r in rows]
        return Data(data={"unconfirmed": waiting, "count": len(waiting), "ran": ran, "command": "python reverify.py status"})

    def build(self, run_now: bool = False) -> dict[str, Any]:
        return _run(self, "second_look", run_now=run_now)


# =============================================================================================================== what needs you

class WaitingForLoginComponent(Component):
    """Jobs parked at a sign-in wall, with the command that signs in and continues each one."""

    display_name = "Waiting for Login"
    description = "Jobs parked at a sign-in wall. Continue one: python daemon.py --resume-login <job_id>, or 'Sign in and continue' in gui.bat."
    name = "WaitingForLoginComponent"
    icon = "LogIn"

    inputs = []
    outputs = [Output(name="waiting", display_name="Waiting Jobs", method="waiting")]

    def waiting(self) -> Data:
        import resume_login

        with open_store() as store:
            rows = resume_login.waiting(store)
        return Data(data={"count": len(rows), "jobs": [
            {"job_id": r["job_id"], "title": r.get("title"), "company": r.get("company"), "sign_in_page": r.get("login_url") or "",
             "continue": f"python daemon.py --resume-login {r['job_id']}"} for r in rows]})

    def build(self) -> dict[str, Any]:
        return _run(self, "waiting")


class NeedsYouComponent(Component):
    """Everything only you can do right now, each with the exact command or page."""

    display_name = "Needs You"
    description = "Open questions, login walls, fit disagreements, outreach drafts, jobs to apply for by hand or check, probation sites."
    name = "NeedsYouComponent"
    icon = "BellRing"

    inputs = [DataInput(name="after", display_name="Run After (apply)", required=False)]
    outputs = [Output(name="actions", display_name="Actions", method="actions")]

    def actions(self) -> Data:
        import digest

        db = state_db_path()
        if not db.is_file():
            return Data(data={"actions": [], "note": "No state.db yet: the daemon has never run here."})
        conn = digest.open_read_only(db)
        try:
            found = digest.build(conn)["actions"]
        finally:
            conn.close()
        return Data(data={"actions": found, "count": sum(a["count"] for a in found)})

    def build(self) -> dict[str, Any]:
        return _run(self, "actions")


class OutreachQueueComponent(Component):
    """Recruiter messages drafted after confirmed applications, waiting for your OK (nothing is sent without it)."""

    display_name = "Recruiter Outreach Queue"
    description = "Drafted recruiter messages awaiting your OK. Approve or reject: python outreach_queue.py approve|reject <id>, or gui.bat."
    name = "OutreachQueueComponent"
    icon = "Mail"

    inputs = []
    outputs = [Output(name="drafts", display_name="Drafts", method="drafts")]

    def drafts(self) -> Data:
        with open_store() as store:
            rows = store.outreach_queue_rows("awaiting")
        return Data(data={"count": len(rows), "drafts": [
            {"id": r["id"], "recruiter": r.get("recruiter_name"), "company": r.get("company"), "job": r.get("job_title"),
             "message": str(r.get("message_text") or "")[:400]} for r in rows],
            "commands": ["python outreach_queue.py list", "python outreach_queue.py approve <id>", "python outreach_queue.py reject <id>"]})

    def build(self) -> dict[str, Any]:
        return _run(self, "drafts")


# =============================================================================================================== after you applied

class ApplicationTrackerComponent(Component):
    """After a confirmed application: replied, interview, rejected, offer — each move and note kept with its date."""

    display_name = "After You Applied"
    description = ("The tracker (python tracker.py). Shows how many applications stand at each stage; give a job id with a stage "
                   "and/or a note to record what happened.")
    name = "ApplicationTrackerComponent"
    icon = "ListChecks"

    inputs = [
        StrInput(name="job_id", display_name="Job ID (optional)", value=""),
        DropdownInput(name="stage", display_name="New Stage", options=["(no change)", "submitted", "replied", "interview", "rejected", "offer"],
                      value="(no change)"),
        StrInput(name="note", display_name="Note (optional)", value=""),
    ]
    outputs = [Output(name="pipeline", display_name="Pipeline", method="track")]

    def track(self) -> Data:
        job_id = str(getattr(self, "job_id", "") or "").strip()
        stage = str(getattr(self, "stage", "(no change)") or "(no change)")
        note = str(getattr(self, "note", "") or "").strip()
        changed = ""
        with open_store() as store:
            if job_id:
                try:
                    if stage != "(no change)":
                        changed = f"{job_id}: {store.set_lifecycle(job_id, stage, note)} -> {stage}"
                    elif note:
                        store.add_lifecycle_note(job_id, note)
                        changed = f"{job_id}: note added"
                except ValueError as e:
                    changed = f"Not changed: {e}"
            counts, recent = store.lifecycle_counts(), store.lifecycle_jobs()[:20]
        return Data(data={"changed": changed, "counts": counts, "recent": recent})

    def build(self, job_id: str = "", stage: str = "(no change)", note: str = "") -> dict[str, Any]:
        return _run(self, "track", job_id=job_id, stage=stage, note=note)


class DailyDigestComponent(Component):
    """The daily digest (python digest.py): submitted, blocked and why, after you applied, what needs you."""

    display_name = "Daily Digest"
    description = "The same report as python digest.py for the last N days: submitted (best first), blocked/skipped by reason, after you applied, what needs you."
    name = "DailyDigestComponent"
    icon = "Newspaper"

    inputs = [
        DataInput(name="after", display_name="Run After", required=False),
        IntInput(name="days", display_name="Days", value=1),
    ]
    outputs = [Output(name="digest", display_name="Digest", method="digest")]

    def digest(self) -> Data:
        import digest

        days = max(1, min(digest.MAX_DAYS, int(getattr(self, "days", 1) or 1)))
        db = state_db_path()
        if not db.is_file():
            return Data(data={"text": "No state.db yet: the daemon has never run here."})
        conn = digest.open_read_only(db)
        try:
            d = digest.build(conn, days=days)
        finally:
            conn.close()
        return Data(data={**d, "text": digest.format_text(d)})

    def build(self, days: int = 1) -> dict[str, Any]:
        return _run(self, "digest", days=days)


class ReusablePathsComponent(Component):
    """The application paths remembered per site, and how often each site changed under them."""

    display_name = "Reusable Paths"
    description = ("Step sequences that ended in a confirmed submission, per ATS and employer, replayed first next time without the "
                   "model. drift = times the site no longer matched. Never a submit or anything from the page as code.")
    name = "ReusablePathsComponent"
    icon = "Route"

    inputs = []
    outputs = [Output(name="paths", display_name="Paths", method="paths")]

    def paths(self) -> Data:
        with open_store() as store:
            rows = store.conn.execute("SELECT signature, steps, success_count, drift_count, last_verified_at FROM site_paths "
                                      "ORDER BY last_verified_at DESC").fetchall()
        return Data(data={"count": len(rows), "paths": [
            {"site": r["signature"], "steps": len(json.loads(r["steps"] or "[]")), "confirmed": r["success_count"],
             "drift": r["drift_count"], "last_confirmed": r["last_verified_at"]} for r in rows]})

    def build(self) -> dict[str, Any]:
        return _run(self, "paths")


class StateMonitorComponent(Component):
    """Counts across the whole database: jobs, application outcomes, the after-apply pipeline, outreach, recent runs."""

    display_name = "Application Metrics"
    description = "Totals from state.db: jobs, applications by outcome, the after-apply pipeline, outreach drafts, the latest runs."
    name = "StateMonitorComponent"
    icon = "Activity"

    inputs = []
    outputs = [Output(name="metrics", display_name="Metrics Data", method="get_metrics")]

    def get_metrics(self) -> Data:
        with open_store() as store:
            q = store.conn.execute
            by_status = {r[0]: r[1] for r in q("SELECT status, COUNT(*) FROM applications GROUP BY status")}
            outreach = {r[0]: r[1] for r in q("SELECT state, COUNT(*) FROM outreach_queue GROUP BY state")}
            runs = [dict(r) for r in q("SELECT id, stage, status, started_at, finished_at FROM runs ORDER BY id DESC LIMIT 5")]
            data = {
                "total_jobs": q("SELECT COUNT(*) FROM jobs").fetchone()[0],
                "submitted": by_status.get("submitted", 0), "unconfirmed": by_status.get("unconfirmed", 0),
                "needs_review": by_status.get("needs_review", 0), "failed": by_status.get("failed", 0),
                "skipped": by_status.get("skipped", 0), "applications_by_status": by_status,
                "after_you_applied": store.lifecycle_counts(), "outreach_by_state": outreach, "recent_runs": runs,
            }
        return Data(data=data)

    def build(self) -> dict[str, Any]:
        return _run(self, "get_metrics")


# =============================================================================================================== the flow file

COMPONENTS = [
    CandidateProfileComponent, FactSheetComponent, InterruptedApplicationsComponent, JobDiscoveryComponent, JobFilterComponent,
    AutoApplierComponent, SecondLookComponent, WaitingForLoginComponent, NeedsYouComponent, OutreachQueueComponent,
    ApplicationTrackerComponent, DailyDigestComponent, ReusablePathsComponent, StateMonitorComponent,
]

# (class, node id, x, y): left to right in the order of a daemon cycle, the tools in the columns after it.
LAYOUT = [
    (CandidateProfileComponent, "CandidateProfile_1", 0, 0),
    (FactSheetComponent, "FactSheet_1", 0, 420),
    (InterruptedApplicationsComponent, "Recovery_1", 400, 0),
    (JobDiscoveryComponent, "JobDiscovery_1", 400, 360),
    (JobFilterComponent, "JobFilter_1", 800, 180),
    (AutoApplierComponent, "AutoApplier_1", 1200, 180),
    (SecondLookComponent, "SecondLook_1", 1650, 0),
    (NeedsYouComponent, "NeedsYou_1", 1650, 380),
    (WaitingForLoginComponent, "WaitingForLogin_1", 1650, 700),
    (DailyDigestComponent, "DailyDigest_1", 2050, 0),
    (ApplicationTrackerComponent, "Tracker_1", 2050, 380),
    (OutreachQueueComponent, "Outreach_1", 2050, 760),
    (ReusablePathsComponent, "ReusablePaths_1", 2450, 0),
    (StateMonitorComponent, "StateMonitor_1", 2450, 380),
]

# (source node, its output, target node, its input): the order of one cycle.
WIRES = [
    ("JobDiscovery_1", "jobs", "JobFilter_1", "jobs_data"),
    ("CandidateProfile_1", "profile", "JobFilter_1", "profile_data"),
    ("JobFilter_1", "filtered_jobs", "AutoApplier_1", "filtered_jobs_data"),
    ("CandidateProfile_1", "profile", "AutoApplier_1", "profile_data"),
    ("Recovery_1", "report", "AutoApplier_1", "after_recovery"),
    ("AutoApplier_1", "application_results", "SecondLook_1", "after"),
    ("AutoApplier_1", "application_results", "NeedsYou_1", "after"),
    ("SecondLook_1", "report", "DailyDigest_1", "after"),
]


def _make_node(cls: type, node_id: str, pos_x: int, pos_y: int) -> dict[str, Any]:
    comp = cls()
    comp._id = node_id
    comp._code = COMMON_HEADER + inspect.getsource(cls)
    fn = comp.to_frontend_node()
    fn["id"] = node_id
    fn["type"] = "genericNode"
    fn["position"] = {"x": pos_x, "y": pos_y}
    node = fn["data"]["node"]
    fn["data"]["id"] = node_id
    fn["data"]["display_name"] = node["display_name"] = cls.display_name
    fn["data"]["description"] = node["description"] = cls.description
    node["icon"] = getattr(cls, "icon", "Component")
    node["field_order"] = [i.name for i in cls.inputs]
    return fn


def _make_edge(nodes: dict[str, dict[str, Any]], source: str, output: str, target: str, field: str) -> dict[str, Any]:
    src_node, tgt_node = nodes[source]["data"], nodes[target]["data"]
    out = next(o for o in src_node["node"]["outputs"] if o["name"] == output)
    tmpl = tgt_node["node"]["template"][field]
    src_handle = {"dataType": src_node["type"], "id": source, "name": output, "output_types": out.get("types") or ["Data"]}
    tgt_handle = {"fieldName": field, "id": target, "inputTypes": tmpl.get("input_types") or ["Data"], "type": tmpl.get("type", "other")}
    return {
        "id": f"reactflow__edge-{source}-{output}-{target}-{field}", "source": source, "target": target,
        "sourceHandle": json.dumps(src_handle), "targetHandle": json.dumps(tgt_handle),
        "data": {"sourceHandle": src_handle, "targetHandle": tgt_handle},
    }


def generate_flow_json(output_path: str = "auto_applier_flow.json") -> dict[str, Any]:
    """Write the importable Langflow flow: every step of a daemon cycle and every tool around it, wired in cycle order."""
    nodes = {node_id: _make_node(cls, node_id, x, y) for cls, node_id, x, y in LAYOUT}
    edges = [_make_edge(nodes, *wire) for wire in WIRES]
    payload_ = {
        "name": "Auto Job Applier Flow",
        "description": ("One daemon cycle, step by step (recover, discover, filter & rank, apply, second look), and the tools around it "
                        "(facts and answers, sign-in waits, what needs you, outreach queue, tracker, digest, saved paths, metrics). "
                        "Uses your config; the applier defaults to dry run; browser steps refuse while the daemon runs."),
        "data": {"nodes": list(nodes.values()), "edges": edges, "viewport": {"x": 0, "y": 0, "zoom": 0.55}},
    }
    if output_path:
        out_file = Path(output_path)
        out_file.write_text(json.dumps(payload_, indent=2), encoding="utf-8")
        print(f"[Langflow] Wrote {len(nodes)} nodes and {len(edges)} connections to {out_file.resolve()}")
    return payload_


if __name__ == "__main__":
    generate_flow_json()
