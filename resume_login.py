"""Sign in and continue: a job parked as "Waiting for login" is finished right after you sign in.

    python daemon.py --resume-login <job_id>      (or the "Sign in and continue" button in gui.bat)

When an application hits a sign-in wall (an expired LinkedIn or Handshake session, an employer portal's login), stage 3 parks it as
"Waiting for login" and keeps the page that showed the wall (login_url), where it was going (target_url) and how far it got
(checkpoint_step). Continuing it:

  1. opens the bot's own browser profile on that sign-in page and waits while you sign in (your password goes into the site, never here);
  2. then runs THAT ONE JOB through the normal stage 3, from its posting: dry run, probation and the submit gate all still apply, and the
     answers are filled in again from your facts (most application forms do not keep a half-filled step across a sign-in).

Only one program may use the browser profile at a time, so this refuses while the daemon runs (stop it, or use the GUI button, which
stops and restarts it for you). The address opened is always the one stored for the job, and only an http(s) one.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from decisions import explain

WAITING_WHERE = "a.status = 'skipped' AND a.error_code IS NULL AND a.error_message LIKE 'Login required%'"
HEARTBEAT_EVERY_S = 20.0           # the daemon lock counts as abandoned after 2 minutes without a heartbeat


class HeldLock:
    """Hold the daemon lock (so no daemon opens the shared browser profile) for as long as signing in and the job take, refreshing its
    heartbeat from a thread with its own connection: a slow sign-in (two-factor, a code by email) must not let a daemon take it over.
    ``with HeldLock(db) as held:`` -- ``held`` is False when a running daemon has it."""

    def __init__(self, db_path: str | Path, every: float = HEARTBEAT_EVERY_S):
        self.db_path, self.every, self.pid = Path(db_path), every, os.getpid()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.held = False

    def __enter__(self) -> bool:
        from state import StateStore

        store = StateStore(self.db_path)
        try:
            self.held = store.acquire_lock(pid=self.pid)
        finally:
            store.close()
        if self.held:
            self._thread = threading.Thread(target=self._beat, name="resume-login-heartbeat", daemon=True)
            self._thread.start()
        return self.held

    def _beat(self) -> None:
        from state import StateStore

        store = StateStore(self.db_path)
        try:
            while not self._stop.wait(self.every):
                try:
                    if not store.heartbeat(pid=self.pid):
                        return                                   # someone else holds it now: nothing left to keep fresh
                except Exception:
                    pass                                         # a busy database: try again at the next beat
        finally:
            store.close()

    def __exit__(self, *_exc: Any) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        if self.held:
            from state import StateStore

            store = StateStore(self.db_path)
            try:
                store.release_lock(pid=self.pid)
            finally:
                store.close()


def load_profile(profile_path: str | Path) -> dict[str, Any] | None:
    """profile.json, or None when there is none yet (the daemon generates it on its first run)."""
    path = Path(profile_path)
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def web_address(url: Any) -> str:
    """``url`` when it is a plain http(s) address without credentials in it, else ""."""
    text = str(url or "").strip()
    try:
        parsed = urlparse(text)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        return ""
    return text


def waiting(store: Any) -> list[dict[str, Any]]:
    """Applications parked at a sign-in wall, newest first."""
    rows = store.conn.execute(f"""
        SELECT a.job_id, a.login_url, a.target_url, a.checkpoint_step, a.finished_at, j.title, j.company, j.apply_url
          FROM applications a LEFT JOIN jobs j ON j.id = a.job_id
         WHERE {WAITING_WHERE} ORDER BY COALESCE(a.finished_at, a.started_at) DESC""").fetchall()
    return [dict(r) for r in rows]


def ticket(store: Any, job_id: str) -> dict[str, Any]:
    """What continuing ``job_id`` needs: the posting, the sign-in page to open and where to go after it. ValueError when the job is
    not waiting for a sign-in (applied, parked for something else, or unknown): only those are ever continued."""
    row = store.conn.execute(f"""
        SELECT a.job_id, a.login_url, a.target_url, a.checkpoint_step FROM applications a WHERE a.job_id = ? AND {WAITING_WHERE}""",
                             (str(job_id),)).fetchone()
    job = store.conn.execute("SELECT * FROM jobs WHERE id = ?", (str(job_id),)).fetchone() if row else None
    if row is None or job is None:
        raise ValueError(f"{job_id} is not waiting for a sign-in")
    job = dict(job)
    target = web_address(row["target_url"]) or web_address(job.get("apply_url"))
    if not target:
        raise ValueError(f"{job_id} has no web address to continue to")
    return {"job": job, "login_url": web_address(row["login_url"]) or target, "target_url": target, "step": row["checkpoint_step"] or ""}


def continue_job(cfg: dict[str, Any], profile: dict[str, Any], store: Any, job_id: str, *, interactive: bool | None = None) -> str:
    """Run that one job through the normal stage 3, right now. Returns the plain-language outcome.

    ``interactive`` False (the GUI's window): nobody can answer assisted mode's "Submit?" at a terminal, so in that mode the job is
    not run at all and stays waiting for a sign-in (your session is saved) instead of being filled in and parked unsent."""
    from stage3_apply.run import resolve_mode, stage3_run

    t = ticket(store, job_id)
    if interactive is False and resolve_mode(profile, cfg.get("stage3") or {}) == "assisted":
        return ("Not continued: assisted mode asks you to approve each submit at a terminal. Your sign-in is saved; run "
                f"python daemon.py --resume-login {job_id} in a terminal")
    job = {**t["job"], "apply_url": t["target_url"]}

    def state_of_row() -> tuple:
        row = store.conn.execute("SELECT status, attempts, started_at, finished_at FROM applications WHERE job_id = ?", (job_id,)).fetchone()
        return tuple(row) if row else ()

    before = state_of_row()
    run_id = store.start_run("stage3", "resume-login", None)
    try:
        stage3_run([job], profile, state=store, run_id=run_id, config=cfg, interactive=interactive)
        store.finish_run(run_id, "completed")
    except Exception as e:
        store.finish_run(run_id, "failed", error=str(e)[:300])
        raise
    if state_of_row() == before:                                  # stage 3 never opened an attempt: say why, not "Waiting for login"
        mode = str(profile.get("mode") or (cfg.get("stage3") or {}).get("mode") or "")
        if mode == "dry_run":
            return "Dry run: nothing was sent or recorded"
        return ("Not attempted this time (a daily or per-site limit, or it was handled meanwhile); it stays waiting for a sign-in — "
                "your session is saved, so the next cycle applies to it")
    row = store.conn.execute("SELECT status, error_code, error_message FROM applications WHERE job_id = ?", (job_id,)).fetchone()
    return explain(row["status"], row["error_code"], row["error_message"]) if row else "Nothing was recorded"


def _open_and_wait(url: str, *, cfg: dict[str, Any]) -> None:
    from daemon import open_login_session

    browser = cfg.get("browser") or {}
    open_login_session(url=url, user_data_dir=browser.get("user_data_dir", "./.browser_profile"), browser_type=browser.get("type", "firefox"))


def cli(db_path: str | Path, job_id: str, *, cfg: dict[str, Any], profile: dict[str, Any],
        open_browser: Callable[..., None] = _open_and_wait) -> int:
    """``python daemon.py --resume-login <job_id>``: sign in in the bot's browser (Enter when done), then continue that job."""
    from state import StateStore

    store = StateStore(db_path)
    try:
        try:
            t = ticket(store, job_id)
        except ValueError as e:
            print(f"Not continued: {e}. Jobs waiting for a sign-in: " + (", ".join(w["job_id"] for w in waiting(store)) or "none"))
            return 1
        with HeldLock(db_path) as held:
            if not held:
                print("The daemon is running and uses the same browser. Stop it first (setup.bat -Stop), or use \"Sign in and continue\" in gui.bat.")
                return 1
            print(f"Opening the sign-in page for {t['job'].get('title')} @ {t['job'].get('company')}: {t['login_url']}")
            open_browser(t["login_url"], cfg=cfg)
            print("Continuing the application" + (f" (it had reached: {t['step']})" if t["step"] else "") + " ...")
            try:
                print(f"Result: {continue_job(cfg, profile, store, job_id)}")
            except ValueError as e:                               # applied, skipped or parked meanwhile (from the GUI, say)
                print(f"Not continued: {e}. Your sign-in is saved.")
                return 1
        return 0
    finally:
        store.close()


def continue_in_project(root: str | Path, db_path: str | Path, job_id: str) -> str:
    """For the GUI's sign-in window: after you clicked "Save and close", continue the job (the worker is stopped meanwhile)."""
    from config_loader import load_config
    from state import StateStore

    root = Path(root)
    profile = load_profile(root / "profile.json")
    if profile is None:
        return "Not continued: profile.json is missing (the daemon creates it on its first run); your sign-in is saved."
    cfg = load_config(root / "config.yaml") if (root / "config.yaml").is_file() else {}
    store = StateStore(db_path)
    try:
        with HeldLock(db_path) as held:
            if not held:
                return "Not continued: the daemon started again meanwhile; the job stays waiting for a sign-in."
            cwd = os.getcwd()
            os.chdir(root)                                   # applications/<job> and the browser profile are relative to the project
            try:
                return continue_job(cfg, profile, store, job_id, interactive=False)     # a window, not a terminal: nobody to ask
            except ValueError as e:
                return f"Not continued: {e}."
            finally:
                os.chdir(cwd)
    finally:
        store.close()


if __name__ == "__main__":
    print("Use: python daemon.py --resume-login <job_id>", file=sys.stderr)
    raise SystemExit(2)
