"""Export what the bot did RIGHT as training data for two small LoRA adapters (offline; this script trains nothing).

    python export_lora_dataset.py                       write .scratch/lora/ats_navigator.jsonl and outreach_voice.jsonl, then print counts
    python export_lora_dataset.py --out D --min 200     another folder (it must be git-ignored or outside the project); warn below 200 examples

Two datasets, chat-format JSONL ({"messages": [system, user, assistant]}), the shape most LoRA trainers read:

  * ats_navigator   one example per step the agent took in an application that was later CONFIRMED as submitted: the page (title, site,
                    its safe buttons as the numbered menu the agent builds) -> {"choice": <number>, "why": "..."}. Only confirmed runs count, so
                    the adapter learns from walks that worked; steps that stopped are left out.
  * outreach_voice  one example per recruiter note YOU approved or that was sent: job title, company and the resume lines that match the
                    posting -> the note, in your final wording (your edits are the voice to learn).

Both files contain your data (job titles, your resume lines, your notes), so they are only ever written to a git-ignored folder. Training
settings to start from: examples/lora/lora-train.example.yaml (rank 16, alpha 32, q_proj + v_proj). Serving the result: examples/lora/Modelfile.example
and a role in config.local.yaml (models.tasks.agent / models.tasks.outreach); a role whose model is missing falls back to the `llm` model.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable

NAVIGATOR_SYSTEM = (
    "You help complete a job application in a web browser. You are shown the current page and a numbered MENU of the only actions "
    "allowed. Choose the ONE action that moves the application forward, or stop. Reply with JSON only: {\"choice\": <menu number>, \"why\": \"<max 12 words>\"}"
)
VOICE_SYSTEM = (
    "You write a short, relaxed LinkedIn note from a job candidate who just applied to a recruiter. One hook tied to ONE evidence line, one "
    "easy ask, the candidate's first name. Use only facts from EVIDENCE. Reply with the note only."
)
SKIP_CATEGORIES = {"never"}


def _rows(db: Path, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)          # read-only: the daemon may be running
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, tuple(args)).fetchall()
    except sqlite3.OperationalError:                                           # an older database without that table
        return []
    finally:
        conn.close()


def _site(url: str) -> str:
    from sites import site_fingerprint

    return site_fingerprint(url)


def navigator_examples(db: Path, apps: Path) -> list[dict[str, Any]]:
    """Steps from the traces of applications that ended ``submitted`` (confirmed), as menu choices."""
    confirmed = {str(r["job_id"]) for r in _rows(db, "SELECT job_id FROM applications WHERE status = 'submitted'")}
    out: list[dict[str, Any]] = []
    for trace in sorted(apps.glob("*/trace/steps.jsonl")):
        if trace.parent.parent.name not in confirmed:
            continue
        history: list[str] = []
        for line in trace.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                step = json.loads(line)
            except ValueError:
                continue
            menu = [a.split(":", 1) for a in step.get("actions") or [] if ":" in a]
            menu = [(c, label) for c, label in menu if c not in SKIP_CATEGORIES]
            target = step.get("target")
            if step.get("decision") in ("click", "ready") and target and any(label == target for _, label in menu):
                labels = list(dict.fromkeys(label for _, label in menu))           # the agent offers each label once
                choice = labels.index(target) + 1
                listed = "\n".join(f'{i}. click "{label}"' for i, label in enumerate(labels, 1)) + f"\n{len(labels) + 1}. stop"
                so_far = "\n".join(f"- {h}" for h in history[-4:]) or "- (nothing yet)"
                user = f"PAGE: {str(step.get('title') or '')[:80]} ({_site(str(step.get('url') or ''))})\nSO FAR:\n{so_far}\n\nMENU:\n{listed}"
                why = (step.get("model_why") or [step.get("why") or ""])[0]
                out.append({"messages": [{"role": "system", "content": NAVIGATOR_SYSTEM}, {"role": "user", "content": user},
                                         {"role": "assistant", "content": json.dumps({"choice": choice, "why": str(why)[:80]})}]})
            if step.get("decision") == "fill":
                history.append("filled in the form")
            elif target:
                history.append(f'clicked "{target}"')
    return out


def voice_examples(db: Path, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Notes you approved (your wording) or that were sent, with the resume lines that match their posting."""
    from outreach import evidence_for

    rows = _rows(db, """
        SELECT q.job_title AS title, q.company, q.message_text AS text, j.description
          FROM outreach_queue q LEFT JOIN jobs j ON j.id = q.job_id
         WHERE q.state IN ('approved', 'sent')""")
    rows += _rows(db, """
        SELECT j.title, r.company, r.message_text AS text, j.description
          FROM recruiter_outreach r LEFT JOIN jobs j ON j.id = r.job_id
         WHERE r.status = 'sent' AND r.message_text NOT IN (SELECT message_text FROM outreach_queue WHERE message_text IS NOT NULL)""")
    out: list[dict[str, Any]] = []
    for r in rows:
        text = " ".join(str(r["text"] or "").split())
        if not text:
            continue
        job = {"title": r["title"] or "", "company": r["company"] or "", "description": r["description"] or ""}
        lines = "\n".join(f"- {p.shown}" for p in evidence_for(job, cfg)) or "- (none)"
        user = f"JOB: {job['title']} at {job['company']}\nEVIDENCE:\n{lines}"
        out.append({"messages": [{"role": "system", "content": VOICE_SYSTEM}, {"role": "user", "content": user},
                                 {"role": "assistant", "content": text}]})
    return out


def safe_output(out: Path, root: Path) -> bool:
    """True when ``out`` is outside the project, or a folder git ignores: these files hold your data and must never be committed."""
    out, root = out.resolve(), root.resolve()
    if root != out and root not in out.parents:
        return True
    probe = out / "probe.jsonl"
    try:
        return subprocess.run(["git", "check-ignore", "-q", str(probe)], cwd=root, capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def write_jsonl(path: Path, examples: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for ex in examples:
            fh.write(json.dumps(ex, ensure_ascii=False) + "\n")


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--db", default="")
    parser.add_argument("--apps", default="applications")
    parser.add_argument("--out", default=".scratch/lora")
    parser.add_argument("--min", type=int, default=200, help="warn when a dataset has fewer examples than this")
    args = parser.parse_args(argv)

    cfg: dict[str, Any] = {}
    if Path(args.config).is_file():
        from config_loader import load_config

        cfg = load_config(args.config)
    db = Path(args.db or (cfg.get("daemon") or {}).get("state_db", "state.db"))
    out = Path(args.out)
    if not safe_output(out, Path(__file__).resolve().parent):
        print(f"Refusing to write to {out}: these files hold your data, so the folder must be git-ignored (.scratch/) or outside the project.")
        return 2
    if not db.is_file():
        print(f"No database at {db}.")
        return 1
    sets = {"ats_navigator": navigator_examples(db, Path(args.apps)), "outreach_voice": voice_examples(db, cfg)}
    for name, examples in sets.items():
        write_jsonl(out / f"{name}.jsonl", examples)
        note = "" if len(examples) >= args.min else f"  (fewer than {args.min}: too few to train on yet; keep the daemon running and export again)"
        print(f"{name:15s} {len(examples):5d} example(s) -> {out / (name + '.jsonl')}{note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
