"""Preferred places: USA and Canada postings first, Canada kept like the US, blank locations read properly, the posting text rechecked."""

from __future__ import annotations

import io
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

import yaml

import scraper
from fit import FitResult, build_fit_gate
from stage2_filter.location import Candidate, location_tier, location_verdict, preferred_codes, prioritize
from stage2_filter.rank import stage2_run
from stage3_apply.ats_handlers import NotAFit
from stage3_apply.run import stage3_run
from state import StateStore
from tests.test_p0_safety import _FakePage, cfg_for, fake_playwright, save_job, tmp_cwd
from tests.test_p1_quality import SENIOR_PROFILE

ROOT = Path(__file__).resolve().parent.parent
LISBON = Candidate("PT", frozenset({"PT"}), "lisbon", False)        # a fictional candidate who lives in Lisbon and may work only in Portugal
PREFER = {"preferred": ["US", "CA"]}


def test_the_preferred_countries_are_read_from_names_or_codes_and_the_unknown_are_ignored():
    assert preferred_codes({"preferred": ["US", "canada", "Atlantis"]}) == {"US", "CA"}
    assert preferred_codes({"preferred": "mexico"}) == {"MX"}                         # a single value, not a list
    assert preferred_codes({}) == frozenset() and preferred_codes(None) == frozenset() and preferred_codes({"preferred": None}) == frozenset()


def test_a_posting_is_ranked_by_where_it_says_it_is():
    expect = {
        "Remote - US: Select locations": 0, "Canada (Remote), United States (Remote),": 0, "Toronto, ON": 0, "Chicago": 0, "US": 0,
        "Global - Remote; United States": 0, "Lisbon; Austin, TX": 0,                    # any one alternative in a preferred country is enough
        "": 1, "•": 1, "Remote": 1, "Home Based - Americas": 1, "Home based - Worldwide": 1, "Global - Remote": 1,   # no country named
        "London": 2, "Mexico City / CDMX / Mexico": 2, "Bogota D.C. / DC / Colombia; Mexico City": 2, "Remote - Spain": 2,
    }
    for location, tier in expect.items():
        assert location_tier({"location": location}, PREFER) == tier, location
    assert location_tier({"location": None}, PREFER) == 1 and location_tier({}, PREFER) == 1
    assert {location_tier({"location": loc}, {}) for loc in expect} == {0}                # nothing preferred: nothing is reordered
    assert location_tier({"location": "Mexico City"}, {"preferred": ["MX"]}) == 0         # whatever you prefer counts


def test_prioritising_keeps_the_best_score_first_inside_each_group_and_never_loses_a_job():
    jobs = [{"id": "uk1", "location": "London"}, {"id": "blank1", "location": ""}, {"id": "us1", "location": "Austin, TX"},
            {"id": "uk2", "location": "Remote - UK"}, {"id": "ca1", "location": "Remote - Canada"}, {"id": "blank2"}]
    assert [j["id"] for j in prioritize(jobs, PREFER)] == ["us1", "ca1", "blank1", "blank2", "uk1", "uk2"]
    assert [j["id"] for j in prioritize(jobs, {})] == [j["id"] for j in jobs]                # no preference: same order
    assert prioritize([], PREFER) == []
    broken = [{"id": "x", "location": ["not", "text"]}, {"id": "y", "location": "Austin, TX"}]
    assert sorted(j["id"] for j in prioritize(broken, PREFER)) == ["x", "y"]                  # odd data: nothing is dropped, whatever the order


def test_canada_is_kept_like_the_us_when_preferred_but_on_site_still_needs_a_move():
    remote_canada = {"title": "Backend Engineer", "location": "Remote - Canada", "remote": True}
    assert "not open to PT" in str(location_verdict(remote_canada, LISBON, {"enabled": True}))     # as before: not somewhere you were said to work
    assert location_verdict(remote_canada, LISBON, {"enabled": True, **PREFER}) is None            # preferred: kept for the fit model to judge
    on_site = {"title": "Backend Engineer", "location": "Toronto, ON (On-site)"}
    assert "on-site" in str(location_verdict(on_site, LISBON, {"enabled": True, **PREFER}))        # still has to be somewhere you could be
    assert location_verdict(on_site, Candidate("PT", frozenset({"PT"}), "lisbon", True), {"enabled": True, **PREFER}) is None
    elsewhere = {"title": "Backend Engineer", "location": "Remote - Spain", "remote": True}
    assert "not open to PT" in str(location_verdict(elsewhere, LISBON, {"enabled": True, **PREFER}))   # preferring places never opens other doors


