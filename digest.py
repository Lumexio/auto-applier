"""The daily digest: what the applier did, what blocked it, what happened after you applied, and exactly what needs you.

    python digest.py                 the last 24 hours, as text
    python digest.py --days 7        the last week
    python digest.py --json          the same, as JSON (for scripts)

Four sections:
  1. Applications submitted, best matches first, each with why it ranked where it did.
  2. Jobs blocked or skipped, grouped by the plain-language reason ("Salary below minimum", "Waiting for login", "Blocked by CAPTCHA").
  3. What happened after you applied: replies, interviews, offers, rejections and your notes (python tracker.py).
  4. What needs you now, each with the command (or web page) that deals with it. This one is not limited to the window.

It only ever reads the database (a read-only connection), so it is safe to run while the daemon works. The web interface (gui.bat,
Activity tab) shows the same digest. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from decisions import explain
from resume_login import WAITING_WHERE         # the same jobs "Sign in and continue" offers (resume_login imports only the stdlib here)

MAX_DAYS = 365
TOP_MATCHES = 3
EXAMPLES = 3
BLOCKED_STATUSES = ("skipped", "failed", "needs_review", "unconfirmed", "duplicate")
WHERE_LABEL = {"applying": "while applying", "filtering": "filtered out"}
# Moves back to "submitted" are left out of section 3 together with the automatic start events (they cannot be told apart).
STAGE_WORDS = {"replied": ("reply", "replies"), "interview": ("interview", "interviews"), "rejected": ("rejection", "rejections"),
               "offer": ("offer", "offers")}


# ---- reading ---------------------------------------------------------------------------------------------------------------


def _rows(conn: sqlite3.Connection, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
    """Rows, or none when a table or column is missing (an older database the digest must still read). Any other error (a locked
    or damaged database) is raised: an empty digest must mean nothing happened, never that the database could not be read."""
    try:
        return conn.execute(sql, args).fetchall()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e) or "no such column" in str(e):
            return []
        raise


_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _clean(text: Any) -> str:
    """Scraped titles, companies, notes and questions without terminal control characters (a posting cannot rewrite your terminal)."""
    return _CONTROL.sub("", str(text or ""))


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in _rows(conn, f"PRAGMA table_info({table})")}


def _maybe(cols: set[str], alias: str, column: str) -> str:
    return f"{alias}.{column}" if column in cols else f"NULL AS {column}"


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def _who(title: Any, company: Any) -> str:
    return f"{_clean(title) or '(unknown job)'} @ {_clean(company) or '?'}"


def _domain(url: Any) -> str:
    host = urlparse(str(url or "")).netloc.lower()
    return host[4:] if host.startswith("www.") else (host or "unknown site")


def _submitted(conn: sqlite3.Connection, since: str) -> dict[str, Any]:
    jobs = _columns(conn, "jobs")
    rows = _rows(conn, f"""
        SELECT a.job_id, a.submitted_at, j.title, j.company, j.score, {_maybe(jobs, 'j', 'priority')}, {_maybe(jobs, 'j', 'rank_explanation')}
          FROM applications a LEFT JOIN jobs j ON j.id = a.job_id
         WHERE a.status = 'submitted' AND a.submitted_at >= ?
         ORDER BY COALESCE(priority, j.score, 0) DESC, a.submitted_at DESC""", (since,))
    items = [{"job_id": r["job_id"], "title": _clean(r["title"]), "company": _clean(r["company"]), "when": r["submitted_at"],
              "priority": r["priority"], "rank_explanation": _clean(r["rank_explanation"])} for r in rows]
    return {"count": len(items), "top": items[:TOP_MATCHES], "items": items}


def _blocked(conn: sqlite3.Connection, since: str) -> dict[str, Any]:
    groups: dict[tuple[str, str], dict[str, Any]] = {}

    def add(reason: str, where: str, example: str) -> None:
        g = groups.setdefault((reason, where), {"reason": reason, "where": where, "count": 0, "examples": []})
        g["count"] += 1
        if len(g["examples"]) < EXAMPLES:
            g["examples"].append(example)

    apps = _columns(conn, "applications")
    marks = ",".join("?" for _ in BLOCKED_STATUSES)
    for r in _rows(conn, f"""
            SELECT a.status, a.error_code, a.error_message, {_maybe(apps, 'a', 'decision_reason')}, j.title, j.company
              FROM applications a LEFT JOIN jobs j ON j.id = a.job_id
             WHERE a.status IN ({marks}) AND COALESCE(a.finished_at, a.started_at) >= ?
             ORDER BY COALESCE(a.finished_at, a.started_at) DESC""", (*BLOCKED_STATUSES, since)):
        add(_clean(r["decision_reason"] or explain(r["status"], r["error_code"], r["error_message"])), "applying", _who(r["title"], r["company"]))
    for r in _rows(conn, "SELECT reason, title, company FROM stage2_drops WHERE last_seen_at >= ? ORDER BY last_seen_at DESC", (since,)):
        add(_clean(r["reason"]), "filtering", _who(r["title"], r["company"]))
    ordered = sorted(groups.values(), key=lambda g: (-g["count"], g["where"], g["reason"]))
    return {"count": sum(g["count"] for g in ordered), "groups": ordered}


def _pipeline(conn: sqlite3.Connection, since: str) -> dict[str, Any]:
    rows = _rows(conn, """
        SELECT e.job_id, e.kind, e.stage, e.note, e.occurred_at, j.title, j.company
          FROM lifecycle_events e LEFT JOIN jobs j ON j.id = e.job_id
         WHERE e.occurred_at >= ? AND NOT (e.kind = 'stage' AND e.stage = 'submitted')
         ORDER BY e.occurred_at, e.id""", (since,))
    events = [{"job_id": r["job_id"], "kind": r["kind"], "stage": r["stage"], "note": _clean(r["note"]), "when": r["occurred_at"],
               "title": _clean(r["title"]), "company": _clean(r["company"])} for r in rows]
    counts: dict[str, int] = {}
    for e in events:
        if e["kind"] == "stage":
            counts[e["stage"]] = counts.get(e["stage"], 0) + 1
    return {"counts": counts, "notes": sum(1 for e in events if e["kind"] == "note"), "events": events}


def _actions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """What needs you right now (not limited to the window), each with the exact way to deal with it."""
    out: list[dict[str, Any]] = []

    def add(kind: str, count: int, label: str, command: str, items: list[str] | None = None) -> None:
        if count:
            out.append({"kind": kind, "count": count, "label": label, "command": command, "items": items or []})

    questions = _rows(conn, "SELECT question_key, MIN(question_text) AS text FROM pending_questions GROUP BY question_key ORDER BY COUNT(*) DESC, question_key")
    add("questions", len(questions), _plural(len(questions), "question") + " the forms asked", "python answers.py pending",
        [_clean(r["text"]) for r in questions[:5]])

    walls: dict[str, int] = {}
    for r in _rows(conn, f"SELECT j.apply_url FROM applications a LEFT JOIN jobs j ON j.id = a.job_id WHERE {WAITING_WHERE}"):
        walls[_domain(r["apply_url"])] = walls.get(_domain(r["apply_url"]), 0) + 1
    jobs_behind = sum(walls.values())
    add("login", jobs_behind, _plural(jobs_behind, "job") + " behind a login wall",
        'gui.bat → Activity → "Sign in and continue" on the job (or python daemon.py --resume-login <job_id>)',
        [f"{site} ({_plural(n, 'job')})" for site, n in sorted(walls.items(), key=lambda kv: (-kv[1], kv[0]))])

    def count(sql: str) -> int:
        rows = _rows(conn, sql)
        return int(rows[0][0]) if rows else 0

    add("fit", count("SELECT COUNT(*) FROM applications WHERE status = 'needs_review' AND error_code = 'fit_disagreement'"),
        "", "python fit_review.py list")
    add("outreach", count("SELECT COUNT(*) FROM outreach_queue WHERE state = 'awaiting'"), "", "python outreach_queue.py list")
    add("apply_by_hand", count("SELECT COUNT(*) FROM applications WHERE status = 'needs_review' AND error_message LIKE 'no automated submit%'"),
        "", "python pending.py")
    add("verify", count("SELECT COUNT(*) FROM applications WHERE status = 'needs_review' AND error_message LIKE 'interrupted%'"),
        "", "python pending.py")
    add("probation", count("SELECT COUNT(*) FROM applications WHERE status = 'needs_review' AND error_code = 'probation'"),
        "", "python sites.py list")
    # Steps only a person can take: a code the site emailed you, an account to create on the employer's site.
    add("manual_step", count("SELECT COUNT(*) FROM applications WHERE status = 'needs_review' AND error_code IN ('verification_code', 'account_required')"),
        "", "python pending.py")
    add("assisted", count("SELECT COUNT(*) FROM applications WHERE status = 'needs_review' AND error_code = 'assisted_approval'"),
        "", "python pending.py")
    labels = {"fit": ("job", " where the fit models disagree"), "outreach": ("message", " to recruiters awaiting your OK"),
              "apply_by_hand": ("job", " to apply for by hand on the company's site"), "verify": ("job", " to check by hand (a run was cut off)"),
              "probation": ("job", " held on a site still on probation"),
              "manual_step": ("job", " waiting on a step only you can do (an emailed code, a new account)"),
              "assisted": ("job", " filled in but not sent: assisted mode had nobody to approve them")}
    for a in out:
        if a["kind"] in labels:
            noun, rest = labels[a["kind"]]
            a["label"] = _plural(a["count"], noun) + rest
    return out


def build(conn: sqlite3.Connection, now: datetime | None = None, days: int = 1) -> dict[str, Any]:
    """The digest of the last ``days`` days, as plain data (what --json prints). Reads only."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    since = (now - timedelta(days=days)).isoformat()
    conn.row_factory = sqlite3.Row
    return {
        "generated_at": now.isoformat(), "since": since, "days": days,
        "submitted": _submitted(conn, since), "blocked": _blocked(conn, since), "pipeline": _pipeline(conn, since), "actions": _actions(conn),
    }


