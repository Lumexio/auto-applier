"""No daily application cap: one rule (apply_limits.py) shared by the filter, the applier and the dashboards; per-site pacing stays."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import yaml

import apply_limits as limits
from apply_limits import daily_cap, describe, resolve_daily_cap
from stage2_filter.rank import stage2_run
from stage3_apply.ratelimit import RateLimiter
from stage3_apply.run import stage3_run
from state import StateStore
from tests.test_p0_safety import PROFILE, _FakePage, app_row, cfg_for, fake_playwright, save_job, tmp_cwd
from tests.test_p1_quality import SENIOR_PROFILE, _autonomous
from tui import data

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)


def test_zero_null_and_negative_mean_no_cap_and_a_number_is_a_cap():
    for none in (0, None, -3, "0", "-1"):
        assert daily_cap({}, {"rate_limit": {"global_per_day": none}}) is None, none
    assert daily_cap({}, {"rate_limit": {"global_per_day": 7}}) == 7
    assert daily_cap({}, {"rate_limit": {"global_per_day": "12"}}) == 12                 # a number written as text still counts
    assert daily_cap({}, {}) is None and daily_cap(None, None) is None                   # nothing set anywhere: no cap


def test_the_profile_wins_over_the_config_and_a_typo_never_removes_a_limit():
    cfg = {"rate_limit": {"global_per_day": 0}}
    assert resolve_daily_cap({"max_applications_per_day": 25}, cfg) == (25, "profile.json")       # the profile's number holds even when the config says none
    assert resolve_daily_cap({"max_applications_per_day": 0}, {"rate_limit": {"global_per_day": 5}}) == (None, "profile.json")   # and so does its "none"
    assert resolve_daily_cap({"max_applications_per_day": None}, {"rate_limit": {"global_per_day": 5}}) == (None, "profile.json")
    assert resolve_daily_cap({"max_applications_per_day": "lots"}, {"rate_limit": {"global_per_day": 5}}) == (5, "config.yaml")   # unusable: the next source
    assert resolve_daily_cap({"max_applications_per_day": True}, {"rate_limit": {"global_per_day": 5}}) == (5, "config.yaml")     # a boolean is not a number
    assert resolve_daily_cap({}, {"rate_limit": {"global_per_day": "lots"}}) == (None, "default")
    assert resolve_daily_cap({}, {}) == (None, "default")


def test_the_startup_line_says_which_limit_is_in_force_and_where_it_came_from():
    assert describe({"max_applications_per_day": 25}, {}) == "25 applications a day (from profile.json)"
    text = describe({}, {"rate_limit": {"global_per_day": 0}})
    assert "no daily cap" in text and "config.yaml" in text and "hourly cap still applies" in text


def test_the_limiter_never_blocks_on_the_day_without_a_cap_but_still_paces_each_site():
    with tmp_cwd() as tmp:
        store = StateStore(tmp / "s.db")
        for i in range(40):
            store.record_rate_event("example.com", f"old{i}", "submit")
        free = RateLimiter(state=store, per_day=None, per_domain_per_hour=3)
        assert free.blocked_reason("https://other.test/jobs/1") is None                    # 40 submits today, no cap: still allowed
        assert RateLimiter(state=store, per_day=40).blocked_reason("https://other.test/jobs/1") == "daily"      # a real number still stops it
        assert RateLimiter(state=store, per_day=41).blocked_reason("https://other.test/jobs/1") is None
        for i in range(3):
            free.record(f"https://busy.test/jobs/{i}", f"j{i}")
        assert free.blocked_reason("https://busy.test/jobs/9") == "domain"                 # the per-site hourly cap is pacing, not a quota: it stays
        store.close()
    memory = RateLimiter(state=None, per_day=None)
    for i in range(30):
        memory.record(f"https://m{i}.test/x", str(i))
    assert memory.blocked_reason("https://new.test/x") is None
    assert RateLimiter(state=None, per_day=2).blocked_reason("https://new.test/x") is None
    assert RateLimiter(state=None, per_day=0).blocked_reason("https://new.test/x") == "daily"     # (0 given straight to the limiter is a cap of zero; apply_limits.py maps 0 to None)


def card_jobs(n):
    return [{"id": str(i), "title": "Backend Engineer", "company": f"Company {i}", "apply_url": f"https://a.test/{i}"} for i in range(n)]


def test_stage_two_hands_every_qualified_job_on_when_there_is_no_cap_and_trims_to_a_real_one():
    with tmp_cwd():
        kept, diag = stage2_run(card_jobs(40), dict(SENIOR_PROFILE), config={})
        assert len(kept) == 40 and diag.truncated_by_cap == 0                                # the 25 x 1.2 = 30 truncation is gone
        kept, diag = stage2_run(card_jobs(40), dict(SENIOR_PROFILE, max_applications_per_day=5), config={})
        assert len(kept) == 6 and diag.truncated_by_cap == 34                                # 5 x the 1.2 safety factor
        kept, diag = stage2_run(card_jobs(40), dict(SENIOR_PROFILE), config={"stage3": {"rate_limit": {"global_per_day": 10}}})
        assert len(kept) == 12 and diag.truncated_by_cap == 28
        kept, diag = stage2_run(card_jobs(40), dict(SENIOR_PROFILE, max_applications_per_day=0), config={"stage3": {"rate_limit": {"global_per_day": 10}}})
        assert len(kept) == 40                                                               # the profile's "none" wins here too


def run_one_job(rate_limit, profile_extra=None, submitted_today=6):
    """One Greenhouse job after ``submitted_today`` submits; returns (its status or None, what stage 3 printed)."""
    with tmp_cwd() as tmp:
        store = StateStore(tmp / "s.db")
        rid = store.start_run("stage3", "h", "p")
        job = save_job(store, rid, "gh1", "https://boards.greenhouse.io/acme/jobs/1", title="Backend Engineer")
        for i in range(submitted_today):
            store.record_rate_event("example.com", f"old{i}", "submit")
        cfg, profile = _autonomous(tmp, rate_limit=rate_limit)
        profile.update(profile_extra or {})
        out = io.StringIO()
        with fake_playwright(_FakePage()), patch("stage3_apply.run.wait_for_confirmation", return_value=False), redirect_stdout(out):
            stage3_run([job], profile, state=store, run_id=rid, config=cfg)
        row = app_row(store, "gh1")
        status = row["status"] if row else None
        store.close()
        return status, out.getvalue()


def test_the_applier_keeps_going_past_what_used_to_be_the_daily_limit():
    status, out = run_one_job({"global_per_day": 0})
    assert status == "unconfirmed" and "no daily cap" in out and "Daily application limit reached" not in out
    status, _ = run_one_job({"global_per_day": 0, "per_domain_per_hour": 5}, submitted_today=60)
    assert status == "unconfirmed"                                                           # sixty submits today and it still goes on


def test_a_number_in_the_config_or_the_profile_still_stops_the_day():
    status, out = run_one_job({"global_per_day": 6})
    assert status is None and "Daily application limit reached" in out and "6 applications a day (from config.yaml)" in out
    status, out = run_one_job({"global_per_day": 0}, profile_extra={"max_applications_per_day": 6})
    assert status is None and "(from profile.json)" in out                                   # the profile's limit wins over a config with none
    status, _ = run_one_job({"global_per_day": 0}, profile_extra={"max_applications_per_day": 7})
    assert status == "unconfirmed"


def test_a_dry_run_is_still_never_counted_against_the_cap():
    with tmp_cwd() as tmp:
        store = StateStore(tmp / "s.db")
        rid = store.start_run("stage3", "h", "p")
        job = save_job(store, rid, "gh1", "https://boards.greenhouse.io/acme/jobs/1", title="Backend Engineer")
        for i in range(30):
            store.record_rate_event("example.com", f"old{i}", "submit")
        cfg = cfg_for(tmp, "dry_run")
        cfg["stage3"]["rate_limit"] = {"global_per_day": 1}
        with fake_playwright(_FakePage()), patch("stage3_apply.run.wait_for_confirmation", return_value=False), redirect_stdout(io.StringIO()) as out:
            stage3_run([job], dict(PROFILE), state=store, run_id=rid, config=cfg)
        assert "Daily application limit reached" not in out.getvalue()
        store.close()


def test_the_dashboard_shows_the_same_cap_the_daemon_uses():
    with tmp_cwd() as tmp:
        (tmp / "config.yaml").write_text("stage3:\n  rate_limit: {global_per_day: 0}\ndaemon: {interval_seconds: 3600}\n", encoding="utf-8")
        assert data.snapshot(tmp, now=NOW, with_ollama=False).cap_limit == 0                 # no cap
        (tmp / "profile.json").write_text(json.dumps({"max_applications_per_day": 9}), encoding="utf-8")
        assert data.snapshot(tmp, now=NOW, with_ollama=False).cap_limit == 9                 # the profile's number, as in the daemon
        (tmp / "profile.json").write_text("not json at all", encoding="utf-8")
        assert data.snapshot(tmp, now=NOW, with_ollama=False).cap_limit == 0                 # a broken profile never breaks the dashboard
        (tmp / "profile.json").write_text("[1, 2]", encoding="utf-8")
        assert data.snapshot(tmp, now=NOW, with_ollama=False).cap_limit == 0


def test_the_dashboards_say_no_cap_instead_of_a_bar_against_zero():
    from tui import render
    snap = data.Snapshot(taken_at=NOW, root=ROOT)
    snap.cap_used, snap.cap_limit = 41, 0
    text = render.render_today(snap).plain
    assert "(no daily cap)" in text and "41" in text and "/0" not in text
    snap.cap_limit = 50
    assert "41/50" in render.render_today(snap).plain
    page = (ROOT / "gui" / "static" / "index.html").read_text(encoding="utf-8")
    assert "no daily cap" in page and "of the daily cap" in page


def test_the_shipped_defaults_have_no_daily_cap_but_keep_the_pacing():
    shipped = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    rate = shipped["stage3"]["rate_limit"]
    assert rate["global_per_day"] == 0 and rate["per_domain_per_hour"] == 5 and rate["min_delay_seconds"] >= 1
    assert daily_cap({}, shipped["stage3"]) is None
    assert '"max_applications_per_day": 0' in (ROOT / "profile_gen.py").read_text(encoding="utf-8")


def test_the_change_is_documented():
    assert "no daily cap" in (ROOT / "README.md").read_text(encoding="utf-8").lower()
    setup = (ROOT / "SETUP.md").read_text(encoding="utf-8")
    assert "global_per_day" in setup and "max_applications_per_day" in setup and "no daily cap" in setup.lower()
    assert "hourly cap" in limits.__doc__