def test_stage_two_hands_the_preferred_places_on_first_whatever_their_score():
    raw = [{"id": "pt", "title": "Backend Engineer", "company": "A", "apply_url": "https://a.test/1", "location": "Remote - Portugal"},
           {"id": "blank", "title": "Backend Engineer", "company": "B", "apply_url": "https://a.test/2", "location": ""},
           {"id": "ca", "title": "Backend Engineer", "company": "C", "apply_url": "https://a.test/3", "location": "Remote - Canada"},
           {"id": "us", "title": "Backend Engineer", "company": "D", "apply_url": "https://a.test/4", "location": "Remote - US"}]
    facts = {"location": {"country": "Portugal", "city": "Lisbon"}, "work_authorization": {"authorized_countries": ["PT"]}}
    config = {"stage2": {"location": {"enabled": True, **PREFER}}}
    with tmp_cwd():
        kept, _ = stage2_run([dict(j) for j in raw], dict(SENIOR_PROFILE), config=config, facts=facts)
        ids = [j["id"] for j in kept]
        assert set(ids[:2]) == {"ca", "us"} and ids[2:] == ["blank", "pt"], ids
        kept, _ = stage2_run([dict(j) for j in raw], dict(SENIOR_PROFILE), config={"stage2": {"location": {"enabled": True}}}, facts=facts)
        assert [j["id"] for j in kept] == ["pt", "blank"]                                # without the preference: Canada and the US are not kept at all


def test_stage_three_takes_its_queue_preferred_places_first():
    with tmp_cwd() as tmp:
        store = StateStore(tmp / "s.db")
        rid = store.start_run("stage3", "h", "p")
        jobs = []
        for job_id, company, location in (("uk", "Zed", "London"), ("none", "Yak", ""), ("us", "Xylo", "Remote - US")):
            job = save_job(store, rid, job_id, f"https://boards.greenhouse.io/{company.lower()}/jobs/1", company=company, title="Backend Engineer")
            job["location"] = location
            jobs.append(job)
        cfg = cfg_for(tmp, "dry_run")
        cfg["stage2"] = {"location": {"enabled": False, **PREFER}}
        out = io.StringIO()
        with fake_playwright(_FakePage()), patch("stage3_apply.run.wait_for_confirmation", return_value=False), redirect_stdout(out):
            stage3_run(jobs, {"name": "T", "email": "t@example.com", "attachments": {}}, state=store, run_id=rid, config=cfg)
        order = [line.split("@")[1].split(" via")[0].strip() for line in out.getvalue().splitlines() if line.startswith("[Stage 3] Processing:")]
        assert order == ["Xylo", "Yak", "Zed"], order
        store.close()


def stub_scorer():
    scorer = MagicMock()
    scorer.cfg = {"min_posting_chars": 10, "on_llm_error": "skip"}
    scorer.score.return_value = FitResult("apply", score=0.9, summary="fine")
    return scorer


def test_the_posting_text_is_rechecked_for_where_you_must_live_before_anything_is_filled_in():
    text = "Build services in Python. You must reside in the United States to be considered for this role."
    job = {"id": "j1", "title": "Backend Engineer", "company": "Acme", "location": "", "apply_url": "https://a.test/1", "description": ""}
    check = lambda j, t: location_verdict({**j, "description": t}, LISBON, {"enabled": True})                 # what stage 3 hands the gate

    class Page:
        def page_text(self, n):
            return text

    scorer = stub_scorer()
    try:
        build_fit_gate(scorer, location_check=check)(Page(), job)
        raise AssertionError("a posting that says you must live in the United States is not for someone living in Lisbon")
    except NotAFit as e:
        assert "not somewhere you can work" in e.summary and "must live in US" in e.summary
    scorer.score.assert_not_called()                                                                           # no model time is spent on it
    harmless = Page()
    harmless.page_text = lambda n: "Build services in Python. Remote, work from anywhere in Europe."
    build_fit_gate(stub_scorer(), location_check=check)(harmless, job)                                         # nothing against you: carried on
    build_fit_gate(stub_scorer())(Page(), job)                                                                 # no check given: as before
    def broken(j, t):
        raise RuntimeError("a bug in the check")

    build_fit_gate(stub_scorer(), location_check=broken)(harmless, job)                                        # a failing check never blocks an application


