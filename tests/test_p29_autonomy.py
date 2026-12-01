"""Running with less help: procedures loaded on events, walls only the candidate can pass, sign-in recovery, outreach after a second look,
and trust a site earned being taken back when it keeps failing.

Everything is fictional and offline (a fake application site in a real headless browser where one is needed; no model, no network).
"""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import agent_skills
import auth_recovery
import reverify
from agent import AgentStop
from page_state import build_snapshot
from stage3_apply.ats_handlers import AccountRequired, LoginRequired, UnsupportedForm
from stage3_apply.ats_handlers.agent_handler import AgentHandler
from stage3_apply.run import stage3_run
from state import StateStore
from tests.test_p0_safety import PROFILE, _FakePage, app_row, cfg_for, fake_playwright, save_job, tmp_cwd
from tests.test_p3_agent import ScriptedModel, agent_env, expect, make_agent, raw_frame, skipped, snap_with


# --------------------------------------------------------------------------- skills that events load

def test_a_skill_can_name_events_and_is_found_by_them_even_without_text_patterns():
    raw = "---\nname: mine\ndescription: d\non: [external_tab, not_an_event]\n---\nDo the thing.\n"
    skill = agent_skills.parse(raw)
    assert skill is not None and skill.events == ("external_tab",) and skill.when == ()        # YAML reads a bare `on` as True: still understood
    assert agent_skills.parse("---\nname: x\nevents: after_submit\n---\nBody.\n").events == ("after_submit",)
    assert agent_skills.parse("---\nname: x\non: [nonsense]\n---\nBody.\n") is None, "neither a pattern nor a known event: not a skill"
    assert agent_skills.for_event("external_tab", [skill]) is skill and agent_skills.for_event("auth_wall", [skill]) is None
    assert agent_skills.best("anything at all", [skill]) is None, "an event skill is never matched by page text it has no pattern for"


def test_the_three_procedures_ship_with_the_project_and_load_on_their_events():
    try:
        agent_skills.load_from({"agent": {"skills": True}})
        assert agent_skills.for_event("external_tab").name == "external-ats-explorer"
        assert agent_skills.for_event("auth_wall").name == "auth-wall-recovery"
        assert agent_skills.for_event("after_submit").name == "recruiter-outreach-discovery"
        for name in ("external-ats-explorer", "auth-wall-recovery", "recruiter-outreach-discovery"):
            text = (Path(agent_skills.BUILTIN_DIR) / name / "SKILL.md").read_text(encoding="utf-8")
            assert len(text) < 1200 and "@" not in text, name                       # short enough for a small model; nothing personal
    finally:
        agent_skills.set_skills([])


def test_the_recruiter_note_is_written_with_the_after_submit_procedure_loaded():
    from outreach import RecruiterInfo, draft_note
    from tests.test_p10_evidence import Sources

    seen = []

    def chat(cfg, system, user, **kw):
        seen.append(system)
        return {"note": "", "quote": ""}

    try:
        agent_skills.load_from({"agent": {"skills": True}})
        with Sources() as src:
            draft_note({"first_name": "Alex"}, {"title": "Backend Engineer", "description": "order tracking"},
                       RecruiterInfo("Dana W", "", "https://www.linkedin.com/in/d-demo", "x"), src.cfg, chat=chat)
    finally:
        agent_skills.set_skills([])
    assert seen and "recruiter-outreach-discovery" in seen[0] and "never allows a claim" in seen[0]


# --------------------------------------------------------------------------- walls only the candidate can pass

def page(text, password=False, questions=()):
    return build_snapshot([raw_frame(text=text, password=password, url="https://jobs.example-ats.com/acme/apply")], list(questions))


def test_a_code_from_the_mailbox_and_a_new_password_are_walls_but_a_sign_in_page_stays_a_sign_in_page():
    assert page("We have sent a 6-digit verification code to your email. Enter the code we sent.").page_type == "email_code"
    assert page("Create a password. Confirm password. Password must contain 8 characters.", password=True).page_type == "account"
    assert page("Create an account to start your application.").page_type == "account"
    assert page("Sign in to apply. Don't have one? Create an account.", password=True).page_type == "login", \
        "a sign-in page that also offers an account is an expired session, not an account wall"
    assert page("Sign in to continue", password=True).page_type == "login"


