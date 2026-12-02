"""Slice 2, phase A: an application cut off by a crash, a killed process or a lost network is recovered without ever applying twice.

Each attempt records where it was going (target_url), how far it got (checkpoint_step) and, committed *before* the submit button is
pressed, that a submit is being attempted (clicked_submit_at). On the next start:
  * stamped    -> it may have gone through: unconfirmed (never retried; the later look of reverify.py checks the posting first);
  * unstamped  -> nothing was sent: failed with its attempt given back, so the next cycle tries it again;
  * neither    -> written by an older version, outcome unknown: parked for you, exactly as before.
Offline only.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from decisions import explain
from stage3_apply.ats_handlers.base import BaseHandler, SubmissionResult
from state import ApplicationTransaction, StateStore
from tests.test_p0_safety import GH_URL, app_row, save_job, tmp_cwd
from tests.test_p2_flow import EMAIL_Q, DynPage, run_stage3


class Killed(BaseException):
    """The process dying mid-application: nothing in stage 3 gets to handle it."""


LONG_AGO = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()


def _open_attempt(store, job_id="j1", url="https://x.test/j1", *, target=True, clicked=False, advanced=False, step=None):
    run_id = store.start_run("stage3", "h", "p")
    save_job(store, run_id, job_id, url)
    tx = ApplicationTransaction(store, job_id, run_id, "autonomous")
    tx.mark("in_progress")
    if target:
        tx.record_target(url)
    if step:
        tx.checkpoint(step)
    if advanced:
        tx.stamp_advanced()
    if clicked:
        tx.stamp_submit_click()
    store.conn.execute("UPDATE applications SET started_at = ? WHERE job_id = ?", (LONG_AGO, job_id))
    store.conn.commit()
    return tx


# ---- the transaction records ----------------------------------------------------------------------------------------------


def test_an_attempt_records_its_target_and_the_click_and_a_new_attempt_starts_clean(tmp_path):
    store = StateStore(tmp_path / "s.db")
    tx = _open_attempt(store, step="page 2", clicked=True)
    row = app_row(store, "j1")
    assert row["target_url"] == "https://x.test/j1" and row["checkpoint_step"] == "page 2" and row["clicked_submit_at"]
    tx.clear_submit_click()                                                           # nothing was clicked after all
    assert app_row(store, "j1")["clicked_submit_at"] is None
    tx.stamp_submit_click()
    tx.mark("failed", error="x")
    tx.mark("in_progress")                                                            # the next attempt
    assert app_row(store, "j1")["clicked_submit_at"] is None
    store.close()


# ---- recovery on start ------------------------------------------------------------------------------------------------------


def test_cut_off_after_the_click_becomes_unconfirmed_and_is_never_retried(tmp_path):
    store = StateStore(tmp_path / "s.db")
    _open_attempt(store, clicked=True)
    assert store.recover_interrupted(10) == {"unconfirmed": 1, "requeued": 0, "parked": 0}
    row = app_row(store, "j1")
    assert row["status"] == "unconfirmed" and "after the submit click" in row["error_message"]
    assert row["decision_reason"] == "Unconfirmed — queued for second look"
    assert store.is_already_submitted("https://x.test/j1") is True                     # never sent again blindly
    store.close()


def test_cut_off_before_anything_was_clicked_is_tried_again_and_the_attempt_counts(tmp_path):
    store = StateStore(tmp_path / "s.db")
    _open_attempt(store, step="opened the posting")
    attempts_before = app_row(store, "j1")["attempts"]
    assert store.recover_interrupted(10) == {"unconfirmed": 0, "requeued": 1, "parked": 0}
    row = app_row(store, "j1")
    assert (row["status"], row["error_code"]) == ("failed", "interrupted")
    assert "opened the posting" in row["error_message"]
    assert row["attempts"] == attempts_before                                          # counted: a posting that kills the run every time stops after max_attempts
    assert row["decision_reason"] == "Interrupted before submitting — tried again next cycle"
    assert store.is_already_submitted("https://x.test/j1") is False                    # queued again by the next cycle
    assert store.is_already_submitted("https://x.test/j1", max_attempts=1) is True     # ... but not forever
    store.close()


def test_cut_off_after_the_form_was_moved_forward_is_parked_not_retried(tmp_path):
    """A "Review and submit" or "Continue" pressed while preparing may itself have sent the application: unknown, so it is parked."""
    store = StateStore(tmp_path / "s.db")
    _open_attempt(store, advanced=True, step="page 2")
    assert store.recover_interrupted(10) == {"unconfirmed": 0, "requeued": 0, "parked": 1}
    row = app_row(store, "j1")
    assert row["status"] == "needs_review" and "outcome unknown" in row["error_message"]
    assert store.is_already_submitted("https://x.test/j1") is True
    store.close()


def test_every_click_that_can_move_a_form_forward_stamps_the_attempt_first():
    from stage3_apply.run import PlaywrightSession

    calls = []

    class Locator:
        first = None

        def click(self, **_):
            calls.append("clicked")

        def count(self):
            return 1

    class Page:
        def locator(self, _sel):
            loc = Locator()
            loc.first = loc
            return loc

    session = PlaywrightSession(Page(), None)
    session._remember_pages = lambda: None
    session.before_advance = lambda: calls.append("stamped")
    session.click("button:has-text('Next')")
    assert calls[:2] == ["stamped", "clicked"]


def test_a_row_from_an_older_version_is_parked_as_before(tmp_path):
    store = StateStore(tmp_path / "s.db")
    _open_attempt(store, target=False)
    assert store.recover_interrupted(10) == {"unconfirmed": 0, "requeued": 0, "parked": 1}
    row = app_row(store, "j1")
    assert row["status"] == "needs_review" and "outcome unknown" in row["error_message"]
    assert store.recover_stale_in_progress(10) == 0                                    # the old entry point still works (nothing left)
    store.close()


def test_a_recent_attempt_is_left_alone(tmp_path):
    store = StateStore(tmp_path / "s.db")
    _open_attempt(store, clicked=True)
    store.conn.execute("UPDATE applications SET started_at = ? WHERE job_id = 'j1'", (datetime.now(timezone.utc).isoformat(),))
    store.conn.commit()
    assert store.recover_interrupted(10) == {"unconfirmed": 0, "requeued": 0, "parked": 0}
    assert app_row(store, "j1")["status"] == "in_progress"
    store.close()


def test_the_wording():
    assert explain("failed", "interrupted", "interrupted before the submit click") == "Interrupted before submitting — tried again next cycle"


# ---- stage 3 writes them at the right moments ------------------------------------------------------------------------------


def test_stage3_stamps_the_click_before_pressing_submit():
    with tmp_cwd() as tmp:
        seen = {}

        def dies_while_submitting(self):
            other = StateStore(tmp / "s.db")                                            # what another process sees at that moment
            seen["row"] = app_row(other, "g1")
            other.close()
            raise Killed()

        with pytest.raises(Killed):
            run_stage3(tmp, DynPage(questions=[EMAIL_Q], after_submit="success"),
                       extra_patches=[patch.object(BaseHandler, "submit", dies_while_submitting)])
        assert seen["row"]["clicked_submit_at"], "the stamp must be committed before the click"
        store = StateStore(tmp / "s.db")
        row = app_row(store, "g1")
        assert row["status"] == "in_progress" and row["target_url"] == GH_URL
        store.conn.execute("UPDATE applications SET started_at = ? WHERE job_id = 'g1'", (LONG_AGO,))
        store.conn.commit()
        assert store.recover_interrupted(10)["unconfirmed"] == 1
        store.close()


def test_stage3_cut_off_while_filling_in_is_requeued():
    with tmp_cwd() as tmp:
        with pytest.raises(Killed):
            run_stage3(tmp, DynPage(questions=[EMAIL_Q]), extra_patches=[patch.object(BaseHandler, "prepare", side_effect=Killed())])
        store = StateStore(tmp / "s.db")
        assert app_row(store, "g1")["clicked_submit_at"] is None
        store.conn.execute("UPDATE applications SET started_at = ? WHERE job_id = 'g1'", (LONG_AGO,))
        store.conn.commit()
        assert store.recover_interrupted(10)["requeued"] == 1
        store.close()


def test_a_submit_that_clicked_nothing_clears_the_stamp():
    with tmp_cwd() as tmp:
        nothing = SubmissionResult(ok=False, confirmation_url=GH_URL, raw={"status": "external_application_required"})
        store, _ = run_stage3(tmp, DynPage(questions=[EMAIL_Q]), extra_patches=[patch.object(BaseHandler, "submit", return_value=nothing)])
        row = app_row(store, "g1")
        assert row["status"] == "needs_review" and row["clicked_submit_at"] is None
        store.close()