# ---- writing ---------------------------------------------------------------------------------------------------------------


def _window(d: dict[str, Any]) -> str:
    return "last 24 hours" if d["days"] == 1 else f"last {d['days']} days"


def _stamp(ts: str | None) -> str:
    return (ts or "")[:16].replace("T", " ")


def _pipeline_words(p: dict[str, Any]) -> str:
    parts = [_plural(n, *STAGE_WORDS.get(stage, (stage, stage))) for stage, n in p["counts"].items()]
    if p["notes"]:
        parts.append(_plural(p["notes"], "note"))
    return ", ".join(parts) or "nothing new"


def format_text(d: dict[str, Any]) -> str:
    s, b, p = d["submitted"], d["blocked"], d["pipeline"]
    out = [f"DIGEST · {_window(d)} (since {_stamp(d['since'])} UTC)", ""]

    out.append(f"1. Applications submitted: {s['count']}")
    if s["top"]:
        out.append("   Top matches:")
        out += [f"   • {_who(x['title'], x['company'])}" + (f" — {x['rank_explanation']}" if x["rank_explanation"] else "") for x in s["top"]]
        if s["count"] > len(s["top"]):
            out.append(f"   … and {s['count'] - len(s['top'])} more")

    out += ["", f"2. Blocked or skipped: {b['count']}"]
    for g in b["groups"]:
        out.append(f"   • {g['reason']} ×{g['count']} ({WHERE_LABEL.get(g['where'], g['where'])}) — {', '.join(g['examples'])}"
                   + (", …" if g["count"] > len(g["examples"]) else ""))

    out += ["", f"3. After you applied: {_pipeline_words(p)}"]
    for e in p["events"]:
        what = e["stage"] if e["kind"] == "stage" else "note"
        out.append(f"   {_stamp(e['when'])}  {what:<10} {_who(e['title'], e['company'])}" + (f" — {e['note']}" if e["note"] else ""))

    out += ["", "4. Needs you:"]
    if not d["actions"]:
        out.append("   Nothing is waiting for you.")
    for a in d["actions"]:
        out.append(f"   • {a['label']} — {a['command']}")
        out += [f"       - {item}" for item in a["items"]]
    return "\n".join(out)


