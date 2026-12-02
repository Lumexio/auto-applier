"""What happened after you applied: replies, interviews, offers and rejections, each with a dated note.

Every confirmed application starts at "submitted". Move it on as things happen; every move and note is kept with its date, and a
move backwards (a correction) is just another dated entry:

    python tracker.py status <job> interview --note "Technical screen Friday 10am"
    python tracker.py note <job> "Sent the take-home"
    python tracker.py show <job>                  the whole history of one application
    python tracker.py list [--stage interview]    applications and where they stand, most recently updated first
    python tracker.py funnel                      how many stand at each stage

Stages: submitted, replied, interview, rejected, offer. <job> is the job id shown by ``list``; the first few characters are enough.
The web interface (gui.bat) has the same buttons on each applied job.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from state import LIFECYCLE_STAGES


def _find(store: Any, prefix: str) -> dict[str, Any] | None:
    """The one submitted application whose job id is, or starts with, ``prefix``; prints why not and returns None otherwise."""
    rows = store.lifecycle_jobs(job_prefix=prefix)
    exact = [r for r in rows if r["job_id"] == prefix]
    rows = exact or rows
    if not rows:
        print(f"No submitted application with a job id starting '{prefix}'. See: python tracker.py list")
        return None
    if len(rows) > 1:
        print(f"'{prefix}' matches {len(rows)} applications; give more of the id:")
        for r in rows[:10]:
            print(f"  {r['job_id']:24s} {r['title'] or '?'} @ {r['company'] or '?'}")
        return None
    return rows[0]


def _who(row: dict[str, Any]) -> str:
    return f"{row.get('title') or '(unknown job)'} @ {row.get('company') or '?'}"


def _day(ts: str | None) -> str:
    return (ts or "")[:16].replace("T", " ")


def main(argv: list[str] | None = None) -> int:
    from state import StateStore  # imported here so `import tracker` stays light

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default="config.yaml")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_status = sub.add_parser("status", help="move an application to a stage")
    p_status.add_argument("job")
    p_status.add_argument("stage", choices=LIFECYCLE_STAGES)
    p_status.add_argument("--note", default="")
    p_note = sub.add_parser("note", help="add a dated note without changing the stage")
    p_note.add_argument("job")
    p_note.add_argument("text")
    sub.add_parser("show", help="the history of one application").add_argument("job")
    sub.add_parser("list", help="applications and where they stand").add_argument("--stage", choices=LIFECYCLE_STAGES)
    sub.add_parser("funnel", help="how many applications stand at each stage")
    args = parser.parse_args(argv)

    cfg: dict = {}
    if Path(args.config).is_file():
        from config_loader import load_config

        cfg = load_config(args.config)
    store = StateStore(cfg.get("daemon", {}).get("state_db", "state.db"))
    try:
        if args.cmd == "funnel":
            counts = store.lifecycle_counts()
            print("After you applied:  " + "  ·  ".join(f"{stage} {counts[stage]}" for stage in LIFECYCLE_STAGES))
            return 0
        if args.cmd == "list":
            rows = store.lifecycle_jobs(stage=args.stage)
            if not rows:
                print("No submitted applications" + (f" at '{args.stage}'." if args.stage else " yet."))
                return 0
            print(f"{'job id':24s} {'stage':10s} {'last update':17s} posting")
            for r in rows:
                print(f"{r['job_id'][:24]:24s} {r['lifecycle']:10s} {_day(r['updated_at'] or r['submitted_at']):17s} {_who(r)}")
            print("\nMove one on:  python tracker.py status <job> <stage> --note \"...\"")
            return 0

        row = _find(store, args.job)
        if row is None:
            return 1
        job_id = row["job_id"]
        try:
            if args.cmd == "status":
                previous = store.set_lifecycle(job_id, args.stage, args.note)
                print(f"{_who(row)}: {previous} -> {args.stage}" + (f"  ({args.note})" if args.note else ""))
            elif args.cmd == "note":
                store.add_lifecycle_note(job_id, args.text)
                print(f"{_who(row)}: note added.")
            else:
                print(f"{_who(row)}\njob id: {job_id}   now: {row['lifecycle']}\n")
                for e in store.lifecycle_events(job_id):
                    what = e["stage"] if e["kind"] == "stage" else "note"
                    print(f"  {_day(e['occurred_at'])}  {what:10s} {e['note']}".rstrip())
        except ValueError as e:
            print(f"Not changed: {e}.")
            return 1
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
