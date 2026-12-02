"""Slice 2 review fixes.

1. Assisted mode never reaches input() without a terminal: the GUI's "Sign in and continue", Langflow and a daemon started in the
   background have no one to ask "Submit?", so the job is parked unsent (or, from the GUI window, not run at all).
2. Crash recovery does not count clicks that cannot send anything (cookie banners, the "Apply" that opens the form) as moving the form
   forward, so an attempt cut off right after them is tried again instead of parked.
3. The digest's "Needs you" lists jobs waiting on an emailed code or a new account, and jobs assisted mode could not send.
4. Its login-wall count is exactly the jobs "Sign in and continue" offers, and it points to that button.
"""

from __future__ import annotations

from unittest.mock import patch

import digest
import resume_login
from page_state import Action, build_snapshot, cannot_send
from state import ApplicationTransaction, StateStore
from tests.test_p0_safety import app_row, tmp_cwd
from tests.test_p2_flow import EMAIL_Q, DynPage, run_stage3
from tests.test_slice1_digest import _app, _job
from tests.test_slice2_resume_login import PROFILE, _walled, cfg_for

NO_INPUT = patch("builtins.input", side_effect=AssertionError("nobody is at a terminal: input() must not be called"))


# ---- 1. assisted mode without a terminal ------------------------------------------------------------------------------------------


def test_assisted_mode_without_a_terminal_parks_the_job_unsent():
    with tmp_cwd() as tmp:
        page = DynPage(questions=[EMAIL_Q], after_submit="success")
        store, _ = run_stage3(tmp, page, mode="assisted",
                              extra_patches=[NO_INPUT, patch("stage3_apply.run._stdin_is_terminal", return_value=False)])
        row = app_row(store, "g1")
        assert (row["status"], row["error_code"]) == ("needs_review", "assisted_approval") and not page.submitted
        assert row["decision_reason"] == "Not sent: assisted mode had nobody to approve it"
        store.close()


def test_assisted_mode_with_a_closed_stdin_parks_the_job_instead_of_failing():
    """stdin=DEVNULL looks like a file, not a terminal; and even a terminal can be closed: EOFError must not become "Failed"."""
    with tmp_cwd() as tmp:
        page = DynPage(questions=[EMAIL_Q], after_submit="success")
        store, _ = run_stage3(tmp, page, mode="assisted", extra_patches=[
            patch("builtins.input", side_effect=EOFError("EOF when reading a line")),
            patch("stage3_apply.run._stdin_is_terminal", return_value=True)])
        row = app_row(store, "g1")
        assert (row["status"], row["error_code"]) == ("needs_review", "assisted_approval") and not page.submitted
        store.close()


def test_sign_in_and_continue_from_the_gui_does_not_run_an_assisted_job_and_it_stays_waiting():
    with tmp_cwd() as tmp:
        store, page = _walled(tmp)
        with NO_INPUT, patch("stage3_apply.run.stage3_run", side_effect=AssertionError("must not run")):
            result = resume_login.continue_job(cfg_for(tmp, "assisted"), dict(PROFILE, mode="assisted"), store, "g1", interactive=False)
        assert result.startswith("Not continued: assisted mode") and "--resume-login g1" in result
        assert [w["job_id"] for w in resume_login.waiting(store)] == ["g1"] and not page.submitted
        store.close()


def test_the_gui_window_continues_without_a_terminal():
    with tmp_cwd() as tmp:
        (tmp / "profile.json").write_text('{"name": "Alex"}', encoding="utf-8")
        seen = {}
        with patch("resume_login.continue_job", lambda cfg, profile, store, job_id, **k: seen.update(k) or "ok"):
            assert resume_login.continue_in_project(tmp, tmp / "s.db", "g1") == "ok"
        assert seen == {"interactive": False}


# ---- 2. which clicks count as moving the form forward ----------------------------------------------------------------------------


