"""Training data for LoRA adapters, exported only from what worked, only into ignored folders; and a fine-tuned model is just a role
that falls back to the plain model until it exists. Fictional data, no network, no model."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import export_lora_dataset as export
import llm_client
from state import StateStore
from tests.test_p0_safety import save_job, tmp_cwd
from tests.test_p10_evidence import Sources

STEPS = [
    {"step": 1, "url": "https://boards.greenhouse.io/acme/jobs/1", "title": "Backend Engineer", "actions": ["never:Delete account", "apply:Apply now", "other:Share"],
     "decision": "click", "target": "Apply now", "why": "start the application", "model_why": []},
    {"step": 2, "url": "https://boards.greenhouse.io/acme/jobs/1", "title": "Apply", "actions": ["next:Next"], "decision": "fill", "target": None, "why": "fill"},
    {"step": 3, "url": "https://boards.greenhouse.io/acme/jobs/1", "title": "Apply", "actions": ["back:Back", "next:Next", "other:Let's go!"],
     "decision": "click", "target": "Let's go!", "why": "the model chose this in every menu order", "model_why": ["starts step two"]},
]


def history(tmp: Path) -> Path:
    store = StateStore(tmp / "s.db")
    rid = store.start_run("stage3", "h", "p")
    for jid, status in (("ok1", "submitted"), ("bad1", "failed"), ("unc1", "unconfirmed")):
        save_job(store, rid, jid, f"https://boards.greenhouse.io/acme/jobs/{jid}")
        with store.transaction(jid, rid, "autonomous") as tx:
            tx.mark(status)
        trace = tmp / "applications" / jid / "trace"
        trace.mkdir(parents=True)
        (trace / "steps.jsonl").write_text("\n".join(json.dumps(s) for s in STEPS) + "\nnot json\n", encoding="utf-8")
    store.conn.execute("UPDATE jobs SET description = 'order tracking services in Python and PostgreSQL' WHERE id = 'ok1'")
    for n, (state, text) in enumerate((("approved", "Hi Dana, I built an order tracking service. Open to a chat? Alex"),
                                       ("awaiting", "never approved"), ("rejected", "turned down"))):
        store.conn.execute(
            "INSERT INTO outreach_queue(job_id, company, job_title, recruiter_name, recruiter_url, drafted_text, message_text, state, created_at) "
            "VALUES ('ok1', 'Acme', 'Backend Engineer', 'Dana', ?, 'draft', ?, ?, '2026-01-01')", (f"https://www.linkedin.com/in/d{n}-demo", text, state))
    store.conn.commit()
    store.close()
    return tmp / "s.db"


def test_only_steps_of_confirmed_applications_become_menu_choices_the_agent_would_have_seen():
    with tmp_cwd() as tmp:
        db = history(tmp)
        examples = export.navigator_examples(db, tmp / "applications")
        assert len(examples) == 2, "one confirmed application, two click steps; failed and unconfirmed runs teach nothing"
        first, third = (json.loads(e["messages"][2]["content"]) for e in examples)
        user = examples[0]["messages"][1]["content"]
        assert "Delete account" not in user, "a never-offered button never appears in a menu"
        assert '1. click "Apply now"' in user and "3. stop" in user and "(greenhouse)" in user and first["choice"] == 1
        assert third == {"choice": 3, "why": "starts step two"}, "the model's own reason wins over the generic one"
        assert 'clicked "Apply now"' in examples[1]["messages"][1]["content"] and "filled in the form" in examples[1]["messages"][1]["content"]


def test_only_notes_you_approved_become_voice_examples_with_their_resume_lines():
    with tmp_cwd() as tmp, Sources() as src:
        db = history(tmp)
        examples = export.voice_examples(db, src.cfg)
        assert [e["messages"][2]["content"] for e in examples] == ["Hi Dana, I built an order tracking service. Open to a chat? Alex"]
        assert "order tracking" in examples[0]["messages"][1]["content"] and "EVIDENCE" in examples[0]["messages"][1]["content"]


def test_the_files_are_written_only_where_git_ignores_them_and_small_sets_are_flagged():
    root = Path(export.__file__).resolve().parent
    assert export.safe_output(root / ".scratch" / "lora", root)
    assert not export.safe_output(root / "examples" / "lora", root), "a tracked folder would publish your data"
    with tmp_cwd() as tmp:
        history(tmp)
        out = io.StringIO()
        with redirect_stdout(out):
            code = export.main(["--config", "none.yaml", "--db", str(tmp / "s.db"), "--apps", str(tmp / "applications"), "--out", str(tmp / "out")])
        assert code == 0 and (tmp / "out" / "ats_navigator.jsonl").read_text(encoding="utf-8").count("\n") == 2
        assert "too few to train on" in out.getvalue()
        with redirect_stdout(io.StringIO()):
            assert export.main(["--config", "none.yaml", "--db", str(tmp / "s.db"), "--out", str(root / "examples" / "lora")]) == 2


def test_a_fine_tuned_model_is_a_role_that_falls_back_to_the_plain_model_until_it_exists():
    config = {"llm": {"model": "qwen2.5:7b", "endpoint": "http://127.0.0.1:11434/v1"},
              "models": {"roles": {"voice": {"model": "qwen2.5-7b-outreach"}}, "tasks": {"outreach": "voice"}}}
    with patch("llm_client.check_health", return_value=(False, "model 'qwen2.5-7b-outreach' not found")):
        lines = llm_client.probe_roles(config)
    assert "NOT available" in lines[0] and "qwen2.5:7b" in lines[0]
    assert llm_client.for_task(llm_client.build_llm_cfg(config), "outreach")["model"] == "qwen2.5:7b"

    config["models"]["roles"]["voice"]["available"] = True
    routed = llm_client.for_task(llm_client.build_llm_cfg(config), "outreach")
    assert routed["model"] == "qwen2.5-7b-outreach" and routed["fallback"]["model"] == "qwen2.5:7b"
    asked = []

    def once(cfg, *a):
        asked.append(cfg["model"])
        if cfg["model"] != "qwen2.5:7b":
            raise llm_client.LLMError("model is loading")
        return {"note": "ok", "quote": ""}

    with patch("llm_client._chat_json_once", side_effect=once):
        assert llm_client.chat_json(routed, "s", "u") == {"note": "ok", "quote": ""}
    assert asked == ["qwen2.5-7b-outreach", "qwen2.5:7b"], "a failing adapter model is retried once on the plain model"


def test_the_examples_are_tracked_templates_with_the_planned_settings():
    root = Path(export.__file__).resolve().parent / "examples" / "lora"
    train = (root / "lora-train.example.yaml").read_text(encoding="utf-8")
    assert "r: 16" in train and "alpha: 32" in train and "[q_proj, v_proj]" in train
    assert "num_ctx 4096" in (root / "Modelfile.example").read_text(encoding="utf-8")
