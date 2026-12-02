"""Slice 2, phase D: reusable application paths and site-change (drift) detection.

A walk that ended in a confirmed submission is remembered per ATS and employer as plain steps ({"do": "fill"} or {"do": "click",
"category", "label"}). The next application there replays it first, without asking the model; the first step that no longer matches flags
``path_drift_detected`` and the bounded agent carries on from that page. The stored path changes only after a new confirmed submission.
Never stored or replayed: a submit, a selector, or anything a page could use as code. Offline: stub pages.
"""

from __future__ import annotations

from unittest.mock import patch

import path_memory
from agent import ApplyAgent
from form_questions import Question
from page_state import build_snapshot
from stage3_apply.ats_handlers.agent_handler import AgentHandler
from state import StateStore
from tests.test_p3_agent import JOB, ScriptedModel, raw_frame, showing


def landing(*labels, title="Backend Engineer at Acme"):
    return build_snapshot([raw_frame(text="Join us", title=title, actions=[(lbl, False) for lbl in labels])], [])


FORM = build_snapshot([raw_frame(text="Apply", title="Application", actions=[("Submit application", True)])],
                      [Question(1, "text", "Name", value="Alex")])


class SeqStub:
    """A session that shows page N after N clicks."""

    def __init__(self, *pages):
        self.pages, self.clicks = list(pages), []

    def current_url(self):
        return "https://careers.acme.com/jobs/1"

    def click_action(self, action):
        self.clicks.append(action.label)

    def wait_for_timeout(self, ms):
        pass

    def screenshot(self):
        return b""

    def snap(self, _session=None):
        return self.pages[min(len(self.clicks), len(self.pages) - 1)]


def run_agent(stub, path=None, model=None):
    agent = ApplyAgent(stub, {}, JOB, solve=lambda: None, cfg={"consensus": 2}, path=path)
    with showing(stub), patch("agent.chat_json", model or ScriptedModel()):
        result = agent.run()
    return agent, result


def no_model(*_a, **_k):
    raise AssertionError("a replayed step must not ask the model")


# ---- record and replay ------------------------------------------------------------------------------------------------------


def test_a_walk_is_recorded_and_the_next_one_replays_it_without_the_model():
    stub = SeqStub(landing("Apply now", "Apply manually"), FORM)
    model = ScriptedModel(wants="manually")
    agent, done = run_agent(stub, model=model)
    assert done.ready and stub.clicks == ["Apply manually"] and model.menus                    # the first time the model chose
    assert agent.walked == [{"do": "click", "category": "apply", "label": "Apply manually"}]

    again = SeqStub(landing("Apply now", "Apply manually"), FORM)
    replayed, done = run_agent(again, path=agent.walked, model=no_model)
    assert done.ready and again.clicks == ["Apply manually"] and not replayed.drifted
    assert done.submit.label == "Submit application" and "Submit application" not in again.clicks   # the submit is never replayed


def test_a_changed_site_is_detected_and_the_bounded_agent_finishes_from_there():
    changed = SeqStub(landing("Apply now", "Start your application"), FORM)
    agent, done = run_agent(changed, path=[{"do": "click", "category": "apply", "label": "Apply manually"}],
                            model=ScriptedModel(wants="Start"))
    assert done.ready and changed.clicks == ["Start your application"]
    assert agent.drifted and 'expected "Apply manually"' in agent.drift_detail
    assert agent.walked == [{"do": "click", "category": "apply", "label": "Start your application"}]   # what gets stored if it is confirmed


def test_two_buttons_with_the_same_label_are_never_guessed_between():
    """A careers page with an "Apply" link per role: the stored "Apply" could be any of them."""
    many = build_snapshot([raw_frame(text="Open roles", title="Careers", actions=[("Apply now", False), ("Apply now", False)])], [])
    many.actions[1].href = "https://careers.acme.com/jobs/2"
    stub = SeqStub(many, FORM)
    agent = ApplyAgent(stub, {}, JOB, solve=lambda: None, cfg={"consensus": 2},
                       path=[{"do": "click", "category": "apply", "label": "Apply now"}])
    with showing(stub), patch("agent.chat_json", ScriptedModel(always=1)):
        try:
            agent.run()
        except Exception:
            pass
    assert agent.drifted and "Apply now" in agent.drift_detail                               # not replayed: the policy decides (and may stop)


def test_replay_never_presses_an_unknown_button_beside_form_fields_and_fills_and_readies_first():
    send_on_form = build_snapshot([raw_frame(text="Apply", title="Form", actions=[("Send it", True)])],
                                  [Question(1, "text", "Name", value="Alex")])
    stub = SeqStub(send_on_form, FORM)
    agent = ApplyAgent(stub, {}, JOB, solve=lambda: None, cfg={"consensus": 2}, path=[{"do": "click", "category": "other", "label": "Send it"}])
    with showing(stub), patch("agent.chat_json", no_model):
        try:
            agent.run()
        except Exception:
            pass
    assert stub.clicks == [] and agent.drifted                                               # "Send it" beside a form might be the submit

    empty = build_snapshot([raw_frame(text="Apply", title="Step 1", actions=[("Next", True)])], [Question(1, "text", "Name", required=True)])
    stub = SeqStub(empty, FORM)
    filled = []
    agent = ApplyAgent(stub, {}, JOB, solve=lambda: filled.append(1), cfg={"consensus": 2}, path=[{"do": "click", "category": "next", "label": "Next"}])
    with showing(stub), patch("agent.chat_json", no_model):
        try:
            agent.run()
        except Exception:
            pass
    assert filled, "an empty form is filled in before a stored Next is pressed"

    stub = SeqStub(FORM)
    agent = ApplyAgent(stub, {}, JOB, solve=lambda: None, cfg={"consensus": 2}, path=[{"do": "click", "category": "next", "label": "Submit application"}])
    with showing(stub), patch("agent.chat_json", no_model):
        done = agent.run()
    assert done.ready and stub.clicks == []                                                  # a visible submit means ready, not "replay on"