def test_the_agent_stops_at_those_walls_with_the_address_and_the_handler_parks_the_job():
    agent = make_agent()
    for text, password, kind in (("We've sent you a verification code. Enter the code we sent to continue.", False, "email_code"),
                                 ("Choose a password. Confirm password.", True, "account")):
        snap = page(text, password)
        decision = agent._decide(snap, kind)
        assert (decision.kind, decision.stop_kind) == ("stop", kind) and "jobs.example-ats.com/acme/apply" in decision.why
        error = AgentHandler._exception_for(AgentStop(kind, decision.why))
        assert isinstance(error, AccountRequired) and error.kind == kind
    assert isinstance(AgentHandler._exception_for(AgentStop("login", "x")), LoginRequired)


def test_in_a_real_browser_the_walls_stop_the_agent_before_anything_is_typed_or_sent():
    with agent_env() as env:
        if skipped(env):
            return
        for path, kind in (("/jobs/new-account", "account"), ("/jobs/email-code", "email_code")):
            model = ScriptedModel()
            sc = env.fresh(model=model)
            error = expect(AccountRequired, lambda: sc.run(path))
            assert error.kind == kind and path in str(error), path
            assert [p for m, p in env.ats.hits if m == "POST"] == [] and model.menus == [], path


# --------------------------------------------------------------------------- arriving on the employer's own site

class Moving:
    """A session the agent can watch arrive somewhere else."""

    def __init__(self):
        self.url, self.settled = "https://www.linkedin.com/jobs/view/1", []

    def current_url(self):
        return self.url

    def settle(self, ms):
        self.settled.append(ms)


def test_arriving_on_another_site_waits_for_it_and_extends_the_budget_once():
    session = Moving()
    from agent import ApplyAgent

    agent = ApplyAgent(session, {}, {"title": "Backend Engineer", "company": "Acme"}, solve=lambda: None,
                       cfg={"max_steps": 30, "max_seconds": 360, "external": {"settle_ms": 1234, "extra_steps": 10, "extra_seconds": 60}})
    agent._arrived_elsewhere(snap_with(url="https://www.linkedin.com/jobs/view/1"))
    assert (agent._budget_steps, agent._external, session.settled) == (30, "", []), "still on the first site: nothing happens"
    agent._arrived_elsewhere(snap_with(url="https://jobs.ashbyhq.com/acme/1"))
    assert (agent._budget_steps, agent._budget_seconds, agent._external) == (40, 420.0, "ashby") and session.settled == [1234]
    assert any("arrived on ashby" in h for h in agent.history)
    agent._arrived_elsewhere(snap_with(url="https://acme.wd1.myworkdayjobs.com/x"))
    assert agent._budget_steps == 40 and session.settled == [1234], "the extra budget is given once per application"


def test_on_the_employers_site_an_ambiguous_page_is_decided_with_the_explorer_procedure():
    systems = []

    def choose(cfg, system, user, **kw):
        systems.append(system)
        return {"choice": len(user.split("MENU:\n", 1)[1].splitlines()), "why": "unsure"}

    agent = make_agent()
    snap = snap_with(("Let's go!", False), ("Onward!", False), text="Acme careers")
    try:
        agent_skills.load_from({"agent": {"skills": True}})
        with patch("agent.chat_json", choose):
            expect(AgentStop, lambda: agent._decide(snap, "a"))
            agent._external = "ashby"
            expect(AgentStop, lambda: agent._decide(snap, "b"))
    finally:
        agent_skills.set_skills([])
    assert "external-ats-explorer" not in systems[0], "on the first site no procedure matches this page"
    assert "external-ats-explorer" in systems[-1]


def test_in_a_real_browser_an_apply_link_to_another_host_is_followed_with_the_extra_budget():
    with agent_env() as env:
        if skipped(env):
            return
        sc = env.fresh(model=ScriptedModel(), agent_cfg={"max_steps": 30})
        sc.run("/jobs/away")
        steps = [json.loads(line) for line in (sc.tmp / "trace" / "steps.jsonl").read_text(encoding="utf-8").splitlines()]
        assert any("localhost" in s["url"] for s in steps), "the flow reached the employer's host"
        assert any("arrived on localhost" in " ".join(s["so_far"]) for s in steps)
        assert env.ats.applications == [], "preparing never submits"


# --------------------------------------------------------------------------- sign-in walls: recovery after the cycle

