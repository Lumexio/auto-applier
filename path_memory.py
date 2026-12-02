"""Reusable application paths: the steps that worked on a site, replayed first next time (no model calls), with site-change detection.

A path is the list of steps the agent took on one employer's application system (ATS) up to the point where it stood in front of the
final submit button, remembered only after that application was CONFIRMED submitted. Each step is plain data:

    {"do": "fill"}                                            answer the questions on the page (from your facts, as always)
    {"do": "click", "category": "apply", "label": "Apply manually"}

Never stored and never replayed: the submit itself (pressing it stays stage 3's gated decision), a CSS selector, a URL, or anything else
a page could use as code. Replay only presses a button that the page-reading code classified as a safe forward step *and* whose label
is the same; the first step that no longer matches is a site change ("path drift"): it is logged (event ``path_drift_detected``,
``drift_count``) and the bounded agent carries on from that page. The stored path is replaced only when that new walk is confirmed too.

Table ``site_paths`` (state.db): signature (ATS fingerprint + employer), steps (JSON), success_count, drift_count, last_verified_at.
"""

from __future__ import annotations

import json
import re
from typing import Any

from sites import site_fingerprint

MAX_STEPS = 40
MAX_LABEL = 80
REPLAYABLE = ("apply", "next", "review", "other")      # forward steps only: never "submit", never cookie banners, uploads or "back"


def key_for(job: dict[str, Any], url: str) -> str:
    """Which stored path applies: the application system (greenhouse, workday, or the employer's own host) and the employer.
    "" (no path is read or kept) when either is unknown: one path must never be shared by every employer on an ATS."""
    employer = re.sub(r"\s+", " ", str(job.get("company_norm") or job.get("company") or "").strip().lower())[:120]
    site = site_fingerprint(url)
    if not employer or not site or site == "unknown":
        return ""
    return f"{site}|{employer}"


def clean(steps: Any) -> list[dict[str, str]]:
    """Only well-formed, replayable steps survive (also applied to what is read back from the database)."""
    out: list[dict[str, str]] = []
    for step in steps if isinstance(steps, list) else []:
        if not isinstance(step, dict):
            continue
        if step.get("do") == "fill":
            out.append({"do": "fill"})
        elif step.get("do") == "click" and step.get("category") in REPLAYABLE and str(step.get("label") or "").strip():
            out.append({"do": "click", "category": str(step["category"]), "label": " ".join(str(step["label"]).split())[:MAX_LABEL]})
        if len(out) >= MAX_STEPS:
            break
    return out


def row(store: Any, key: str) -> dict[str, Any] | None:
    found = store.conn.execute("SELECT * FROM site_paths WHERE signature = ?", (key,)).fetchone()
    return dict(found) if found else None


def load(store: Any, key: str) -> list[dict[str, str]] | None:
    """The stored path for ``key`` (cleaned), or None when there is none."""
    found = row(store, key)
    if found is None:
        return None
    try:
        return clean(json.loads(found["steps"] or "[]"))
    except ValueError:
        return []


def save(store: Any, key: str, steps: Any) -> None:
    """Remember the path of a CONFIRMED submission: the same path counts one more success, a different one replaces it."""
    from state import utc_now

    steps = clean(steps)
    if not key or not steps:
        return
    text, now = json.dumps(steps, ensure_ascii=False), utc_now()
    store.conn.execute(
        """
        INSERT INTO site_paths(signature, steps, success_count, drift_count, last_verified_at, updated_at) VALUES (?, ?, 1, 0, ?, ?)
        ON CONFLICT(signature) DO UPDATE SET
            success_count = CASE WHEN site_paths.steps = excluded.steps THEN site_paths.success_count + 1 ELSE 1 END,
            steps = excluded.steps, last_verified_at = excluded.last_verified_at, updated_at = excluded.updated_at
        """,
        (key, text, now, now),
    )
    store.conn.commit()


def note_drift(store: Any, key: str, job_id: str | None, detail: str) -> None:
    """The site no longer looks like the stored path: count it and log it. The path itself is only replaced by a confirmed new walk."""
    store.conn.execute("UPDATE site_paths SET drift_count = drift_count + 1 WHERE signature = ?", (key,))
    store.conn.commit()
    store.log_event("WARN", "stage3", "path_drift_detected", json.dumps({"signature": key, "detail": detail[:300]}), job_id=job_id)
