"""SQLite WAL state store with mutual exclusion locks, runs, jobs, and applications."""

from __future__ import annotations

import contextlib
import hashlib
import os
import socket
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Generator

from decisions import DROP_REASONS, LIFECYCLE_STAGES, explain

# An application in one of these states must never be started again automatically:
# the posting was (or may have been) applied to, or a human has to look at it first.
BLOCKING_STATUSES = ("submitted", "unconfirmed", "in_progress", "needs_review", "duplicate")
# These can be retried, but only up to `max_attempts` times.
RETRYABLE_STATUSES = ("failed", "skipped")
DEFAULT_MAX_ATTEMPTS = 3
# LIFECYCLE_STAGES (decisions.py): what happened after a confirmed submission. You may move between them in any direction (a correction
# is just another dated event); only a submitted application has one.
MAX_LIFECYCLE_NOTE = 1000


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ApplicationTransaction:
    # The pictures stage 3 keeps in a job's folder, most telling first: what the page showed when it went wrong, then the filled-in form.
    EVIDENCE_PICTURES = ("failure.png", "form_snapshot.png")

    def __init__(self, state: StateStore, job_id: str, run_id: int, mode: str, evidence_dir: str | Path | None = None):
        self.state = state
        self.job_id = job_id
        self.run_id = run_id
        self.mode = mode
        self.evidence_dir = Path(evidence_dir) if evidence_dir else None
        self.opened_at = time.time()

    def _picture(self) -> str | None:
        """The picture taken during *this* attempt (an older attempt's would show the wrong page), as a forward-slash path, or None."""
        if self.evidence_dir is None:
            return None
        for name in self.EVIDENCE_PICTURES:
            path = self.evidence_dir / name
            try:
                if path.is_file() and path.stat().st_mtime >= self.opened_at - 2:
                    try:
                        path = path.resolve().relative_to(Path.cwd().resolve())
                    except ValueError:
                        pass
                    return path.as_posix()
            except OSError:
                continue
        return None

    def mark(
        self,
        status: str,
        ats: str | None = None,
        ats_id: str | None = None,
        error: str | None = None,
        error_code: str | None = None,
    ) -> None:
        now = utc_now()
        sub_at = now if status == "submitted" else None
        fin_at = now if status in ("submitted", "failed", "skipped", "duplicate") else None
        # Every transition *into* in_progress is one attempt; a retry also restarts the
        # staleness clock so an old row cannot look stale the moment it is retried.
        starts_attempt = 1 if status == "in_progress" else 0
        reason = explain(status, error_code, error)
        picture = None if status == "in_progress" else self._picture()
        self.state.conn.execute(
            """
            INSERT INTO applications(job_id, run_id, status, mode, ats, ats_id, started_at, submitted_at, finished_at, error_code, error_message, attempts,
                                     decision_reason, decision_screenshot)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET
                run_id = excluded.run_id,
                status = excluded.status,
                ats = coalesce(excluded.ats, applications.ats),
                ats_id = coalesce(excluded.ats_id, applications.ats_id),
                started_at = CASE WHEN excluded.status = 'in_progress' THEN excluded.started_at ELSE applications.started_at END,
                submitted_at = coalesce(excluded.submitted_at, applications.submitted_at),
                finished_at = excluded.finished_at,
                error_code = excluded.error_code,
                error_message = excluded.error_message,
                attempts = applications.attempts + ?,
                decision_reason = excluded.decision_reason,
                decision_screenshot = excluded.decision_screenshot,
                clicked_submit_at = CASE WHEN excluded.status = 'in_progress' THEN NULL ELSE applications.clicked_submit_at END,
                advanced_at = CASE WHEN excluded.status = 'in_progress' THEN NULL ELSE applications.advanced_at END
            """,
            (self.job_id, self.run_id, status, self.mode, ats, ats_id, now, sub_at, fin_at, error_code, error, starts_attempt,
             reason, picture, starts_attempt),
        )
        if status == "submitted":
            self.state._start_lifecycle(self.job_id)
        if status == "in_progress":
            self._advanced = False                        # a new attempt: its first forward click is stamped again
        self.state.conn.commit()

    def refund_attempt(self) -> None:
        """Give back the attempt this transaction started. For a failure that says nothing about the job (the model was
        unreachable), so that a long outage cannot use up the job's few attempts and block it for good."""
        self.state.conn.execute("UPDATE applications SET attempts = MAX(attempts - 1, 0) WHERE job_id = ?", (self.job_id,))
        self.state.conn.commit()

    def checkpoint(self, step_name: str) -> None:
        self.state.conn.execute(
            "UPDATE applications SET checkpoint_step = ? WHERE job_id = ?",
            (step_name, self.job_id),
        )
        self.state.conn.commit()

    # Crash recovery (StateStore.recover_interrupted) reads these three. Each is committed at once: a process that dies right after
    # must leave them on disk.

    def record_target(self, url: str) -> None:
        """Where this attempt is going. Also marks the row as written by a version that stamps the submit click."""
        self.state.conn.execute("UPDATE applications SET target_url = ? WHERE job_id = ?", (str(url or "")[:2000], self.job_id))
        self.state.conn.commit()

    def record_login_url(self, url: str) -> None:
        """The page that showed a sign-in wall, so "Sign in and continue" can open it (resume_login.py)."""
        self.state.conn.execute("UPDATE applications SET login_url = ? WHERE job_id = ?", (str(url or "")[:2000] or None, self.job_id))
        self.state.conn.commit()

    def stamp_advanced(self) -> None:
        """Called before any click that can move the form forward (PlaywrightSession.before_advance). Some sites send the application
        from a "Continue" or "Review and submit", so after this a crash is never retried. Written once per attempt. Not called for the
        agent's clicks that cannot send anything (a cookie banner, the "Apply" that opens the form: page_state.cannot_send); a site
        handler's click by selector always calls it."""
        if getattr(self, "_advanced", False):
            return
        self.state.conn.execute("UPDATE applications SET advanced_at = ? WHERE job_id = ?", (utc_now(), self.job_id))
        self.state.conn.commit()
        self._advanced = True

    def stamp_submit_click(self) -> None:
        """Called *before* the submit button is pressed: from here on the outcome may be "it went through"."""
        self.state.conn.execute("UPDATE applications SET clicked_submit_at = ? WHERE job_id = ?", (utc_now(), self.job_id))
        self.state.conn.commit()

    def clear_submit_click(self) -> None:
        """The submit turned out not to press anything (no button, or the form refused it): nothing was sent."""
        self.state.conn.execute("UPDATE applications SET clicked_submit_at = NULL WHERE job_id = ?", (self.job_id,))
        self.state.conn.commit()