def test_stage_three_hands_your_location_to_the_gate_so_a_posting_that_rules_you_out_is_refused_before_any_model_runs():
    text = ("Build and run services in Python for our logistics platform. " * 8) + "You must reside in the United States to apply."
    with tmp_cwd() as tmp:
        store = StateStore(tmp / "s.db")
        rid = store.start_run("stage3", "h", "p")
        job = save_job(store, rid, "gh1", "https://boards.greenhouse.io/acme/jobs/1", title="Backend Engineer")
        job["description"] = text
        cfg = cfg_for(tmp, "dry_run")
        cfg["fit"] = {"enabled": True}
        cfg["stage2"] = {"location": {"enabled": True, **PREFER}}
        profile = {"name": "T", "email": "t@example.com", "attachments": {}, "location": "Lisbon, Portugal", "work_authorization": ["PT"]}
        out = io.StringIO()
        with fake_playwright(_FakePage()), patch("stage3_apply.run.wait_for_confirmation", return_value=False), \
                patch("fit.chat_json", side_effect=AssertionError("no model should be asked")), redirect_stdout(out):
            stage3_run([job], profile, state=store, run_id=rid, config=cfg)
        assert "not somewhere you can work" in out.getvalue() and "must live in US" in out.getvalue(), out.getvalue()
        store.close()


def test_a_lone_bullet_is_not_a_location_and_the_real_one_after_it_is_used():
    assert scraper.clean_location("•") == "" and scraper.clean_location(" · ") == "" and scraper.clean_location("-") == "" and scraper.clean_location("12") == ""
    assert scraper.clean_location("• Remote •") == "Remote" and scraper.clean_location("Austin, TX") == "Austin, TX"
    assert scraper._company_and_location(["Acme", "•", "Austin, TX"], "?") == ("Acme", "Austin, TX")             # the bug: this used to give "•"
    assert scraper._company_and_location(["Acme • Austin, TX"], "?") == ("Acme", "Austin, TX")
    assert scraper._company_and_location(["Acme", "Remote"], "?") == ("Acme", "Remote")
    assert scraper._company_and_location(["Acme", "•"], "?") == ("Acme", "") and scraper._company_and_location(["Acme"], "?") == ("Acme", "")
    assert scraper._company_and_location([], "?") == ("?", "")
    html = ('<a href="https://www.linkedin.com/jobs/view/123"><span>Backend Engineer</span><span>Acme</span><span>•</span>'
            '<span>Austin, TX</span></a>')
    assert [j["location"] for j in scraper.parse_jobs_from_html(html, "https://www.linkedin.com/jobs/")] == ["Austin, TX"]


def test_a_handshake_card_gives_its_place_only_when_the_place_is_recognised():
    assert scraper._handshake_location(["$40/hr • Full-time • Austin, TX"]) == "Austin, TX"
    assert scraper._handshake_location(["$40/hr", "Full-time", "Remote - US"]) == "Remote - US"
    assert scraper._handshake_location(["2 days ago", "Apply today"]) == ""
    assert scraper._handshake_location(["Full-time • Internship"]) == "" and scraper._handshake_location(["Xyzzyville"]) == ""   # unknown: not guessed
    assert scraper._handshake_location(["x" * 80 + ", TX"]) == ""
    html = '<a href="/jobs/555"><div>Acme Corp</div><div>Backend Engineer</div><div>$40/hr • Full-time • Austin, TX</div></a>'
    jobs = scraper.parse_jobs_from_html(html, "https://app.joinhandshake.com/job-search/")
    assert [(j["title"], j["location"]) for j in jobs] == [("Backend Engineer", "Austin, TX")]


def test_the_shipped_config_prefers_the_usa_and_canada_and_the_change_is_documented():
    shipped = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    assert shipped["stage2"]["location"]["preferred"] == ["US", "CA"]
    assert preferred_codes(shipped["stage2"]["location"]) == {"US", "CA"}
    assert "preferred" in (ROOT / "SETUP.md").read_text(encoding="utf-8")
    assert "preferred" in (ROOT / "README.md").read_text(encoding="utf-8")