def test_a_click_that_bounced_back_is_not_part_of_the_stored_path():
    page1 = build_snapshot([raw_frame(text="Apply", title="Step 1", actions=[("Next", True), ("Continue", True)])], [])
    stub = SeqStub(page1, page1, FORM)                                                       # the first click comes back to the same page
    agent = ApplyAgent(stub, {}, JOB, solve=lambda: None, cfg={"consensus": 2})
    with showing(stub), patch("agent.chat_json", ScriptedModel(wants="Next")):
        agent.run()
    assert len(stub.clicks) == 2 and len(agent.walked) == 1                                  # only the click that moved on is kept


def test_an_unknown_employer_or_site_shares_no_path():
    assert path_memory.key_for({"company": ""}, "https://boards.greenhouse.io/x/jobs/1") == ""
    assert path_memory.key_for({"company": "Acme"}, "not a url") == ""


# ---- the store ------------------------------------------------------------------------------------------------------------------


def test_the_store_counts_successes_replaces_a_changed_path_and_counts_drift(tmp_path):
    store = StateStore(tmp_path / "s.db")
    key = path_memory.key_for({"company": "Acme Inc"}, "https://boards.greenhouse.io/acme/jobs/1")
    assert key == "greenhouse|acme inc" and path_memory.load(store, key) is None
    steps = [{"do": "click", "category": "apply", "label": "Apply manually"}, {"do": "fill"}]
    path_memory.save(store, key, steps)
    path_memory.save(store, key, steps)
    row = path_memory.row(store, key)
    assert path_memory.load(store, key) == steps and row["success_count"] == 2 and row["last_verified_at"]

    path_memory.note_drift(store, key, "j9", 'expected "Apply manually"')
    assert path_memory.row(store, key)["drift_count"] == 1 and path_memory.load(store, key) == steps        # drift alone changes nothing
    assert store.conn.execute("SELECT COUNT(*) FROM events WHERE event = 'path_drift_detected' AND job_id = 'j9'").fetchone()[0] == 1

    path_memory.save(store, key, [{"do": "click", "category": "apply", "label": "Start your application"}])
    assert path_memory.row(store, key)["success_count"] == 1                                      # a new path starts counting again
    store.close()


def test_nothing_unsafe_is_ever_stored_or_replayed(tmp_path):
    store = StateStore(tmp_path / "s.db")
    dirty = [{"do": "click", "category": "submit", "label": "Submit application"}, {"do": "click", "category": "apply", "label": "x" * 500},
             {"do": "run", "code": "alert(1)"}, "not a step", {"do": "fill", "selector": "#evil"}]
    path_memory.save(store, "k", dirty)
    assert path_memory.load(store, "k") == [{"do": "click", "category": "apply", "label": "x" * path_memory.MAX_LABEL}, {"do": "fill"}]
    store.conn.execute("UPDATE site_paths SET steps = ? WHERE signature = 'k'", ('[{"do": "click", "category": "submit", "label": "Go"}]',))
    assert path_memory.load(store, "k") == []                                                    # also filtered when read back
    store.close()


# ---- the handler and stage 3 ---------------------------------------------------------------------------------------------------


def test_the_handler_loads_the_path_flags_drift_and_hands_back_what_it_walked(tmp_path):
    store = StateStore(tmp_path / "s.db")
    job = {**JOB, "apply_url": "https://careers.acme.com/jobs/1"}
    key = path_memory.key_for(job, "https://careers.acme.com/jobs/1")
    path_memory.save(store, key, [{"do": "click", "category": "apply", "label": "Apply manually"}])

    stub = SeqStub(landing("Apply now", "Apply manually"), FORM)
    handler = AgentHandler(stub)
    handler.path_store, handler.agent_cfg = store, {"consensus": 2}
    with showing(stub), patch("agent.chat_json", no_model):
        handler.run_from_current_page({}, job)
    assert handler.walked_path() == (key, [{"do": "click", "category": "apply", "label": "Apply manually"}])

    changed = SeqStub(landing("Apply now", "Start your application"), FORM)
    handler = AgentHandler(changed)
    handler.path_store, handler.agent_cfg = store, {"consensus": 2}
    with showing(changed), patch("agent.chat_json", ScriptedModel(wants="Start")):
        handler.run_from_current_page({}, job)
    assert path_memory.row(store, key)["drift_count"] == 1
    store.close()


def test_stage3_remembers_a_path_only_after_a_confirmed_submission(tmp_path):
    from stage3_apply.run import _remember_path

    store = StateStore(tmp_path / "s.db")

    class Walked:
        def walked_path(self):
            return ("k", [{"do": "click", "category": "apply", "label": "Apply manually"}])

    _remember_path(store, Walked(), "unconfirmed")
    assert path_memory.load(store, "k") is None
    _remember_path(store, Walked(), "submitted")
    assert path_memory.load(store, "k") == [{"do": "click", "category": "apply", "label": "Apply manually"}]
    _remember_path(store, object(), "submitted")                                                  # a handler without a walk: nothing
    store.close()
