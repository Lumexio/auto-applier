"""Small helpers shared by the Langflow components (langflow_components.py) and their tests. No Langflow import here.

The components run inside Langflow, started from the project folder (or with AUTO_APPLIER_HOME pointing at it). They read the same
config the daemon reads (config.yaml + config.local.yaml) so a run from the flow honours every setting: dry run, probation, the fit
gate, the agent's limits, answers, attempts. Anything that opens the bot's browser takes the daemon lock first (``browser_lock``),
so the flow never shares the browser profile with a running daemon.
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


def project_root() -> Path:
    """AUTO_APPLIER_HOME when set, else the working folder (Langflow is started from the project folder)."""
    home = os.environ.get("AUTO_APPLIER_HOME")
    return Path(home).resolve() if home else Path.cwd().resolve()


def project_config() -> dict[str, Any]:
    """config.yaml merged with config.local.yaml, exactly as the daemon loads it ({} when there is none)."""
    root = project_root()
    if not (root / "config.yaml").is_file():
        return {}
    from config_loader import load_config

    return load_config(root / "config.yaml")


def state_db_path(cfg: dict[str, Any] | None = None) -> Path:
    cfg = cfg if cfg is not None else project_config()
    return project_root() / str((cfg.get("daemon") or {}).get("state_db", "state.db"))


def payload(value: Any) -> Any:
    """What a Langflow Data/JSON object carries (``.data``), or the value itself."""
    return getattr(value, "data", value)


def jobs_of(value: Any) -> list[dict[str, Any]]:
    """The job list in an upstream node's output ({"jobs": [...]}, a bare list, or nothing)."""
    value = payload(value)
    if isinstance(value, dict):
        value = value.get("jobs", [])
    return [j for j in value if isinstance(j, dict)] if isinstance(value, list) else []


def profile_of(value: Any) -> dict[str, Any]:
    """The profile from an upstream node, else profile.json, else {} (never generated implicitly here)."""
    value = payload(value)
    if isinstance(value, dict) and value:
        return value
    path = project_root() / "profile.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


@contextmanager
def open_store(cfg: dict[str, Any] | None = None) -> Iterator[Any]:
    """The state database (migrated in place on open, like every other entry point), closed afterwards."""
    from state import StateStore

    store = StateStore(state_db_path(cfg))
    try:
        yield store
    finally:
        store.close()


@contextmanager
def browser_lock(cfg: dict[str, Any] | None = None) -> Iterator[bool]:
    """Hold the daemon lock (with a heartbeat) while a node uses the bot's browser. Yields False when the daemon is running: the
    caller must then not open the browser (one browser profile, one user at a time)."""
    from resume_login import HeldLock

    with HeldLock(state_db_path(cfg)) as held:
        yield held


DAEMON_RUNNING = ("The daemon is running and owns the bot's browser. Stop it first (setup.bat -StopDaemon, or Stop in gui.bat), "
                  "then run this node again.")


def outcomes(store: Any, job_ids: list[str]) -> list[dict[str, Any]]:
    """Each job's application row in plain language: status, why, and the picture of that attempt."""
    from decisions import explain

    out = []
    for job_id in job_ids:
        row = store.conn.execute(
            "SELECT a.status, a.error_code, a.error_message, a.decision_reason, a.decision_screenshot, j.title, j.company "
            "FROM applications a LEFT JOIN jobs j ON j.id = a.job_id WHERE a.job_id = ?", (job_id,)).fetchone()
        if row is None:
            out.append({"job_id": job_id, "status": "not attempted", "reason": "Not attempted (dry run, a limit, or filtered out)"})
            continue
        out.append({"job_id": job_id, "title": row["title"], "company": row["company"], "status": row["status"],
                    "reason": row["decision_reason"] or explain(row["status"], row["error_code"], row["error_message"]),
                    "screenshot": row["decision_screenshot"] or ""})
    return out
