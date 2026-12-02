"""Slice 2, phase B: the exploration loop is strictly bounded, and an obstacle only a person can clear stops it cleanly with its reason.

Limits (config ``agent:``): max_steps, max_retries_per_step, max_seconds_per_job (alias of the older max_seconds). Obstacles: a CAPTCHA,
an email verification code, a new account to create. Each ends with the exact obstacle as the decision reason and failure.png saved.
Offline only (stub sessions, fake clock, the stage-3 harness).
"""

from __future__ import annotations

from unittest.mock import patch

from agent import AgentStop, ApplyAgent, Decision
from decisions import explain
from page_state import build_snapshot
from stage3_apply.ats_handlers.agent_handler import AgentHandler
from stage3_apply.ats_handlers.base import BaseHandler, LimitReached, ManualStepRequired, UnsupportedForm
from tests.test_p0_safety import GH_URL, app_row, tmp_cwd
from tests.test_p2_flow import EMAIL_Q, DynPage, run_stage3
from tests.test_p3_agent import JOB, PageStub, expect, raw_frame, showing, snap_with

VERIFY = "Check your email. We sent a 6-digit verification code to a***@example.com. Enter the code to continue."
SIGN_UP = "Create your account to apply. Email. Password. Confirm password."


def page_type(text, password=False, questions=()):
    return build_snapshot([raw_frame(text=text, password=password)], list(questions)).page_type


def agent(stub, clock=None, **cfg):
    kw = {"clock": clock} if clock else {}
    return ApplyAgent(stub, {}, JOB, solve=lambda: None, cfg={"consensus": 2, **cfg}, **kw)


def always_continue(a):
    a._decide = lambda snap, sig: Decision("click", snap.actions[0], "again")             # a policy that never learns
    return a.run


# ---- recognising the obstacles ----------------------------------------------------------------------------------------------


def test_a_verification_code_page_and_an_account_sign_up_are_told_apart_from_a_sign_in():
    assert page_type(VERIFY) == "email_verification"
    assert page_type("Verify your email address to continue") == "email_verification"
    assert page_type(SIGN_UP, password=True) == "account_creation"
    assert page_type("Sign in. Email. Password. Forgot password? New here? Create an account", password=True) == "login"
    assert page_type("Please sign in to continue") == "login"
    assert page_type("We use a verification process for all hires. Apply now.") != "email_verification"   # mentions, not asks


def test_look_alikes_on_real_postings_and_forms_are_not_obstacles():
    from page_state import Question

    posting = build_snapshot([raw_frame(text="Candidates are sent a link to a coding test. You will be sent a link to schedule. Apply now.",
                                        actions=[("Apply now", False)])], []).page_type
    assert posting == "job_page"
    contact = [Question(1, "text", "Name"), Question(2, "email", "Email")]
    assert page_type("Please verify your email address is correct", questions=contact) == "form"
    assert page_type("Referral code: enter the code from your recruiter", questions=[Question(1, "text", "Referral code")]) == "form"
    assert page_type("Sign in. Password. Choose a password with 8+ characters next time you reset it.", password=True) == "login"
    assert page_type("Sign in. Forgot your password? We emailed you a link to reset it.", password=True) == "login"


def test_a_limit_reached_inside_a_hand_over_keeps_its_code():
    from stage3_apply.ats_handlers.base import BaseHandler as Base

    class Agent:
        def run_from_current_page(self, *_a):
            raise LimitReached("agent: Stopped: no way to finish within 30 steps (the max_steps limit)")

    class Handler(Base):
        name = "x"

        def __init__(self):
            pass

        def spawn_agent(self):
            return Agent()

        def iter_steps(self, *_a):
            return iter(())

        def success_selector(self):
            return None

    e = expect(LimitReached, lambda: Handler()._take_over({}, {}, UnsupportedForm("no apply button")))
    assert e.error_code == "limit" and "within 30 steps" in str(e) and "no apply button" in str(e)
    assert explain("failed", "limit", str(e)).startswith("Stopped: no way to finish within 30 steps")


def test_a_broken_time_limit_setting_falls_back_instead_of_crashing():
    a = agent(PageStub(snap_with(("Continue", False))), max_seconds_per_job="soon")
    assert a._seconds_limit() == 360.0
    assert agent(PageStub(snap_with(("Continue", False))), max_seconds_per_job=0)._seconds_limit() == 360.0