class StateStore:
    def __init__(self, db_path: str | Path = "state.db", schema_path: str | Path | None = None):
        self.db_path = Path(db_path)
        schema_file = Path(schema_path) if schema_path else self.db_path.parent / "schema.sql"
        if not schema_file.is_file():
            schema_file = Path(__file__).parent / "schema.sql"

        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        if schema_file.is_file():
            self.conn.executescript(schema_file.read_text(encoding="utf-8"))
            self.conn.commit()
        self._migrate()

    # (table, column, DDL, optional one-off backfill). CREATE TABLE IF NOT EXISTS never alters an existing table,
    # so columns added after a database was first created are added here.
    _COLUMN_MIGRATIONS = (
        # Any application row that already exists was attempted at least once.
        ("applications", "attempts", "INTEGER NOT NULL DEFAULT 0", "UPDATE applications SET attempts = 1"),
        ("run_diagnostics", "removed_relevance", "INTEGER NOT NULL DEFAULT 0", None),
        ("pending_questions", "proposal", "TEXT", None),
        ("pending_questions", "proposal_basis", "TEXT", None),
        ("pending_questions", "proposal_verified", "INTEGER NOT NULL DEFAULT 0", None),
        ("pending_questions", "proposal_note", "TEXT", None),
        ("pending_questions", "proposal_scope", "TEXT NOT NULL DEFAULT ''", None),
        # Jobs queued before the composite priority existed keep their old order: priority starts as the skill score.
        ("jobs", "priority", "REAL", "UPDATE jobs SET priority = score"),
        ("jobs", "rank_explanation", "TEXT", None),
        # Plain-language outcome (decisions.explain) and the picture of this attempt; old rows get their reason backfilled below.
        ("applications", "decision_reason", "TEXT", None),
        ("applications", "decision_screenshot", "TEXT", None),
        # Where a submitted application stands now (LIFECYCLE_STAGES); its dated history is in lifecycle_events.
        ("applications", "lifecycle", "TEXT", None),
        # Crash recovery: where the attempt was going, and (committed before the click) that a submit was being attempted.
        ("applications", "target_url", "TEXT", None),
        ("applications", "clicked_submit_at", "TEXT", None),
        ("applications", "advanced_at", "TEXT", None),
        # Sign in and continue (resume_login.py): the page that showed the sign-in wall.
        ("applications", "login_url", "TEXT", None),
    )

    def _migrate(self) -> None:
        """Bring a database created by an older schema up to date."""
        added: set[tuple[str, str]] = set()
        for table, column, ddl, backfill in self._COLUMN_MIGRATIONS:
            cols = {row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})")}
            if cols and column not in cols:
                try:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
                except sqlite3.OperationalError as e:            # another process (daemon / dashboard) added it a moment ago
                    if "duplicate column" not in str(e).lower():
                        raise
                    continue
                added.add((table, column))
                if backfill:
                    self.conn.execute(backfill)
        # Every start, not only the one that added the column: a backfill cut short by a crash is finished next time. Cheap when done.
        if self.conn.execute("SELECT 1 FROM applications WHERE decision_reason IS NULL LIMIT 1").fetchone():
            self._explain_applications("decision_reason IS NULL")
        # Every submitted application is tracked from "submitted", dated when it was sent (also those from before tracking existed,
        # or written by a path that did not start it). Idempotent: a row that already has a stage or a history is left alone.
        self._start_lifecycle()
        self.conn.commit()

    def _explain_applications(self, where: str, args: tuple = ()) -> None:
        """Write the plain-language reason (decisions.explain) on the application rows matching ``where``. The caller commits."""
        rows = self.conn.execute(f"SELECT job_id, status, error_code, error_message FROM applications WHERE {where}", args).fetchall()
        self.conn.executemany(
            "UPDATE applications SET decision_reason = ? WHERE job_id = ?",
            [(explain(r["status"], r["error_code"], r["error_message"]), r["job_id"]) for r in rows],
        )

    @classmethod
    def from_connection(cls, conn: sqlite3.Connection) -> StateStore:
        inst = cls.__new__(cls)
        inst.db_path = Path(":memory:")
        inst.conn = conn
        inst.conn.row_factory = sqlite3.Row
        return inst

    # ---- Mutual Exclusion Lock ----------------------------------------------

    def acquire_lock(self, pid: int | None = None, host: str | None = None) -> bool:
        pid = pid or os.getpid()
        host = host or socket.gethostname()
        now = utc_now()
        try:
            # Reclaim lock immediately if previous holder on this local host is no longer running
            if host == socket.gethostname():
                existing = self.conn.execute("SELECT holder_pid, holder_host FROM daemon_lock WHERE id = 1").fetchone()
                if existing and existing["holder_host"] == host and existing["holder_pid"] != pid:
                    holder_pid = existing["holder_pid"]
                    # Never a signal (on Windows os.kill(pid, 0) sends Ctrl+C), and "may not look" counts as alive (an elevated
                    # daemon must not lose its lock), while an exited process with a handle still open somewhere counts as dead.
                    from worker_control import process_alive

                    try:
                        is_alive = process_alive(holder_pid)
                    except Exception:
                        is_alive = True                   # cannot tell: leave the lock alone
                    if not is_alive:
                        self.conn.execute("DELETE FROM daemon_lock WHERE id = 1")
                        self.conn.commit()

            # Try insert or take over lock if heartbeat is older than 2 minutes
            cur = self.conn.cursor()
            cur.execute(
                """
                INSERT INTO daemon_lock(id, holder_pid, holder_host, acquired_at, heartbeat_at)
                VALUES (1, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    holder_pid   = excluded.holder_pid,
                    holder_host  = excluded.holder_host,
                    acquired_at  = excluded.acquired_at,
                    heartbeat_at = excluded.heartbeat_at
                WHERE datetime(daemon_lock.heartbeat_at) < datetime('now', '-2 minutes')
                """,
                (pid, host, now, now),
            )
            self.conn.commit()
            return cur.rowcount > 0
        except sqlite3.Error:
            return False

    def heartbeat(self, pid: int | None = None) -> bool:
        pid = pid or os.getpid()
        now = utc_now()
        cur = self.conn.cursor()
        cur.execute(
            "UPDATE daemon_lock SET heartbeat_at = ? WHERE id = 1 AND holder_pid = ?",
            (now, pid),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def release_lock(self, pid: int | None = None) -> None:
        pid = pid or os.getpid()
        self.conn.execute("DELETE FROM daemon_lock WHERE id = 1 AND holder_pid = ?", (pid,))
        self.conn.commit()

    # ---- Runs ---------------------------------------------------------------

    def start_run(self, stage: str, config_hash: str, profile_hash: str | None = None) -> int:
        now = utc_now()
        cur = self.conn.cursor()
        cur.execute(
            """
            INSERT INTO runs(started_at, status, stage, config_hash, profile_hash)
            VALUES (?, 'running', ?, ?, ?)
            """,
            (now, stage, config_hash, profile_hash),
        )
        self.conn.commit()
        return cur.lastrowid  # type: ignore

    def finish_run(self, run_id: int, status: str = "completed", error: str | None = None) -> None:
        now = utc_now()
        self.conn.execute(
            "UPDATE runs SET finished_at = ?, status = ?, error_message = ? WHERE id = ?",
            (now, status, error, run_id),
        )
        self.conn.commit()

    def reconcile_stale_runs(self, keep_run_id: int | None = None) -> int:
        """Close runs left 'running' by a crash or kill. Only call while holding the daemon lock."""
        cur = self.conn.execute(
            """
            UPDATE runs
               SET status = 'halted', finished_at = ?, error_message = 'daemon stopped before this run finished'
             WHERE status = 'running' AND id IS NOT ?
            """,
            (utc_now(), keep_run_id),
        )
        self.conn.commit()
        return cur.rowcount

    # ---- Jobs ---------------------------------------------------------------

    def save_job(self, job: dict[str, Any], run_id: int) -> None:
        """Insert or update a posting without ever deleting its application history.

        Identity rules (this mutates ``job["id"]`` so stage 3 sees the same id that was stored):
          * the same posting (company + canonical URL) keeps the id it was first stored under;
          * a *different* posting that merely reuses an id (e.g. the "1".."10" counters the generic
            HTML parser hands out) is given a stable id derived from its URL instead of overwriting
            the first posting.
        """
        now = utc_now()
        company_norm = job.get("company_norm", job["company"].lower().strip())
        canon = job.get("apply_url_canon", job["apply_url"].split("?")[0])

        same = self.conn.execute(
            "SELECT id FROM jobs WHERE company_norm = ? AND apply_url_canon = ?", (company_norm, canon)
        ).fetchone()
        if same:
            job["id"] = same["id"]
        else:
            clash = self.conn.execute("SELECT apply_url_canon FROM jobs WHERE id = ?", (job["id"],)).fetchone()
            if clash and clash["apply_url_canon"] != canon:
                job["id"] = "u-" + hashlib.sha1(canon.encode("utf-8")).hexdigest()[:16]

        self.conn.execute(
            """
            INSERT INTO jobs(
                id, run_id, title, company, company_norm, location, remote, url,
                apply_url, apply_url_canon, posted_at, description, salary_min,
                salary_max, currency, source, score, reason, ats, status, created_at, updated_at,
                priority, rank_explanation
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                run_id          = excluded.run_id,
                title           = excluded.title,
                company         = excluded.company,
                company_norm    = excluded.company_norm,
                location        = excluded.location,
                remote          = excluded.remote,
                url             = excluded.url,
                apply_url       = excluded.apply_url,
                apply_url_canon = excluded.apply_url_canon,
                posted_at       = coalesce(excluded.posted_at, jobs.posted_at),
                description     = coalesce(nullif(excluded.description, ''), jobs.description),
                salary_min      = coalesce(excluded.salary_min, jobs.salary_min),
                salary_max      = coalesce(excluded.salary_max, jobs.salary_max),
                currency        = excluded.currency,
                source          = excluded.source,
                score           = excluded.score,
                reason          = excluded.reason,
                ats             = coalesce(excluded.ats, jobs.ats),
                updated_at      = excluded.updated_at,
                priority        = excluded.priority,
                rank_explanation = excluded.rank_explanation      -- always paired with the priority it explains
            """,
            (
                job["id"],
                run_id,
                job["title"],
                job["company"],
                company_norm,
                job.get("location"),
                1 if job.get("remote") else 0,
                job.get("url"),
                job["apply_url"],
                canon,
                job.get("posted_at"),
                job.get("description"),
                job.get("salary_min"),
                job.get("salary_max"),
                job.get("currency", "USD"),
                job.get("source", "unknown"),
                float(job.get("score") or 0.0),
                job.get("reason"),
                job.get("ats"),
                job.get("status", "pending"),
                now,
                now,
                float(job["priority"]) if isinstance(job.get("priority"), (int, float)) else float(job.get("score") or 0.0),
                job.get("rank_explanation"),
            ),
        )
        self.conn.commit()

    # ---- After you applied (lifecycle) ------------------------------------------

    _MISSING_START = ("a.status = 'submitted' AND NOT EXISTS (SELECT 1 FROM lifecycle_events e "
                      "WHERE e.job_id = a.job_id AND e.kind = 'stage' AND e.stage = 'submitted')")

    def _start_lifecycle(self, job_id: str | None = None) -> None:
        """Every submitted application starts at "submitted" with that event, dated when it was sent. Fills in only what is missing
        (also for one written by an older daemon before you moved it on), so it is safe to call any time. Caller commits."""
        only, args = (" AND a.job_id = ?", (job_id,)) if job_id is not None else ("", ())
        self.conn.execute(f"UPDATE applications AS a SET lifecycle = 'submitted' WHERE a.status = 'submitted' AND a.lifecycle IS NULL{only}", args)
        self.conn.execute(
            f"""
            INSERT INTO lifecycle_events(job_id, kind, stage, note, occurred_at)
            SELECT a.job_id, 'stage', 'submitted', '', COALESCE(a.submitted_at, a.finished_at, a.started_at, ?)
              FROM applications a WHERE {self._MISSING_START}{only}
            """,
            (utc_now(), *args),
        )

    def _tracked(self, job_id: str) -> sqlite3.Row:
        row = self.conn.execute("SELECT status, lifecycle FROM applications WHERE job_id = ?", (job_id,)).fetchone()
        if row is None or row["status"] != "submitted":
            raise ValueError(f"{job_id} is not a submitted application, so there is nothing to track after applying")
        self._start_lifecycle(job_id)
        return row

    @staticmethod
    def _note(note: str) -> str:
        note = " ".join(str(note or "").split())
        if len(note) > MAX_LIFECYCLE_NOTE:
            raise ValueError(f"the note is longer than {MAX_LIFECYCLE_NOTE} characters")
        return note

    def set_lifecycle(self, job_id: str, stage: str, note: str = "") -> str:
        """Move a submitted application to ``stage`` (any direction), keeping a dated event with ``note``. Returns the stage it left."""
        if stage not in LIFECYCLE_STAGES:
            raise ValueError(f"the stage must be one of: {', '.join(LIFECYCLE_STAGES)}")
        note = self._note(note)
        previous = self._tracked(job_id)["lifecycle"] or "submitted"
        self.conn.execute("UPDATE applications SET lifecycle = ? WHERE job_id = ?", (stage, job_id))
        self.conn.execute(
            "INSERT INTO lifecycle_events(job_id, kind, stage, note, occurred_at) VALUES (?, 'stage', ?, ?, ?)", (job_id, stage, note, utc_now())
        )
        self.conn.commit()
        return previous

    def add_lifecycle_note(self, job_id: str, note: str) -> None:
        """A dated note on a submitted application, without changing its stage ("Sent the take-home")."""
        current = self._tracked(job_id)["lifecycle"] or "submitted"
        note = self._note(note)
        if not note:
            raise ValueError("the note is empty")
        self.conn.execute(
            "INSERT INTO lifecycle_events(job_id, kind, stage, note, occurred_at) VALUES (?, 'note', ?, ?, ?)", (job_id, current, note, utc_now())
        )
        self.conn.commit()

    def lifecycle_events(self, job_id: str) -> list[dict[str, Any]]:
        """The dated history of one application after it was sent, oldest first."""
        rows = self.conn.execute(
            "SELECT kind, stage, note, occurred_at FROM lifecycle_events WHERE job_id = ? ORDER BY occurred_at, id", (job_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def lifecycle_counts(self) -> dict[str, int]:
        """How many submitted applications stand at each stage (every stage present, 0 when none)."""
        counts = dict.fromkeys(LIFECYCLE_STAGES, 0)
        for r in self.conn.execute(
            "SELECT COALESCE(lifecycle, 'submitted') AS lifecycle, COUNT(*) AS n FROM applications WHERE status = 'submitted' GROUP BY 1"
        ):
            if r["lifecycle"] in counts:
                counts[r["lifecycle"]] = r["n"]
        return counts

    def lifecycle_jobs(self, stage: str | None = None, job_prefix: str | None = None) -> list[dict[str, Any]]:
        """Submitted applications with their stage and last update, most recently updated first; optionally one stage or job-id prefix."""
        where, args = ["a.status = 'submitted'"], []
        if stage:
            where.append("COALESCE(a.lifecycle, 'submitted') = ?")
            args.append(stage)
        if job_prefix is not None:
            if not job_prefix:
                return []                                         # an empty id must not match every application
            where.append("a.job_id LIKE ? ESCAPE '\\'")
            args.append(job_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
        rows = self.conn.execute(
            f"""
            SELECT a.job_id, COALESCE(a.lifecycle, 'submitted') AS lifecycle, a.submitted_at, j.title, j.company,
                   (SELECT MAX(e.occurred_at) FROM lifecycle_events e WHERE e.job_id = a.job_id) AS updated_at
              FROM applications a LEFT JOIN jobs j ON j.id = a.job_id
             WHERE {' AND '.join(where)}
             ORDER BY COALESCE(updated_at, a.submitted_at, a.started_at) DESC
            """,
            args,
        ).fetchall()
        return [dict(r) for r in rows]

    # ---- Stage 2 drop log -----------------------------------------------------

    DROP_LOG_DAYS = 30

    def log_stage2_drops(self, drops: list[tuple[dict[str, Any], str, str]]) -> None:
        """Remember why stage 2 dropped postings, as ``(job, reason_key, detail)``: one row per posting (seen again in a later cycle =
        counted, not duplicated), forgotten after ``DROP_LOG_DAYS`` days unseen. One short write and one commit for the whole batch,
        so the cycle never holds the database's write lock while it filters; on failure nothing is half-written."""
        now = utc_now()
        rows = []
        for job, reason_key, detail in drops:
            url = str(job.get("apply_url") or "")
            canon = str(job.get("apply_url_canon") or url.split("?")[0])
            if canon:
                rows.append((canon, str(job.get("title") or "")[:200], str(job.get("company") or "")[:200], url[:1000], reason_key,
                             DROP_REASONS.get(reason_key, reason_key), str(detail or "")[:300], now, now))
        cutoff = (datetime.now(timezone.utc) - timedelta(days=self.DROP_LOG_DAYS)).isoformat()
        try:
            self.conn.executemany(
                """
                INSERT INTO stage2_drops(apply_url_canon, title, company, apply_url, reason_key, reason, detail, first_seen_at, last_seen_at, seen_count)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(apply_url_canon) DO UPDATE SET
                    title = excluded.title, company = excluded.company, apply_url = excluded.apply_url, reason_key = excluded.reason_key,
                    reason = excluded.reason, detail = excluded.detail, last_seen_at = excluded.last_seen_at, seen_count = stage2_drops.seen_count + 1
                """,
                rows,
            )
            self.conn.execute("DELETE FROM stage2_drops WHERE last_seen_at < ?", (cutoff,))
            self.conn.commit()
        except sqlite3.Error:
            self.conn.rollback()
            raise

    def log_stage2_drop(self, job: dict[str, Any], reason_key: str, detail: str = "") -> None:
        self.log_stage2_drops([(job, reason_key, detail)])

    def stage2_drops(self, since: str | None = None) -> list[dict[str, Any]]:
        """Postings stage 2 dropped (newest first), optionally only those seen since an ISO timestamp."""
        sql = "SELECT * FROM stage2_drops" + (" WHERE last_seen_at >= ?" if since else "") + " ORDER BY last_seen_at DESC, company"
        return [dict(r) for r in self.conn.execute(sql, (since,) if since else ()).fetchall()]

    def get_pending_jobs(self) -> list[dict[str, Any]]:
        """Pending jobs, highest composite priority first (skill score breaks ties)."""
        cur = self.conn.execute("SELECT * FROM jobs WHERE status = 'pending' ORDER BY COALESCE(priority, score) DESC, score DESC")
        return [dict(row) for row in cur.fetchall()]

    def is_already_submitted(self, apply_url: str, max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> bool:
        """True when this posting must not be applied to again automatically.

        Blocks on every outcome that is, or may be, a real submission (submitted, unconfirmed,
        in_progress, needs_review, duplicate) and on a deliberate skip: a human decline, or a "not a fit"
        decision (skipped + error_code). Plain failures and error-skips (CAPTCHA, login) stay retryable
        until ``max_attempts`` attempts were made.
        """
        canon = apply_url.split("?")[0]
        blocking = ",".join("?" for _ in BLOCKING_STATUSES)
        retryable = ",".join("?" for _ in RETRYABLE_STATUSES)
        cur = self.conn.execute(
            f"""
            SELECT 1 FROM jobs j
            JOIN applications a ON a.job_id = j.id
            WHERE (j.apply_url = ? OR j.apply_url_canon = ?)
              AND (
                    a.status IN ({blocking})
                 OR (a.status = 'skipped' AND (a.error_message IS NULL OR a.error_code IS NOT NULL))
                 OR (a.status IN ({retryable}) AND a.attempts >= ?)
              )
            LIMIT 1
            """,
            (apply_url, canon, *BLOCKING_STATUSES, *RETRYABLE_STATUSES, max_attempts),
        )
        return cur.fetchone() is not None

    def recover_interrupted(self, minutes: int = 10) -> dict[str, int]:
        """Resolve applications whose process died mid-flight (a crash, a killed process, a lost network), never applying twice.

        * the submit click was stamped -> ``unconfirmed``: it may have gone through, so it is never retried; reverify.py looks at
          the posting later and upgrades it to ``submitted`` when the site shows the application;
        * nothing was clicked forward at all (no ``advanced_at``: at most a cookie banner or the "Apply" that opens the form), and
          the attempt recorded its target (so it is from a version that stamps clicks) -> nothing can have been sent:
          ``failed``/``interrupted``, tried again next cycle. The attempt still counts,
          so a posting that kills the run every time stops after ``max_attempts``;
        * anything else -> the outcome is unknown (a "Continue" or "Review and submit" may have sent it, or an older version wrote
          the row): parked as ``needs_review`` for you, never retried.
        """
        now, older = utc_now(), f"-{int(minutes)} minutes"
        stale = "status = 'in_progress' AND datetime(started_at) < datetime('now', ?)"
        ids = [r["job_id"] for r in self.conn.execute(f"SELECT job_id FROM applications WHERE {stale}", (older,))]
        unconfirmed = self.conn.execute(
            f"""UPDATE applications SET status = 'unconfirmed', finished_at = ?,
                       error_message = 'interrupted after the submit click: outcome unknown; looked at again before anything is retried'
                 WHERE {stale} AND clicked_submit_at IS NOT NULL""", (now, older)).rowcount
        requeued = self.conn.execute(
            f"""UPDATE applications SET status = 'failed', error_code = 'interrupted', finished_at = ?,
                       error_message = 'interrupted before the submit click' || COALESCE(' (last step: ' || checkpoint_step || ')', '')
                                       || '; tried again next cycle'
                 WHERE {stale} AND clicked_submit_at IS NULL AND advanced_at IS NULL AND target_url IS NOT NULL""", (now, older)).rowcount
        parked = self.conn.execute(
            f"""UPDATE applications SET status = 'needs_review', finished_at = ?, error_message = 'interrupted: outcome unknown, verify manually'
                 WHERE {stale}""", (now, older)).rowcount
        if ids:
            marks = ",".join("?" for _ in ids)
            self._explain_applications(f"job_id IN ({marks})", tuple(ids))
        self.conn.commit()
        return {"unconfirmed": unconfirmed, "requeued": requeued, "parked": parked}

    def recover_stale_in_progress(self, minutes: int = 10) -> int:
        """How many interrupted applications ``recover_interrupted`` resolved (kept for callers that only want the number)."""
        return sum(self.recover_interrupted(minutes).values())

    # ---- Applications -------------------------------------------------------

    @contextlib.contextmanager
    def transaction(self, job_id: str, run_id: int, mode: str = "autonomous",
                    evidence_dir: str | Path | None = None) -> Generator[ApplicationTransaction, None, None]:
        tx = ApplicationTransaction(self, job_id, run_id, mode, evidence_dir=evidence_dir)
        tx.mark("in_progress")
        try:
            yield tx
        except Exception as e:
            tx.mark("failed", error=str(e))
            raise

    # ---- Rate Limiting ------------------------------------------------------

    def record_rate_event(self, domain: str, job_id: str, event_type: str = "submit") -> None:
        self.conn.execute(
            "INSERT INTO rate_events(domain, job_id, event_at, event_type) VALUES (?, ?, ?, ?)",
            (domain, job_id, utc_now(), event_type),
        )
        self.conn.commit()

    def count_hourly_domain_attempts(self, domain: str) -> int:
        cur = self.conn.execute(
            """
            SELECT COUNT(*) FROM rate_events
            WHERE domain = ? AND datetime(event_at) > datetime('now', '-1 hour')
            """,
            (domain,),
        )
        return int(cur.fetchone()[0])

    def count_daily_global_submits(self) -> int:
        cur = self.conn.execute(
            """
            SELECT COUNT(*) FROM rate_events
            WHERE event_type = 'submit' AND datetime(event_at) > datetime('now', '-1 day')
            """
        )
        return int(cur.fetchone()[0])

    # ---- Stale In-Progress Recovery -----------------------------------------

    def get_stale_in_progress(self) -> list[dict[str, Any]]:
        cur = self.conn.execute("SELECT * FROM v_stale_in_progress")
        return [dict(row) for row in cur.fetchall()]

    def log_event(self, level: str, stage: str, event: str, payload: str = "", run_id: int | None = None, job_id: str | None = None) -> None:
        self.conn.execute(
            "INSERT INTO events(run_id, job_id, level, stage, event, payload, occurred_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (run_id, job_id, level, stage, event, payload, utc_now()),
        )
        self.conn.commit()

    # ---- Recruiter Outreach Tracking ----------------------------------------

    def record_outreach(
        self,
        job_id: str,
        company: str,
        recruiter_name: str,
        recruiter_url: str,
        message_text: str,
        channel: str,
        status: str,
    ) -> int:
        cur = self.conn.cursor()
        cur.execute(
            """
            INSERT INTO recruiter_outreach(job_id, company, recruiter_name, recruiter_url, message_text, channel, status, sent_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (job_id, company, recruiter_name, recruiter_url, message_text, channel, status, utc_now()),
        )
        self.conn.commit()
        return cur.lastrowid  # type: ignore

    def get_outreach_count_today(self) -> int:
        cur = self.conn.execute(
            """
            SELECT COUNT(*) FROM recruiter_outreach
            WHERE status IN ('sent', 'drafted') AND datetime(sent_at) > datetime('now', '-1 day')
            """
        )
        return int(cur.fetchone()[0])

    # A recruiter we already reached, were already connected to, or who has a pending invitation is not contacted again.
    CONTACTED_STATUSES = ("sent", "drafted", "already_connected", "skipped")

    def has_recruiter_been_contacted(self, recruiter_url: str) -> bool:
        if not recruiter_url:
            return False
        marks = ",".join("?" for _ in self.CONTACTED_STATUSES)
        cur = self.conn.execute(
            f"SELECT COUNT(*) FROM recruiter_outreach WHERE recruiter_url = ? AND status IN ({marks})",
            (recruiter_url, *self.CONTACTED_STATUSES),
        )
        return int(cur.fetchone()[0]) > 0

    def get_total_outreaches(self) -> int:
        cur = self.conn.execute("SELECT COUNT(*) FROM recruiter_outreach WHERE status IN ('sent', 'drafted')")
        return int(cur.fetchone()[0])

    # ---- Messages to recruiters that wait for your OK (outreach_queue.py) -------------

    def queue_outreach(self, job_id: str, company: str, job_title: str, recruiter_name: str, recruiter_url: str, text: str) -> int | None:
        """Put a drafted message in the queue. None when this recruiter already has one (waiting, approved, turned down or sent) or was contacted before:
        you are asked about a recruiter once."""
        if not recruiter_url or self.has_recruiter_been_contacted(recruiter_url):
            return None
        if self.conn.execute("SELECT 1 FROM outreach_queue WHERE recruiter_url = ?", (recruiter_url,)).fetchone():
            return None
        cur = self.conn.execute(
            """
            INSERT INTO outreach_queue(job_id, company, job_title, recruiter_name, recruiter_url, drafted_text, message_text, state, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'awaiting', ?)
            """,
            (job_id, company, job_title, recruiter_name, recruiter_url, text, text, utc_now()),
        )
        self.conn.commit()
        return cur.lastrowid

    def outreach_queue_rows(self, *states: str) -> list[dict[str, Any]]:
        marks = ",".join("?" for _ in states)
        cur = self.conn.execute(f"SELECT * FROM outreach_queue WHERE state IN ({marks}) ORDER BY created_at, id", states)
        return [dict(row) for row in cur.fetchall()]

    def outreach_queue_row(self, queue_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM outreach_queue WHERE id = ?", (queue_id,)).fetchone()
        return dict(row) if row else None

    def approve_outreach(self, queue_id: int, text: str | None = None) -> bool:
        """Send this message (``text`` is your own wording instead of the draft). Only a message that is waiting can be approved."""
        cur = self.conn.execute(
            "UPDATE outreach_queue SET state = 'approved', message_text = COALESCE(?, message_text), decided_at = ? WHERE id = ? AND state = 'awaiting'",
            (text, utc_now(), queue_id),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def reject_outreach(self, queue_id: int) -> bool:
        """Never send this one (also takes back an approval the daemon has not acted on yet)."""
        cur = self.conn.execute(
            "UPDATE outreach_queue SET state = 'rejected', decided_at = ? WHERE id = ? AND state IN ('awaiting','approved')", (utc_now(), queue_id)
        )
        self.conn.commit()
        return cur.rowcount > 0

    def finish_outreach(self, queue_id: int, state: str, outcome: str) -> bool:
        """The daemon's last word on an approved message: ``sent``, or ``not_sent`` with the reason. Only an approved message can finish."""
        cur = self.conn.execute(
            "UPDATE outreach_queue SET state = ?, outcome = ?, finished_at = ? WHERE id = ? AND state = 'approved'", (state, outcome, utc_now(), queue_id)
        )
        self.conn.commit()
        return cur.rowcount > 0

    # ---- Answer bank & questions waiting for the user -------------------------

    def get_answer(self, question_key: str) -> str | None:
        row = self.conn.execute("SELECT answer FROM answer_bank WHERE question_key = ?", (question_key,)).fetchone()
        return row["answer"] if row else None

    def put_answer(self, question_key: str, question_text: str, answer: str, source: str = "user") -> None:
        self.conn.execute(
            """
            INSERT INTO answer_bank(question_key, question_text, answer, source, updated_at) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(question_key) DO UPDATE SET
                question_text = excluded.question_text, answer = excluded.answer,
                source = excluded.source, updated_at = excluded.updated_at
            """,
            (question_key, question_text, answer, source, utc_now()),
        )
        self.conn.commit()

    def add_pending_questions(self, job_id: str, questions: list[dict[str, Any]]) -> None:
        """Remember which required questions stopped this job (questions: dicts with label/kind/options/reason)."""
        from form_questions import normalize_key  # local import: form_questions has no dependency on state

        now = utc_now()
        for q in questions:
            key = normalize_key(q.get("label", ""))
            if not key:
                continue
            draft = q.get("proposal") or {}
            self.conn.execute(
                """
                INSERT INTO pending_questions(job_id, question_key, question_text, kind, options, reason, first_seen_at,
                                              proposal, proposal_basis, proposal_verified, proposal_note, proposal_scope)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id, question_key) DO UPDATE SET
                    reason = excluded.reason, proposal = excluded.proposal, proposal_basis = excluded.proposal_basis,
                    proposal_verified = excluded.proposal_verified, proposal_note = excluded.proposal_note,
                    proposal_scope = excluded.proposal_scope
                """,
                (job_id, key, q.get("label", ""), q.get("kind"), "|".join(q.get("options") or []), q.get("reason", ""), now,
                 draft.get("text"), draft.get("basis"), 1 if draft.get("verified") else 0, draft.get("note"), draft.get("scope") or ""),
            )
        self.conn.commit()

    def list_pending(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT question_key, proposal_scope AS scope, MIN(question_text) AS question_text, MIN(kind) AS kind, MIN(options) AS options,
                   MIN(reason) AS reason, COUNT(DISTINCT job_id) AS jobs,
                   MAX(proposal) AS proposal, MAX(proposal_basis) AS proposal_basis, MAX(proposal_verified) AS proposal_verified,
                   MAX(proposal_note) AS proposal_note
              FROM pending_questions GROUP BY question_key, proposal_scope ORDER BY jobs DESC, question_key
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def resolve_pending(self, question_key: str, scope: str | None = None) -> int:
        """Forget the waiting question. With ``scope`` only the rows whose drafted answer named that company; without, every row (an answer for all companies)."""
        if scope is None:
            cur = self.conn.execute("DELETE FROM pending_questions WHERE question_key = ?", (question_key,))
        else:
            cur = self.conn.execute("DELETE FROM pending_questions WHERE question_key = ? AND proposal_scope = ?", (question_key, scope))
        self.conn.commit()
        return cur.rowcount

    def jobs_waiting_on(self, question_key: str, scope: str | None = None) -> list[dict[str, Any]]:
        """The postings stopped by one question (``scope`` narrows to the rows whose draft named that company)."""
        rows = self.conn.execute(
            """
            SELECT DISTINCT p.job_id, COALESCE(j.title, '') AS title, COALESCE(j.company, '') AS company, COALESCE(j.apply_url, '') AS url
              FROM pending_questions p LEFT JOIN jobs j ON j.id = p.job_id
             WHERE p.question_key = ? AND (? IS NULL OR p.proposal_scope = ?)
             ORDER BY j.company, j.title
            """,
            (question_key, scope, scope),
        ).fetchall()
        return [dict(r) for r in rows]

    def drop_pending_for_job(self, job_id: str) -> int:
        """Forget every question that was holding this posting up (you decided it is not worth answering them)."""
        cur = self.conn.execute("DELETE FROM pending_questions WHERE job_id = ?", (job_id,))
        self.conn.commit()
        return cur.rowcount

    def list_answers(self) -> list[dict[str, Any]]:
        """Every answer saved for the bot to use, whoever wrote it (a key ending ``@company`` applies to that company only)."""
        rows = self.conn.execute("SELECT question_key, question_text, answer, source, updated_at FROM answer_bank ORDER BY question_text").fetchall()
        return [dict(r) for r in rows]

    def delete_answer(self, question_key: str) -> bool:
        cur = self.conn.execute("DELETE FROM answer_bank WHERE question_key = ?", (question_key,))
        self.conn.commit()
        return cur.rowcount > 0

    def jobs_ready_to_requeue(self) -> list[str]:
        """Jobs parked for missing answers whose every pending question has since been answered."""
        rows = self.conn.execute(
            """
            SELECT a.job_id FROM applications a
             WHERE a.status = 'needs_review' AND a.error_code = 'needs_answers'
               AND NOT EXISTS (SELECT 1 FROM pending_questions p WHERE p.job_id = a.job_id)
            """
        ).fetchall()
        return [r["job_id"] for r in rows]

    def requeue(self, job_id: str) -> bool:
        """Forget a needs_answers parking so the posting can be queued again (if it is still listed)."""
        cur = self.conn.execute(
            "DELETE FROM applications WHERE job_id = ? AND status = 'needs_review' AND error_code = 'needs_answers'", (job_id,)
        )
        self.conn.commit()
        return cur.rowcount > 0

    # ---- What you decide about a posting the bot could not finish ---------------------------------------

    # Where a person can still change the outcome. An application in progress, a duplicate and a submitted one are left alone.
    _DECIDABLE = ("needs_review", "unconfirmed", "failed", "skipped")

    def mark_applied_by_hand(self, job_id: str) -> bool:
        """You applied yourself (or saw that an unconfirmed attempt did go through): record it as submitted, so it is never tried again."""
        now = utc_now()
        marks = ",".join("?" for _ in self._DECIDABLE)
        cur = self.conn.execute(
            f"""
            UPDATE applications
               SET status = 'submitted', submitted_at = COALESCE(submitted_at, ?), finished_at = ?, error_code = NULL,
                   error_message = 'applied by hand (marked in the web interface)', approved_by_user = 1, approval_at = ?,
                   decision_screenshot = NULL
             WHERE job_id = ? AND status IN ({marks})
            """,
            (now, now, now, job_id, *self._DECIDABLE),
        )
        self._explain_applications("job_id = ?", (job_id,))
        self._start_lifecycle(job_id)
        self.conn.commit()
        return cur.rowcount > 0

    def skip_by_hand(self, job_id: str, reason: str = "you chose to skip this posting") -> bool:
        """Never apply to this posting: a skip with a reason code is final (``is_already_submitted`` keeps it out of every queue)."""
        marks = ",".join("?" for _ in self._DECIDABLE)
        cur = self.conn.execute(
            f"UPDATE applications SET status = 'skipped', error_code = 'declined', error_message = ?, finished_at = ?, decision_screenshot = NULL "
            f"WHERE job_id = ? AND status IN ({marks})",
            (reason[:300], utc_now(), job_id, *self._DECIDABLE),
        )
        self._explain_applications("job_id = ?", (job_id,))
        self.conn.commit()
        return cur.rowcount > 0

    def retry_by_hand(self, job_id: str) -> bool:
        """Forget the parked or failed attempt so the posting is queued again (when it is still listed, the next cycle applies to it).
        The caller must have checked that an ``unconfirmed`` attempt did not go through: this would apply a second time."""
        marks = ",".join("?" for _ in self._DECIDABLE)
        cur = self.conn.execute(f"DELETE FROM applications WHERE job_id = ? AND status IN ({marks})", (job_id, *self._DECIDABLE))
        self.conn.commit()
        return cur.rowcount > 0

    # ---- Looking again at unconfirmed applications (reverify.py) -----------------

    def unconfirmed_with_checks(self) -> list[dict[str, Any]]:
        """Every unconfirmed application with its posting and how it has been re-checked so far, oldest first.

        ``misses`` counts the looks that found the posting but no sign of an application; looks that could not see the posting
        (signed out, a CAPTCHA, an error) are not held against it and do not delay the next one (``last_look``)."""
        cur = self.conn.execute(
            """
            SELECT j.id AS job_id, j.title, j.company, j.apply_url, j.source, a.ats, a.started_at, a.error_message,
                   (SELECT COUNT(*) FROM reverify_checks c WHERE c.job_id = j.id AND c.result = 'not_seen') AS misses,
                   (SELECT MAX(c.checked_at) FROM reverify_checks c WHERE c.job_id = j.id AND c.result IN ('not_seen','error')) AS last_look,
                   (SELECT c.result || ': ' || COALESCE(c.note, '') FROM reverify_checks c WHERE c.job_id = j.id ORDER BY c.id DESC LIMIT 1) AS last_result
              FROM applications a JOIN jobs j ON j.id = a.job_id
             WHERE a.status = 'unconfirmed'
             ORDER BY a.started_at, j.id
            """
        )
        return [dict(row) for row in cur.fetchall()]

    def record_reverify_check(self, job_id: str, result: str, note: str = "") -> None:
        self.conn.execute(
            "INSERT INTO reverify_checks(job_id, checked_at, result, note) VALUES (?, ?, ?, ?)", (job_id, utc_now(), result, note[:300])
        )
        self.conn.commit()

    def confirm_unconfirmed(self, job_id: str, evidence: str) -> bool:
        """A later look at the posting shows it was applied to: the application is ``submitted`` after all.

        Only an ``unconfirmed`` row changes (a parked, failed or skipped one stays what it is), and nothing about the site's trust does:
        a confirmation seen after the fact says the application went through, not that the next one on that site can be left unwatched."""
        now = utc_now()
        cur = self.conn.execute(
            """
            UPDATE applications
               SET status = 'submitted', submitted_at = COALESCE(submitted_at, started_at, ?), finished_at = ?, error_message = ?
             WHERE job_id = ? AND status = 'unconfirmed'
            """,
            (now, now, ("confirmed on a later look: " + evidence)[:300], job_id),
        )
        self._explain_applications("job_id = ?", (job_id,))
        self._start_lifecycle(job_id)
        self.conn.commit()
        return cur.rowcount > 0

    # ---- Site trust & probation -----------------------------------------------

    def site_is_trusted(self, site_key: str, clean_needed: int = 3) -> bool:
        """Trusted = approved by you, or one application there was confirmed, or enough clean runs (0 disables that route)."""
        row = self.conn.execute("SELECT approved, confirmed_submissions FROM site_trust WHERE site_key = ?", (site_key,)).fetchone()
        if row and (row["approved"] or row["confirmed_submissions"] > 0):
            return True
        if clean_needed <= 0:
            return False
        clean = self.conn.execute("SELECT COUNT(*) FROM site_clean_runs WHERE site_key = ?", (site_key,)).fetchone()[0]
        return clean >= clean_needed

    def record_clean_run(self, site_key: str, job_id: str, clean_needed: int = 3) -> bool:
        """Note that this site type was filled in cleanly for ``job_id``. True when that made it trusted for the first time."""
        was_trusted = self.site_is_trusted(site_key, clean_needed)
        self.conn.execute("INSERT OR IGNORE INTO site_clean_runs(site_key, job_id, run_at) VALUES (?, ?, ?)", (site_key, job_id, utc_now()))
        self.conn.commit()
        return not was_trusted and self.site_is_trusted(site_key, clean_needed)

    def _set_trust(self, site_key: str, approved: int) -> None:
        self.conn.execute(
            """
            INSERT INTO site_trust(site_key, approved, confirmed_submissions, updated_at) VALUES (?, ?, 0, ?)
            ON CONFLICT(site_key) DO UPDATE SET approved = excluded.approved, updated_at = excluded.updated_at
            """,
            (site_key, approved, utc_now()),
        )

    def approve_site(self, site_key: str) -> None:
        self._set_trust(site_key, 1)
        self.conn.commit()

    def revoke_site(self, site_key: str) -> None:
        """Back to probation: approval, confirmed submissions and the clean-run count are all forgotten."""
        self._set_trust(site_key, 0)
        self.conn.execute("UPDATE site_trust SET confirmed_submissions = 0 WHERE site_key = ?", (site_key,))
        self.conn.execute("DELETE FROM site_clean_runs WHERE site_key = ?", (site_key,))
        self.conn.commit()

    def record_site_submission(self, site_key: str) -> None:
        self.conn.execute(
            """
            INSERT INTO site_trust(site_key, approved, confirmed_submissions, updated_at) VALUES (?, 0, 1, ?)
            ON CONFLICT(site_key) DO UPDATE SET confirmed_submissions = confirmed_submissions + 1, updated_at = excluded.updated_at
            """,
            (site_key, utc_now()),
        )
        self.conn.commit()

    def release_probation(self, site_key: str) -> int:
        """Forget the probation parking of this site's jobs so they can be queued (and now submitted) again."""
        cur = self.conn.execute(
            """
            DELETE FROM applications
             WHERE status = 'needs_review' AND error_code = 'probation'
               AND job_id IN (SELECT job_id FROM site_clean_runs WHERE site_key = ?)
            """,
            (site_key,),
        )
        self.conn.commit()
        return cur.rowcount

    def list_sites(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT k.site_key,
                   COALESCE(t.approved, 0) AS approved,
                   COALESCE(t.confirmed_submissions, 0) AS confirmed_submissions,
                   (SELECT COUNT(*) FROM site_clean_runs c WHERE c.site_key = k.site_key) AS clean_runs,
                   (SELECT COUNT(*) FROM applications a JOIN site_clean_runs c ON c.job_id = a.job_id
                     WHERE c.site_key = k.site_key AND a.status = 'needs_review' AND a.error_code = 'probation') AS parked
              FROM (SELECT site_key FROM site_trust UNION SELECT site_key FROM site_clean_runs) k
              LEFT JOIN site_trust t ON t.site_key = k.site_key
             ORDER BY k.site_key
            """
        ).fetchall()
        return [dict(r) for r in rows]

    # ---- Model fit assessments ------------------------------------------------

    def get_fit(self, job_id: str, cache_key: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM fit_scores WHERE job_id = ? AND cache_key = ?", (job_id, cache_key)).fetchone()
        return dict(row) if row else None

    def put_fit(self, job_id: str, cache_key: str, score: float | None, verdict: str, payload: str, model: str) -> None:
        self.conn.execute(
            """
            INSERT INTO fit_scores(job_id, cache_key, score, verdict, payload, model, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id, cache_key) DO UPDATE SET
                score = excluded.score, verdict = excluded.verdict, payload = excluded.payload,
                model = excluded.model, created_at = excluded.created_at
            """,
            (job_id, cache_key, score, verdict, payload, model, utc_now()),
        )
        self.conn.commit()

    # ---- Fit vetoes: what the models decided, and what you decided over them -------

    def set_fit_override(self, job_id: str, decision: str, note: str = "") -> None:
        if decision not in ("apply", "skip"):
            raise ValueError("decision must be 'apply' or 'skip'")
        self.conn.execute(
            """
            INSERT INTO fit_overrides(job_id, decision, note, decided_at) VALUES (?, ?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET decision = excluded.decision, note = excluded.note, decided_at = excluded.decided_at
            """,
            (job_id, decision, note, utc_now()),
        )
        self.conn.commit()

    def get_fit_override(self, job_id: str) -> str | None:
        row = self.conn.execute("SELECT decision FROM fit_overrides WHERE job_id = ?", (job_id,)).fetchone()
        return row["decision"] if row else None

    # A veto that is final, one the models disagree about, or one still waiting for its second opinion.
    _FIT_REVIEW_WHERE = """
        (a.status = 'skipped' AND a.error_code = 'not_a_fit')
        OR (a.status = 'needs_review' AND a.error_code = 'fit_disagreement')
        OR (a.status = 'skipped' AND a.error_code IS NULL AND a.error_message LIKE 'fit veto not confirmed%')
    """

    def list_fit_reviews(self, job_id_prefix: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        """Postings skipped for fit (or parked because the models disagree), newest first, with the models' own words."""
        rows = self.conn.execute(
            f"""
            SELECT a.job_id, a.status, a.error_code, a.error_message, a.started_at, a.finished_at, a.attempts,
                   j.title, j.company, j.apply_url,
                   f.score, f.verdict, f.payload, f.model, o.decision AS override
              FROM applications a
              JOIN jobs j ON j.id = a.job_id
              LEFT JOIN fit_scores f ON f.job_id = a.job_id
                   AND f.created_at = (SELECT MAX(created_at) FROM fit_scores WHERE job_id = a.job_id)
              LEFT JOIN fit_overrides o ON o.job_id = a.job_id
             WHERE ({self._FIT_REVIEW_WHERE}) AND (? IS NULL OR a.job_id LIKE ? || '%')
             ORDER BY COALESCE(a.finished_at, a.started_at) DESC LIMIT ?
            """,
            (job_id_prefix, job_id_prefix, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def finalize_fit_skip(self, job_id: str, message: str) -> bool:
        """Make a fit skip permanent: a parked disagreement or a postponed veto becomes a final ``not_a_fit``."""
        cur = self.conn.execute(
            "UPDATE applications SET status = 'skipped', error_code = 'not_a_fit', error_message = ?, finished_at = ? WHERE job_id = ?",
            (message[:300], utc_now(), job_id),
        )
        self._explain_applications("job_id = ?", (job_id,))
        self.conn.commit()
        return cur.rowcount > 0

    def requeue_after_fit_decision(self, job_id: str) -> bool:
        """Forget a fit skip / fit disagreement so the posting can be queued again (it is judged again, and your override applies)."""
        cur = self.conn.execute(
            f"DELETE FROM applications WHERE job_id = ? AND ({self._FIT_REVIEW_WHERE.replace('a.', '')})", (job_id,)
        )
        self.conn.commit()
        return cur.rowcount > 0

    def close(self) -> None:
        self.conn.close()
