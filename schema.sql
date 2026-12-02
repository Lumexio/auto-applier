PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA synchronous = NORMAL;

-- Schema version
CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('version', '2.0');

-- Single-writer daemon mutual exclusion lock
CREATE TABLE IF NOT EXISTS daemon_lock (
    id           INTEGER PRIMARY KEY CHECK (id = 1),
    holder_pid   INTEGER NOT NULL,
    holder_host  TEXT    NOT NULL,
    acquired_at  TEXT    NOT NULL,
    heartbeat_at TEXT    NOT NULL
);

-- Runs: one record per daemon cycle
CREATE TABLE IF NOT EXISTS runs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    status          TEXT NOT NULL CHECK (status IN ('running','completed','failed','halted')),
    stage           TEXT CHECK (stage IN ('stage1','stage2','stage3')),
    error_code      TEXT,
    error_message   TEXT,
    config_hash     TEXT NOT NULL,
    profile_hash    TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_started ON runs(started_at DESC);

-- Artifacts: generated scrapers and adapters
CREATE TABLE IF NOT EXISTS artifacts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    domain          TEXT NOT NULL,
    site_hash       TEXT NOT NULL,
    schema_version  TEXT NOT NULL,
    scraper_path    TEXT NOT NULL,
    applier_path    TEXT NOT NULL,
    schema_path     TEXT NOT NULL,
    model_hash      TEXT NOT NULL,
    prompt_hash     TEXT NOT NULL,
    generated_at    TEXT NOT NULL,
    is_active       INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1)),
    UNIQUE(domain, site_hash)
);
CREATE INDEX IF NOT EXISTS idx_artifacts_domain ON artifacts(domain, is_active);

-- Jobs: filtered postings
CREATE TABLE IF NOT EXISTS jobs (
    id                TEXT PRIMARY KEY,
    run_id            INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    title             TEXT NOT NULL,
    company           TEXT NOT NULL,
    company_norm      TEXT NOT NULL,
    location          TEXT,
    remote            INTEGER CHECK (remote IN (0,1)),
    url               TEXT,
    apply_url         TEXT NOT NULL,
    apply_url_canon   TEXT NOT NULL,
    posted_at         TEXT,
    description       TEXT,
    salary_min        INTEGER,
    salary_max        INTEGER,
    currency          TEXT,
    source            TEXT NOT NULL,
    score             REAL NOT NULL CHECK (score >= 0 AND score <= 1),
    reason            TEXT,
    ats               TEXT CHECK (ats IN ('workday','greenhouse','lever','icims','taleo','custom') OR ats IS NULL),
    status            TEXT NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending','in_progress','submitted','failed','duplicate','skipped','unconfirmed')),
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    priority          REAL,               -- composite queue priority 0..1 (skills + location/work mode + salary floor); NULL on old rows
    rank_explanation  TEXT,               -- "High priority: matches 6/7 skills (...), remote (US), meets $60k floor"
    UNIQUE(company_norm, apply_url_canon)
);
CREATE INDEX IF NOT EXISTS idx_jobs_status   ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_run      ON jobs(run_id);
CREATE INDEX IF NOT EXISTS idx_jobs_company  ON jobs(company_norm);

-- Applications: submission attempts
CREATE TABLE IF NOT EXISTS applications (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id            TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    run_id            INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    status            TEXT NOT NULL CHECK (status IN
                        ('in_progress','submitted','unconfirmed','failed','duplicate','skipped','needs_review')),
    mode              TEXT NOT NULL CHECK (mode IN ('dry_run','assisted','autonomous','auto_apply_allowlist')),
    ats               TEXT,
    ats_id            TEXT,
    started_at        TEXT NOT NULL,
    submitted_at      TEXT,
    finished_at       TEXT,
    error_code        TEXT,
    error_message     TEXT,
    artifacts_dir     TEXT,
    approved_by_user  INTEGER CHECK (approved_by_user IN (0,1)),
    approval_at       TEXT,
    checkpoint_step   TEXT,
    attempts          INTEGER NOT NULL DEFAULT 0,
    decision_reason   TEXT,               -- plain-language outcome (decisions.explain): "Waiting for login", "Application confirmed"
    decision_screenshot TEXT,             -- picture taken during this attempt, e.g. applications/<job>/failure.png
    lifecycle         TEXT,               -- after a confirmed submit: submitted | replied | interview | rejected | offer
    target_url        TEXT,               -- where the attempt was going (crash recovery)
    clicked_submit_at TEXT,               -- committed just before the submit click: set = it may have gone through
    advanced_at       TEXT,               -- committed before the first click that can move the form forward: set = never retried after a crash
    login_url         TEXT,               -- the page that showed a sign-in wall ("Sign in and continue" opens it)
    UNIQUE(job_id)
);

