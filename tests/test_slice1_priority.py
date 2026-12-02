"""Slice 1, step 1: composite priority (skills + location/work mode + salary floor) with a plain-language explanation.

Offline only: no network, no Ollama, no browser.
"""

from __future__ import annotations

import sqlite3

from stage2_filter.priority import DEFAULT_PRIORITY_CFG, priority_for, queue_order
from stage2_filter.rank import stage2_run
from state import StateStore

PROFILE = {
    "skills": ["Python", "Vue", "SQL", "Docker", "Go", "Rust", "Kotlin"],
    "seniority": "senior",
    "min_salary": 60000,
    "currency": "USD",
}
US_FIRST = {"preferred": ["US"]}


def _job(jid: str, score: float, **extra) -> dict:
    return {"id": jid, "title": "Senior Software Engineer", "company": f"Co {jid}", "apply_url": f"https://ex.com/{jid}",
            "description": "", "score": score, **extra}


# ---- the explanation -------------------------------------------------------------------------------------------

def test_high_priority_explanation_names_skills_mode_and_floor():
    job = _job("a", 0.9, description="Python Vue SQL Docker Go Rust", location="Remote - US", salary_min=70000, salary_max=90000)
    prio, why = priority_for(job, PROFILE, US_FIRST)
    assert prio >= DEFAULT_PRIORITY_CFG["high"]
    assert why == "High priority: matches 6/7 skills (Python, Vue, SQL, ...), remote (US), meets $60k floor"


def test_low_priority_explanation_flags_unknown_salary_and_other_country():
    job = _job("b", 0.1, description="Python and lots of Java", location="London, UK")
    prio, why = priority_for(job, PROFILE, US_FIRST)
    assert prio < DEFAULT_PRIORITY_CFG["medium"]
    assert why == "Low priority: matches 1/7 skills (Python), based in GB (not a preferred country), salary not listed"


def test_medium_priority_and_salary_possibly_under_floor():
    # salary_min under the floor but within the 70% tolerance stage 2 lets through, no max: kept, but it counts against it
    job = _job("c", 0.5, description="Python Vue SQL", location="Remote", salary_min=50000)
    prio, why = priority_for(job, PROFILE, US_FIRST)
    assert DEFAULT_PRIORITY_CFG["medium"] <= prio < DEFAULT_PRIORITY_CFG["high"]
    assert why == "Medium priority: matches 3/7 skills (Python, Vue, SQL), remote (place not stated), salary may be under $60k floor"


def test_no_floor_and_no_skills_still_explain_themselves():
    prio, why = priority_for(_job("d", 0.5, location=""), {"skills": []}, {})
    assert 0.0 <= prio <= 1.0
    assert why.endswith("profile lists no skills, location not stated")             # no floor set: salary says nothing


def test_non_usd_floor_is_written_with_its_currency():
    _, why = priority_for(_job("e", 0.5, salary_max=900000), {**PROFILE, "min_salary": 500000, "currency": "MXN"}, {})
    assert "meets 500k MXN floor" in why


def test_title_only_posting_says_so():
    _, why = priority_for(_job("f", 0.2, title="Senior Python Engineer", description=""), PROFILE, {})
    assert "title only" in why


def test_weights_are_configurable():
    job = _job("g", 0.2, location="Remote - US", salary_max=200000)
    skills_only, _ = priority_for(job, PROFILE, US_FIRST, {"weights": {"skills": 1, "location": 0, "salary": 0}})
    salary_only, _ = priority_for(job, PROFILE, US_FIRST, {"weights": {"skills": 0, "location": 0, "salary": 1}})
    assert skills_only == 0.2 and salary_only == 1.0


def test_broken_job_data_never_raises():
    prio, why = priority_for({"title": None, "score": "x", "salary_max": "lots", "location": 42}, PROFILE, US_FIRST)
    assert 0.0 <= prio <= 1.0 and why


def test_malformed_priority_config_never_raises():
    job = _job("h", 0.8, location="Remote - US", salary_max=90000)
    for bad in (True, {"weights": [1]}, {"high": "x"}, {"weights": {"skills": "lots"}}, "nonsense"):
        prio, why = priority_for(job, PROFILE, US_FIRST, bad)
        assert 0.0 <= prio <= 1.0 and " priority: " in why, bad


def test_salary_in_another_currency_is_not_compared_to_the_floor():
    _, why = priority_for(_job("i", 0.5, salary_max=90000, currency="EUR"), PROFILE, {})
    assert "salary in EUR, not compared to $60k floor" in why


def test_save_job_tolerates_missing_score_and_keeps_explanation_paired(tmp_state_store):
    run_id = tmp_state_store.start_run("stage2", config_hash="t")
    base = {"id": "p", "title": "Dev", "company": "P", "apply_url": "https://p.com/1", "source": "t"}
    tmp_state_store.save_job({**base, "score": 0.4, "priority": 0.6, "rank_explanation": "Medium priority: x"}, run_id)
    tmp_state_store.save_job({**base, "score": None, "priority": 0.9}, run_id)          # re-saved without an explanation
    row = tmp_state_store.get_pending_jobs()[0]
    assert row["priority"] == 0.9 and row["rank_explanation"] is None                       # never old text on a new priority