def test_the_agent_stops_on_them_with_the_exact_obstacle():
    for text, password, kind, reason in (
        (VERIFY, False, "verification", "Blocked: the site sent a verification code to your email"),
        (SIGN_UP, True, "account", "Blocked: the site requires creating a new account"),
    ):
        stub = PageStub(build_snapshot([raw_frame(text=text, password=password)], []))
        with showing(stub):
            e = expect(AgentStop, agent(stub).run)
        assert (e.kind, e.reason) == (kind, reason) and stub.clicks == []
        mapped = AgentHandler._exception_for(e)
        assert isinstance(mapped, ManualStepRequired) and mapped.error_code == {"verification": "verification_code", "account": "account_required"}[kind]


# ---- the limits ---------------------------------------------------------------------------------------------------------------


def test_a_step_that_never_goes_through_stops_after_its_retries():
    stub = PageStub(snap_with(("Continue", False)))
    with showing(stub):
        e = expect(AgentStop, always_continue(agent(stub, max_steps=50)))
    assert e.kind == "budget" and len(stub.clicks) == 3                                    # one try + max_retries_per_step (2)
    assert "did not go through after 3 tries (the max_retries_per_step limit)" in e.reason

    stub = PageStub(snap_with(("Continue", False)))
    with showing(stub):
        expect(AgentStop, always_continue(agent(stub, max_steps=50, max_retries_per_step=3)))
    assert len(stub.clicks) == 4


def test_the_step_and_time_limits_and_the_old_name_for_the_time_limit():
    stub = PageStub(snap_with(("Continue", False)))
    ticks = iter(range(0, 10_000, 100))                                                    # every look costs 100 seconds
    with showing(stub):
        e = expect(AgentStop, always_continue(agent(stub, clock=lambda: next(ticks), max_seconds_per_job=250, max_retries_per_step=99)))
    assert e.kind == "budget" and "within 250 seconds (the max_seconds_per_job limit)" in e.reason

    ticks = iter(range(0, 10_000, 100))
    with showing(stub):
        e = expect(AgentStop, always_continue(agent(stub, clock=lambda: next(ticks), max_seconds=150, max_retries_per_step=99)))
    assert "within 150 seconds" in e.reason                                                 # an existing config.local.yaml keeps working

    with showing(stub):
        e = expect(AgentStop, always_continue(agent(stub, max_steps=2, max_retries_per_step=99)))
    assert "within 2 steps (the max_steps limit)" in e.reason
    assert isinstance(AgentHandler._exception_for(e), LimitReached) and isinstance(AgentHandler._exception_for(e), UnsupportedForm)


def test_the_defaults():
    a = agent(PageStub(snap_with(("Continue", False))))
    assert (a.cfg["max_steps"], a.cfg["max_retries_per_step"], a._seconds_limit()) == (30, 2, 360.0)


# ---- the outcome in stage 3 -----------------------------------------------------------------------------------------------------


def test_stage3_parks_a_manual_step_with_its_reason_and_picture_and_retries_a_limit():
    with tmp_cwd() as tmp:
        blocked = ManualStepRequired("verification_code", "agent: Blocked: the site sent a verification code to your email")
        store, _ = run_stage3(tmp, DynPage(questions=[EMAIL_Q]), extra_patches=[patch.object(BaseHandler, "prepare", side_effect=blocked)])
        row = app_row(store, "g1")
        assert (row["status"], row["error_code"]) == ("needs_review", "verification_code")
        assert row["decision_reason"] == "Blocked: the site sent a verification code to your email"
        assert (tmp / "applications" / "g1" / "failure.json").is_file()
        assert store.is_already_submitted(GH_URL) is True                                   # waits for you; not retried blindly
        store.close()

    with tmp_cwd() as tmp:
        limit = LimitReached("agent: Stopped: no way to finish within 30 steps (the max_steps limit)")
        store, _ = run_stage3(tmp, DynPage(questions=[EMAIL_Q]), extra_patches=[patch.object(BaseHandler, "prepare", side_effect=limit)])
        row = app_row(store, "g1")
        assert (row["status"], row["error_code"]) == ("failed", "limit")
        assert row["decision_reason"] == "Stopped: no way to finish within 30 steps (the max_steps limit)"
        assert (tmp / "applications" / "g1" / "failure.json").is_file()
        assert store.is_already_submitted(GH_URL) is False                                  # tried again, up to max_attempts
        store.close()


def test_the_wording_of_each_obstacle():
    assert explain("needs_review", "account_required", "agent: Blocked: the site requires creating a new account") == \
        "Blocked: the site requires creating a new account"
    assert explain("needs_review", "verification_code", None) == "Blocked: the site wants a verification code"
    assert explain("failed", "limit", "agent: Stopped: the step \"Apply\" did not go through after 3 tries (the max_retries_per_step limit)") == \
        "Stopped: the step \"Apply\" did not go through after 3 tries (the max_retries_per_step limit)"