-- What happened after you applied: one dated row per stage change or note (state.LIFECYCLE_STAGES). Never rewritten.
CREATE TABLE IF NOT EXISTS lifecycle_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      TEXT NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('stage','note')),
    stage       TEXT NOT NULL CHECK (stage IN ('submitted','replied','interview','rejected','offer')),
    note        TEXT NOT NULL DEFAULT '',
    occurred_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lifecycle_job ON lifecycle_events(job_id, occurred_at);

-- Reusable application paths (path_memory.py): the steps that led to a CONFIRMED submission on one ATS/employer, replayed first next
-- time. Plain steps only ({"do": "fill"} / {"do": "click", "category", "label"}): never a submit, a selector or page-supplied code.
CREATE TABLE IF NOT EXISTS site_paths (
    signature         TEXT PRIMARY KEY,   -- "<ATS fingerprint or host>|<employer>"
    steps             TEXT NOT NULL,      -- JSON list of steps
    success_count     INTEGER NOT NULL DEFAULT 1,
    drift_count       INTEGER NOT NULL DEFAULT 0,
    last_verified_at  TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

-- Postings stage 2 dropped before they were queued, and why ("Salary below minimum", "Location ineligible"). One row per posting,
-- forgotten after 30 days unseen (StateStore.log_stage2_drop).
CREATE TABLE IF NOT EXISTS stage2_drops (
    apply_url_canon   TEXT PRIMARY KEY,
    title             TEXT NOT NULL,
    company           TEXT NOT NULL,
    apply_url         TEXT NOT NULL,
    reason_key        TEXT NOT NULL,
    reason            TEXT NOT NULL,
    detail            TEXT,
    first_seen_at     TEXT NOT NULL,
    last_seen_at      TEXT NOT NULL,
    seen_count        INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_stage2_drops_seen ON stage2_drops(last_seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_apps_status   ON applications(status);
CREATE INDEX IF NOT EXISTS idx_apps_started  ON applications(started_at DESC);

-- Later looks at applications that were sent but never confirmed (reverify.py): what the posting showed each time
CREATE TABLE IF NOT EXISTS reverify_checks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    checked_at  TEXT NOT NULL,
    result      TEXT NOT NULL CHECK (result IN ('applied','not_seen','signed_out','blocked','error')),
    note        TEXT
);
CREATE INDEX IF NOT EXISTS idx_reverify_job ON reverify_checks(job_id, checked_at DESC);

-- Rate events: sliding window tracking
CREATE TABLE IF NOT EXISTS rate_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    domain      TEXT NOT NULL,
    job_id      TEXT,
    event_at    TEXT NOT NULL,
    event_type  TEXT NOT NULL CHECK (event_type IN ('attempt','submit'))
);
CREATE INDEX IF NOT EXISTS idx_rate_domain_time ON rate_events(domain, event_at DESC);
CREATE INDEX IF NOT EXISTS idx_rate_time        ON rate_events(event_at DESC);

-- Diagnostics per run
CREATE TABLE IF NOT EXISTS run_diagnostics (
    run_id                   INTEGER PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    total_scraped            INTEGER NOT NULL DEFAULT 0,
    removed_expired          INTEGER NOT NULL DEFAULT 0,
    removed_location         INTEGER NOT NULL DEFAULT 0,
    removed_authorization    INTEGER NOT NULL DEFAULT 0,
    removed_salary           INTEGER NOT NULL DEFAULT 0,
    removed_exclusions       INTEGER NOT NULL DEFAULT 0,
    removed_duplicates       INTEGER NOT NULL DEFAULT 0,
    removed_scam             INTEGER NOT NULL DEFAULT 0,
    removed_relevance        INTEGER NOT NULL DEFAULT 0,
    truncated_by_cap         INTEGER NOT NULL DEFAULT 0
);

-- Event log: structured audit trail
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      INTEGER REFERENCES runs(id) ON DELETE SET NULL,
    job_id      TEXT,
    level       TEXT NOT NULL CHECK (level IN ('DEBUG','INFO','WARN','ERROR')),
    stage       TEXT,
    event       TEXT NOT NULL,
    payload     TEXT,
    occurred_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_time  ON events(occurred_at DESC);
-- Recruiter Outreach: direct messages and connection notes sent to hiring teams
CREATE TABLE IF NOT EXISTS recruiter_outreach (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id          TEXT NOT NULL,
    company         TEXT,
    recruiter_name  TEXT NOT NULL,
    recruiter_url   TEXT,
    message_text    TEXT NOT NULL,
    channel         TEXT NOT NULL CHECK (channel IN ('message', 'connection_note', 'inmail')),
    status          TEXT NOT NULL CHECK (status IN ('sent', 'drafted', 'inmail_locked', 'limit_reached', 'already_connected', 'skipped', 'failed')),
    sent_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outreach_recruiter ON recruiter_outreach(recruiter_url);
CREATE INDEX IF NOT EXISTS idx_outreach_sent      ON recruiter_outreach(sent_at DESC);

-- Messages to recruiters that wait for the user's OK (outreach_queue.py). Nothing is sent from 'awaiting'; the daemon sends only what
-- the user moved to 'approved', in exactly the wording stored in message_text. What was actually sent is also logged in recruiter_outreach.
CREATE TABLE IF NOT EXISTS outreach_queue (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id          TEXT NOT NULL,
    company         TEXT,
    job_title       TEXT,
    recruiter_name  TEXT NOT NULL,
    recruiter_url   TEXT NOT NULL,
    drafted_text    TEXT NOT NULL,
    message_text    TEXT NOT NULL,
    state           TEXT NOT NULL DEFAULT 'awaiting' CHECK (state IN ('awaiting','approved','rejected','sent','not_sent')),
    outcome         TEXT,
    created_at      TEXT NOT NULL,
    decided_at      TEXT,
    finished_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_outreach_queue_state ON outreach_queue(state, created_at);
CREATE INDEX IF NOT EXISTS idx_outreach_queue_url   ON outreach_queue(recruiter_url);

-- Answers the user gave explicitly (python answers.py set ...). They override every rule and the model.
CREATE TABLE IF NOT EXISTS answer_bank (
    question_key  TEXT PRIMARY KEY,
    question_text TEXT NOT NULL,
    answer        TEXT NOT NULL,
    source        TEXT NOT NULL DEFAULT 'user' CHECK (source IN ('user','llm','fact')),
    updated_at    TEXT NOT NULL
);

-- Required questions an application could not answer from the fact sheet (what python answers.py pending lists).
CREATE TABLE IF NOT EXISTS pending_questions (
    job_id        TEXT NOT NULL,
    question_key  TEXT NOT NULL,
    question_text TEXT NOT NULL,
    kind          TEXT,
    options       TEXT,
    reason        TEXT,
    first_seen_at TEXT NOT NULL,
    proposal          TEXT,                       -- an answer drafted from the user's own sources, waiting for approval (never filled in by itself)
    proposal_basis    TEXT,                       -- the files and the exact lines it rests on
    proposal_verified INTEGER NOT NULL DEFAULT 0, -- 1 when a model confirmed every claim against those lines
    proposal_note     TEXT,                       -- who checked it, or why it is unverified
    proposal_scope    TEXT NOT NULL DEFAULT '',   -- a company key when the text names the company: approving it applies to that company only
    PRIMARY KEY (job_id, question_key)
);
CREATE INDEX IF NOT EXISTS idx_pending_key ON pending_questions(question_key);

-- Model fit assessments, cached per posting and per profile / model / prompt version.
CREATE TABLE IF NOT EXISTS fit_scores (
    job_id     TEXT NOT NULL,
    cache_key  TEXT NOT NULL,
    score      REAL,
    verdict    TEXT NOT NULL CHECK (verdict IN ('apply','skip','unknown')),
    payload    TEXT,
    model      TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (job_id, cache_key)
);

-- Which site types (an ATS platform, or a company domain) may be submitted to without a human looking first.
CREATE TABLE IF NOT EXISTS site_trust (
    site_key              TEXT PRIMARY KEY,
    approved              INTEGER NOT NULL DEFAULT 0 CHECK (approved IN (0,1)),
    confirmed_submissions INTEGER NOT NULL DEFAULT 0,
    updated_at            TEXT NOT NULL
);

-- One row per distinct job a site type was filled in cleanly for while on probation (dry runs count too).
CREATE TABLE IF NOT EXISTS site_clean_runs (
    site_key TEXT NOT NULL,
    job_id   TEXT NOT NULL,
    run_at   TEXT NOT NULL,
    PRIMARY KEY (site_key, job_id)
);

-- Your decision on a posting the fit models vetoed or disagreed about (python fit_review.py). It wins over the models from then on.
CREATE TABLE IF NOT EXISTS fit_overrides (
    job_id     TEXT PRIMARY KEY,
    decision   TEXT NOT NULL CHECK (decision IN ('apply','skip')),
    note       TEXT,
    decided_at TEXT NOT NULL
);

-- Useful views
CREATE VIEW IF NOT EXISTS v_daily_application_count AS
SELECT substr(submitted_at, 1, 10) AS day, COUNT(*) AS submitted
FROM applications
WHERE status = 'submitted'
GROUP BY day;

CREATE VIEW IF NOT EXISTS v_stale_in_progress AS
SELECT a.*, j.apply_url
FROM applications a
JOIN jobs j ON j.id = a.job_id
WHERE a.status = 'in_progress'
  AND datetime(a.started_at) < datetime('now', '-10 minutes');