def summary_line(d: dict[str, Any]) -> str:
    """One line for pending.py: the window's numbers and where the rest is."""
    updates = len(d["pipeline"]["events"])
    return (f"{_window(d)}: {d['submitted']['count']} submitted · {d['blocked']['count']} blocked or skipped · "
            f"{_plural(updates, 'update')} after applying   (python digest.py)")


# ---- the command -----------------------------------------------------------------------------------------------------------


def _days(text: str) -> int:
    try:
        n = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("a whole number of days") from None
    if not 1 <= n <= MAX_DAYS:
        raise argparse.ArgumentTypeError(f"between 1 and {MAX_DAYS}")
    return n


def open_read_only(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True, timeout=3)     # as_uri: a '#' or '?' in the path is escaped
    conn.execute("PRAGMA query_only = ON")
    return conn


def main(argv: list[str] | None = None, now: datetime | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--days", type=_days, default=1, help="how many days back (default 1: the last 24 hours)")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    parser.add_argument("--config", default="config.yaml")
    args = parser.parse_args(argv)

    cfg: dict = {}
    if Path(args.config).is_file():
        from config_loader import load_config

        cfg = load_config(args.config)
    db = Path((cfg.get("daemon") or {}).get("state_db", "state.db"))
    if not db.is_file():
        print(f"No {db} yet: the daemon has never run in this folder.")
        return 1
    try:
        conn = open_read_only(db)
        try:
            d = build(conn, now=now, days=args.days)
        finally:
            conn.close()
    except sqlite3.Error as e:
        print(f"Could not read {db}: {e}. Try again in a moment.")
        return 1
    print(json.dumps(d, indent=2, ensure_ascii=False) if args.json else format_text(d))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