def walled_run(store, *sites):
    rid = store.start_run("stage3", "h", "p")
    for site in sites:
        store.log_event("WARN", "stage3", "signed_out", json.dumps({"site": site, "postings": 3}), run_id=rid)
    return rid


def test_after_a_signed_out_cycle_the_firefox_sign_ins_are_copied_once_and_nothing_else_happens_otherwise():
    with tmp_cwd() as tmp:
        store = StateStore(tmp / "s.db")
        calls = []

        def sync(target_dir):
            calls.append(Path(target_dir))
            return True

        quiet = store.start_run("stage3", "h", "p")
        assert auth_recovery.after_cycle(store, {"stage3": {"auth_recovery": {"sync_cookies": True}}}, quiet, sync=sync).sites == []
        assert calls == [], "no wall, no copy"

        rid = walled_run(store, "www.linkedin.com", "app.joinhandshake.com", "www.linkedin.com")
        cfg = {"stage3": {"auth_recovery": {"sync_cookies": True}}, "browser": {"type": "firefox", "user_data_dir": str(tmp / "bp")}}
        out = io.StringIO()
        with redirect_stdout(out):
            result = auth_recovery.after_cycle(store, cfg, rid, sync=sync)
        assert result.sites == ["www.linkedin.com", "app.joinhandshake.com"] and result.synced is True
        assert calls == [tmp / "bp" / "firefox"], "one copy per cycle, into the bot's own Firefox profile"
        assert "next cycle checks" in out.getvalue()
        logged = store.conn.execute("SELECT payload FROM events WHERE event = 'auth_recovery'").fetchone()[0]
        assert json.loads(logged)["synced"] is True
        store.close()


def test_without_the_switch_or_when_the_copy_fails_you_are_told_how_to_sign_in():
    with tmp_cwd() as tmp:
        store = StateStore(tmp / "s.db")
        rid = walled_run(store, "www.linkedin.com")

        def never(target_dir):
            raise AssertionError("copied without being asked")

        out = io.StringIO()
        with redirect_stdout(out):
            off = auth_recovery.after_cycle(store, {}, rid, sync=never)
        assert off.synced is None and "python daemon.py --login https://www.linkedin.com/login" in out.getvalue()

        def broken(target_dir):
            raise PermissionError("cookies.sqlite is locked")

        with redirect_stdout(io.StringIO()):
            failed = auth_recovery.after_cycle(store, {"stage3": {"auth_recovery": {"sync_cookies": True}}}, rid, sync=broken)
        assert failed.synced is False and "locked" in failed.note and "--login" in failed.note
        with redirect_stdout(io.StringIO()):
            chromium = auth_recovery.after_cycle(store, {"stage3": {"auth_recovery": {"sync_cookies": True}}, "browser": {"type": "chromium"}}, rid, sync=never)
        assert chromium.synced is None, "only Firefox sign-ins can be copied"
        store.close()


# --------------------------------------------------------------------------- outreach after a second look proves the application

def test_a_posting_that_now_says_you_applied_gets_the_recruiter_step_and_a_failing_step_changes_nothing():
    with tmp_cwd() as tmp:
        store = StateStore(tmp / "s.db")
        rid = store.start_run("stage3", "h", "p")
        for jid in ("u1", "u2"):
            save_job(store, rid, jid, f"https://www.linkedin.com/jobs/view/{jid}")
            with store.transaction(jid, rid, "autonomous") as tx:
                tx.mark("unconfirmed", error="no confirmation")
        jobs = store.unconfirmed_with_checks()
        assert "description" in jobs[0]
        seen = []
        looks = {"u1": reverify.Look("applied", "Applied 2 days ago"), "u2": reverify.Look("not_seen", "no sign")}
        with patch("reverify.look", side_effect=lambda s, job: looks[job["job_id"]]), redirect_stdout(io.StringIO()):
            reverify._look_at("SESSION", store, reverify.settings({}), jobs, None, None, lambda s: None,
                              lambda session, state, job: seen.append((session, job["job_id"])))
        assert seen == [("SESSION", "u1")], "only the proven application, while the browser is still on its posting"
        assert app_row(store, "u1")["status"] == "submitted"

        save_job(store, rid, "u3", "https://www.linkedin.com/jobs/view/u3")
        with store.transaction("u3", rid, "autonomous") as tx:
            tx.mark("unconfirmed", error="no confirmation")
        out = io.StringIO()
        with patch("reverify.look", return_value=reverify.Look("applied", "Applied 1 day ago")), redirect_stdout(out):
            reverify._look_at("S", store, reverify.settings({}), [j for j in store.unconfirmed_with_checks() if j["job_id"] == "u3"], None, None,
                              lambda s: None, lambda *a: (_ for _ in ()).throw(RuntimeError("page changed")))
        assert app_row(store, "u3")["status"] == "submitted" and "the recruiter step failed" in out.getvalue()
        store.close()