def _clicker(calls):
    from stage3_apply.run import PlaywrightSession

    class Locator:
        first = None

        def click(self, **_):
            calls.append("clicked")

    class Frame:
        def locator(self, _sel):
            loc = Locator()
            loc.first = loc
            return loc

    session = PlaywrightSession(Frame(), None)
    session._remember_pages = lambda: None
    session._frame = lambda _i: Frame()
    session.settle = lambda _ms: None
    session.adopt_new_page = lambda wait_ms=0: True
    session.before_advance = lambda: calls.append("stamped")
    return session


def test_cookie_buttons_and_the_apply_that_opens_the_form_are_not_stamped_but_everything_else_is():
    cases = [("cookie_accept", False, False), ("cookie_reject", True, False), ("apply", False, False),
             ("apply", True, True),                      # an "Apply" beside a form that is already shown may send it
             ("next", False, True), ("review", True, True), ("other", False, True)]
    for category, on_form_page, stamped in cases:
        calls: list[str] = []
        _clicker(calls).click_action(Action(id=1, label="x", category=category, on_form_page=on_form_page))
        assert ("stamped" in calls) is stamped and calls[-1] == "clicked", (category, on_form_page, calls)


def test_the_snapshot_records_whether_the_page_showed_a_form():
    bare = build_snapshot([{"actions": [{"id": 1, "label": "Apply now", "tag": "button"}], "text": "Backend Dev at Acme"}], [])
    assert bare.actions[0].category == "apply" and cannot_send(bare.actions[0])
    formed = build_snapshot([{"actions": [{"id": 1, "label": "Apply now", "tag": "button"}], "text": "Apply"}], [EMAIL_Q])
    assert not cannot_send(formed.actions[0])                               # outside the <form>, beside a shown form: may send it
    assert not cannot_send(object())                                        # unknown: stamped, as before


# ---- 3 and 4. the digest's "Needs you" ---------------------------------------------------------------------------------------------


def test_the_digest_lists_steps_only_you_can_take_and_jobs_assisted_mode_could_not_send():
    with tmp_cwd() as tmp:
        store = StateStore(tmp / "state.db")
        run_id = store.start_run("stage3", "h")
        for jid in ("v1", "a1", "a2", "s1"):
            _job(store, run_id, jid, "Dev", "Acme")
        _app(store, run_id, "v1", "needs_review", "2026-12-02T10:00:00+00:00", code="verification_code", message="agent: Blocked: code")
        _app(store, run_id, "a1", "needs_review", "2026-12-02T10:00:00+00:00", code="account_required", message="agent: Blocked: account")
        _app(store, run_id, "a2", "needs_review", "2026-12-02T10:00:00+00:00", code="assisted_approval", message="Assisted mode: ...")
        _app(store, run_id, "s1", "needs_review", "2026-12-02T10:00:00+00:00", code="stopped", message="Stopped before submission.")
        store.conn.commit()
        actions = {a["kind"]: a for a in digest.build(store.conn)["actions"]}
        store.close()
    assert actions["manual_step"]["count"] == 2 and actions["manual_step"]["command"] == "python pending.py"
    assert "emailed code" in actions["manual_step"]["label"]
    assert actions["assisted"]["count"] == 1 and actions["assisted"]["label"].startswith("1 job filled in but not sent")


def test_the_login_wall_count_is_exactly_the_jobs_sign_in_and_continue_offers():
    with tmp_cwd() as tmp:
        store = StateStore(tmp / "state.db")
        run_id = store.start_run("stage3", "h")
        for jid in ("w1", "w2"):
            _job(store, run_id, jid, "Dev", "Delta", url=f"https://www.linkedin.com/jobs/view/{jid}")
        ApplicationTransaction(store, "w1", run_id, "autonomous").mark("skipped", error="Login required")
        ApplicationTransaction(store, "w2", run_id, "autonomous").mark("skipped", error="Login required", error_code="captcha")
        store.conn.commit()
        login = next(a for a in digest.build(store.conn)["actions"] if a["kind"] == "login")
        offered = [w["job_id"] for w in resume_login.waiting(store)]
        store.close()
    assert login["count"] == len(offered) == 1 and offered == ["w1"]
    assert "Sign in and continue" in login["command"] and "--resume-login" in login["command"]
