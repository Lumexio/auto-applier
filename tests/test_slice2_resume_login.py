"""Slice 2, phase C: "Waiting for login" -> "Sign in and continue".

A sign-in wall parks the job with the page that showed it (login_url) and where it was going (target_url). Signing in from the GUI or with
``python daemon.py --resume-login <job_id>`` opens the bot's own browser on that page and then runs that one job through the normal
stage 3 (dry run, probation and the submit gate still apply). The address opened is always the stored one, never one sent in a request.
Offline: the stage-3 harness with a fake browser.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

import resume_login
from llm_client import LLMError
from stage3_apply.ats_handlers.base import BaseHandler, LoginRequired
from state import StateStore
from tests.test_p0_safety import GH_URL, PROFILE, app_row, cfg_for, fake_playwright, save_job, tmp_cwd
from tests.test_p2_flow import EMAIL_Q, DynPage, run_stage3

LOGIN_PAGE = "https://boards.greenhouse.io/login?return_to=/acme/jobs/1"


def _walled(tmp):
    """One stage-3 run that hits a sign-in wall on the posting."""
    page = DynPage(questions=[EMAIL_Q], after_submit="success")

    def wall(self, *_a, **_k):
        page.url = LOGIN_PAGE
        raise LoginRequired("the site wants an account or sign-in")

    store, _ = run_stage3(tmp, page, extra_patches=[patch.object(BaseHandler, "prepare", wall)])
    return store, page


def test_a_sign_in_wall_parks_the_job_with_where_it_was_and_where_it_was_going():
    with tmp_cwd() as tmp:
        store, _ = _walled(tmp)
        row = app_row(store, "g1")
        assert row["status"] == "skipped" and row["decision_reason"] == "Waiting for login"
        assert row["login_url"] == LOGIN_PAGE and row["target_url"] == GH_URL
        assert [w["job_id"] for w in resume_login.waiting(store)] == ["g1"]
        store.close()


def test_signing_in_continues_that_one_job_and_one_application_is_sent():
    with tmp_cwd() as tmp:
        store, page = _walled(tmp)
        page.url = GH_URL
        save_job(store, store.start_run("stage3", "h", "p"), "other", "https://boards.greenhouse.io/acme/jobs/2")
        with fake_playwright(page), patch("answerer.chat_json", side_effect=LLMError("down")), \
                patch("stage3_apply.run.wait_for_confirmation", return_value=False):
            result = resume_login.continue_job(cfg_for(tmp, "autonomous"), dict(PROFILE, mode="autonomous"), store, "g1")
        assert result == "Application confirmed"
        assert app_row(store, "g1")["status"] == "submitted" and page.submitted
        assert store.conn.execute("SELECT COUNT(*) FROM applications WHERE job_id = 'other'").fetchone()[0] == 0   # only that job
        store.close()


def test_a_resumed_dry_run_sends_nothing():
    with tmp_cwd() as tmp:
        store, page = _walled(tmp)
        page.url = GH_URL
        with fake_playwright(page), patch("answerer.chat_json", side_effect=LLMError("down")):
            resume_login.continue_job(cfg_for(tmp, "dry_run"), dict(PROFILE, mode="dry_run"), store, "g1")
        assert not page.submitted and app_row(store, "g1")["status"] == "skipped"            # still waiting, untouched
        store.close()


def test_only_a_job_that_is_waiting_for_login_can_be_continued_and_only_to_its_stored_page():
    with tmp_cwd() as tmp:
        store, _ = _walled(tmp)
        assert resume_login.ticket(store, "g1")["login_url"] == LOGIN_PAGE
        with pytest.raises(ValueError, match="not waiting for a sign-in"):
            resume_login.ticket(store, "nope")
        store.conn.execute("UPDATE applications SET status = 'submitted' WHERE job_id = 'g1'")
        with pytest.raises(ValueError, match="not waiting for a sign-in"):
            resume_login.ticket(store, "g1")
        store.conn.execute("UPDATE applications SET status = 'skipped', login_url = 'javascript:alert(1)' WHERE job_id = 'g1'")
        assert resume_login.ticket(store, "g1")["login_url"] == GH_URL                      # a non-web address is never opened
        store.close()


def test_the_command_refuses_while_the_daemon_holds_the_browser():
    with tmp_cwd() as tmp:
        store, _ = _walled(tmp)
        assert store.acquire_lock(pid=999_999_999, host="another-host")                     # a daemon elsewhere holds the lock
        store.close()
        opened = []
        code = resume_login.cli(tmp / "s.db", "g1", cfg={"browser": {"user_data_dir": str(tmp / "bp")}}, profile=PROFILE,
                                open_browser=lambda url, **_k: opened.append(url))
        assert code == 1 and opened == []


def test_the_command_opens_the_stored_sign_in_page_then_continues():
    with tmp_cwd() as tmp:
        store, _ = _walled(tmp)
        store.close()
        opened, continued = [], []
        with patch("resume_login.continue_job", lambda cfg, profile, st, job_id: continued.append(job_id) or "Application confirmed"):
            code = resume_login.cli(tmp / "s.db", "g1", cfg={"browser": {"user_data_dir": str(tmp / "bp")}}, profile=PROFILE,
                                    open_browser=lambda url, **_k: opened.append(url))
        assert code == 0 and opened == [LOGIN_PAGE] and continued == ["g1"]
        reopened = StateStore(tmp / "s.db")
        assert reopened.conn.execute("SELECT holder_pid FROM daemon_lock").fetchone() is None  # the lock is given back
        reopened.close()


def test_the_lock_stays_fresh_while_you_sign_in_so_no_daemon_can_take_the_browser():
    import time

    with tmp_cwd() as tmp:
        StateStore(tmp / "s.db").close()
        with resume_login.HeldLock(tmp / "s.db", every=0.05) as held:
            assert held
            look = StateStore(tmp / "s.db")
            first = look.conn.execute("SELECT heartbeat_at FROM daemon_lock").fetchone()["heartbeat_at"]
            time.sleep(0.3)
            later = look.conn.execute("SELECT heartbeat_at FROM daemon_lock").fetchone()["heartbeat_at"]
            look.close()
            assert later > first
        after = StateStore(tmp / "s.db")
        assert after.conn.execute("SELECT COUNT(*) FROM daemon_lock").fetchone()[0] == 0
        after.close()


def test_a_job_that_was_not_attempted_says_so_instead_of_still_waiting_for_login():
    with tmp_cwd() as tmp:
        store, _ = _walled(tmp)
        with patch("stage3_apply.run.stage3_run", lambda *a, **k: None):                     # a daily cap, a site limit: nothing happened
            assert resume_login.continue_job(cfg_for(tmp, "autonomous"), PROFILE, store, "g1").startswith("Not attempted this time")
            assert resume_login.continue_job(cfg_for(tmp, "dry_run"), dict(PROFILE, mode="dry_run"), store, "g1") == \
                "Dry run: nothing was sent or recorded"
        store.close()


def test_the_gui_path_says_so_when_profile_json_is_missing_before_opening_anything():
    with tmp_cwd() as tmp:
        store, _ = _walled(tmp)
        store.close()
        assert resume_login.continue_in_project(tmp, tmp / "s.db", "g1").startswith("Not continued: profile.json is missing")


def test_stopping_the_worker_while_a_job_continues_does_not_leave_a_stop_file_behind():
    import json
    import os

    import worker_control

    with tmp_cwd() as tmp:
        StateStore(tmp / "s.db").close()
        (tmp / ".login-session.json").write_text(json.dumps({"state": "continuing", "pid": os.getpid()}))
        with resume_login.HeldLock(tmp / "s.db"):
            message = worker_control.control(tmp, tmp / "s.db", "stop")
        assert "Sign in and continue" in message and not (tmp / worker_control.STOP).exists()


def test_the_web_button_uses_the_stored_address_and_refuses_other_jobs():
    from gui.service import ActionError
    from tests.test_p11_gui import project as gui_project

    with gui_project() as desk:
        store = StateStore(desk.db_path)
        job_id = store.conn.execute("SELECT job_id FROM applications LIMIT 1").fetchone()["job_id"]
        store.conn.execute("UPDATE applications SET status = 'skipped', error_code = NULL, error_message = 'Login required', "
                           "login_url = ?, target_url = ? WHERE job_id = ?", (LOGIN_PAGE, GH_URL, job_id))
        store.conn.commit()
        store.close()
        started = []

        def fake_start(root, db, platform, supplied_url="", job_id=None):
            started.append((platform, supplied_url, job_id))
            return {"ok": True, "message": "x"}

        with patch("gui.login.start", fake_start):
            with pytest.raises(ActionError, match="profile.json is missing"):                  # said before any window opens
                desk.act("resume_login", {"job_id": job_id})
            (desk.root / "profile.json").write_text("{}", encoding="utf-8")
            assert desk.act("resume_login", {"job_id": job_id, "url": "https://evil.example/"})["ok"]
            with pytest.raises(ActionError):
                desk.act("resume_login", {"job_id": "not-a-job"})
        assert started == [("resume", LOGIN_PAGE, job_id)]                                   # the stored page, not the one in the request