def test_the_hook_exists_only_when_outreach_is_on_and_runs_the_same_step_as_stage_3():
    assert reverify.outreach_hook({}, PROFILE) is None
    assert reverify.outreach_hook({"outreach": {"enabled": True, "on_unconfirmed": False}}, PROFILE) is None
    hook = reverify.outreach_hook({"outreach": {"enabled": True}}, PROFILE)
    with tmp_cwd(), patch("stage3_apply.run._handle_recruiter_outreach") as step:
        hook("SESSION", "STATE", {"job_id": "u1", "title": "Backend Engineer", "company": "Acme", "description": "d"})
    args = step.call_args[0]
    assert args[0] == "SESSION" and args[1]["id"] == "u1" and args[3] == "STATE" and args[4] == "u1" and step.call_args[1]["is_dry_run"] is False


# --------------------------------------------------------------------------- trust a site earned is taken back when it keeps failing

def test_earned_trust_goes_back_on_probation_after_failures_in_a_row_but_your_approval_never_does():
    with tmp_cwd() as tmp:
        store = StateStore(tmp / "s.db")
        store.record_site_submission("acme.com")
        assert store.site_is_trusted("acme.com")
        assert not store.record_site_failure("acme.com", 3) and not store.record_site_failure("acme.com", 3)
        store.record_site_success("acme.com")                                             # a success in between: the count starts again
        assert [store.record_site_failure("acme.com", 3) for _ in range(3)] == [False, False, True]
        assert not store.site_is_trusted("acme.com") and store.site_failure_streak("acme.com") == 0

        for n in range(3):
            store.record_clean_run("ashby", f"j{n}")
        assert store.site_is_trusted("ashby") and [store.record_site_failure("ashby", 2) for _ in range(2)] == [False, True]
        assert not store.site_is_trusted("ashby"), "trust from clean runs is taken back too"

        store.approve_site("greenhouse")
        assert not any(store.record_site_failure("greenhouse", 1) for _ in range(5)) and store.site_is_trusted("greenhouse")
        store.record_site_submission("lever.co")
        assert not any(store.record_site_failure("lever.co", 0) for _ in range(5)), "0 = never"
        store.close()


def test_stage_3_parks_an_account_wall_for_good_and_counts_plain_failures_towards_demotion():
    with tmp_cwd() as tmp:
        store = StateStore(tmp / "s.db")
        rid = store.start_run("stage3", "h", "p")
        cfg = cfg_for(tmp, "autonomous")
        cfg["agent"] = {"enabled": False, "probation": {"enabled": True, "clean_runs_to_trust": 3, "demote_after_failures": 2}}
        page = _FakePage()
        store.record_site_submission("greenhouse")
        wall = AccountRequired("agent: the site wants a new account with a password (https://boards.greenhouse.io/acme/apply)", "account")
        with fake_playwright(page), patch("stage3_apply.ats_handlers.greenhouse.GreenhouseHandler.prepare", side_effect=wall), redirect_stdout(io.StringIO()):
            stage3_run([save_job(store, rid, "w1")], dict(PROFILE, mode="autonomous"), state=store, run_id=rid, config=cfg)
        row = app_row(store, "w1")
        assert (row["status"], row["error_code"]) == ("skipped", "account_required") and "new account" in row["error_message"]
        assert store.site_failure_streak("greenhouse") == 0, "a wall is not the site failing"

        out = io.StringIO()
        with fake_playwright(page), patch("stage3_apply.ats_handlers.greenhouse.GreenhouseHandler.prepare", side_effect=UnsupportedForm("layout changed")), \
                redirect_stdout(out):
            stage3_run([save_job(store, rid, f, f"https://boards.greenhouse.io/acme/jobs/{n}") for n, f in ((2, "f1"), (3, "f2"))], dict(PROFILE, mode="autonomous"), state=store, run_id=rid, config=cfg)
        assert not store.site_is_trusted("greenhouse") and "back on probation" in out.getvalue()
        store.close()