# ---- the order -----------------------------------------------------------------------------------------------

def test_queue_order_keeps_preferred_country_tier_first_then_priority():
    jobs = [
        {"id": "uk-strong", "location": "London, UK", "priority": 0.95, "score": 0.9},
        {"id": "us-weak", "location": "Austin, TX, USA", "priority": 0.30, "score": 0.3},
        {"id": "us-strong", "location": "Remote - US", "priority": 0.80, "score": 0.7},
        {"id": "blank", "location": "", "priority": 0.60, "score": 0.6},
        {"id": "old-row", "location": "New York, NY", "score": 0.5},                  # stored before priorities existed
    ]
    assert [j["id"] for j in queue_order(jobs, US_FIRST)] == ["us-strong", "old-row", "us-weak", "blank", "uk-strong"]
    assert [j["id"] for j in queue_order(jobs, {})] == ["uk-strong", "us-strong", "blank", "old-row", "us-weak"]


def test_stage2_run_ranks_by_priority_and_stores_the_explanation(tmp_state_store):
    run_id = tmp_state_store.start_run("stage2", config_hash="t")
    desc = " ".join(["filler"] * 60)
    raw = [
        {"id": "weak", "title": "Software Engineer", "company": "A", "apply_url": "https://a.com/1", "source": "t",
         "description": f"Python {desc}", "location": "Remote"},
        {"id": "strong", "title": "Senior Software Engineer", "company": "B", "apply_url": "https://b.com/1", "source": "t",
         "description": f"Python Vue SQL Docker Go {desc}", "location": "Remote", "salary_max": 120000},
    ]
    jobs, _ = stage2_run(raw, {**PROFILE, "exclude_junior_roles": False}, state=tmp_state_store, run_id=run_id,
                         config={"stage2": {"min_score": 0}})
    assert [j["id"] for j in jobs] == ["strong", "weak"]
    assert all(j["rank_explanation"].split(" priority:")[0] in {"High", "Medium", "Low"} for j in jobs)
    rows = {r["id"]: r for r in tmp_state_store.get_pending_jobs()}
    assert rows["strong"]["rank_explanation"] == jobs[0]["rank_explanation"]
    assert rows["strong"]["priority"] == jobs[0]["priority"]
    assert [r["id"] for r in tmp_state_store.get_pending_jobs()] == ["strong", "weak"]


# ---- the in-place migration -----------------------------------------------------------------------------------

OLD_JOBS = """
CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL, finished_at TEXT, status TEXT NOT NULL,
                   stage TEXT, error_code TEXT, error_message TEXT, config_hash TEXT NOT NULL, profile_hash TEXT);
CREATE TABLE jobs (id TEXT PRIMARY KEY, run_id INTEGER NOT NULL, title TEXT NOT NULL, company TEXT NOT NULL, company_norm TEXT NOT NULL,
                   location TEXT, remote INTEGER, url TEXT, apply_url TEXT NOT NULL, apply_url_canon TEXT NOT NULL, posted_at TEXT,
                   description TEXT, salary_min INTEGER, salary_max INTEGER, currency TEXT, source TEXT NOT NULL, score REAL NOT NULL,
                   reason TEXT, ats TEXT, status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                   UNIQUE(company_norm, apply_url_canon));
INSERT INTO runs(started_at, status, config_hash) VALUES ('2026-01-01', 'completed', 'x');
INSERT INTO jobs VALUES ('lo', 1, 'Dev', 'A', 'a', NULL, 0, NULL, 'https://a', 'https://a', NULL, NULL, NULL, NULL, 'USD', 's', 0.3,
                         '1/5 skills', NULL, 'pending', 't', 't');
INSERT INTO jobs VALUES ('hi', 1, 'Dev', 'B', 'b', NULL, 0, NULL, 'https://b', 'https://b', NULL, NULL, NULL, NULL, 'USD', 's', 0.9,
                         '4/5 skills', NULL, 'pending', 't', 't');
"""


def test_existing_database_gains_priority_columns_without_losing_rows(tmp_path):
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as conn:
        conn.executescript(OLD_JOBS)
    store = StateStore(db)
    try:
        cols = {r["name"] for r in store.conn.execute("PRAGMA table_info(jobs)")}
        assert {"priority", "rank_explanation"} <= cols
        rows = store.get_pending_jobs()
        assert [r["id"] for r in rows] == ["hi", "lo"]                                    # nothing lost, still best first
        assert {r["id"]: r["priority"] for r in rows} == {"hi": 0.9, "lo": 0.3}           # backfilled from the old score
        assert rows[0]["reason"] == "4/5 skills" and rows[0]["rank_explanation"] is None
    finally:
        store.close()
    reopened = StateStore(db)                                                             # the migration runs once; reopening is a no-op
    try:
        assert len(reopened.get_pending_jobs()) == 2
    finally:
        reopened.close()
