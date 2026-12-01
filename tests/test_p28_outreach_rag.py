"""Recruiter notes written from the candidate's own resume lines, and short open-ended answers filled in once verified.

The note to a recruiter used to name ``profile.skills[0]``, a list nobody checks against the resumes. Now the lines of the resumes that are most
about the posting are found (keyword + meaning search), the model writes a relaxed note around ONE of them and quotes it, and plain code refuses a
note that is too long for its channel, sounds like a form letter, or carries a number, link or name the sources and the posting do not. A refused
draft becomes a plain note built from the same line. Everything here is fictional and runs without a network or a model.
"""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from unittest.mock import MagicMock, patch

import outreach
import retrieval
from answerer import plan_answers
from form_questions import Question
from llm_client import LLMError
from outreach import STIFF, RecruiterInfo, channel_limit, check_note, draft_note, evidence_for
from state import StateStore
from stage3_apply.run import _handle_recruiter_outreach
from tests.test_p0_safety import tmp_cwd
from tests.test_p10_evidence import Sources, context, model

JOB = {
    "title": "Backend Engineer (Logistics)",
    "company": "Initech",
    "description": "You will build order tracking services in Python and PostgreSQL and keep deploys fast with Docker.",
}
PROFILE = {"name": "Alex Rivera", "first_name": "Alex", "skills": ["Playwright"]}       # a skill the resumes never mention
DANA = RecruiterInfo("Dana Whitfield", "Talent Acquisition", "https://www.linkedin.com/in/dana-whitfield-demo", "job_page_poster")
DANA_DM = RecruiterInfo("Dana Whitfield", "Talent Acquisition", "https://www.linkedin.com/in/dana-whitfield-demo", "job_page_poster", has_message_button=True)
TRACKING = "Built an event-driven order tracking service in Python and PostgreSQL"


def writer(note, quote: str = TRACKING):
    """A stand-in for the model: returns ``note`` with ``quote`` (or raises ``note`` when it is an exception) and records what it was shown."""
    seen: list[tuple[str, str]] = []

    def call(cfg, system, user, **kw):
        seen.append((system, user))
        if isinstance(note, Exception):
            raise note
        return {"note": note, "quote": quote}

    call.seen = seen
    return call


def cfg_for(src, **outreach_opts):
    return {**src.cfg, "outreach": {"enabled": True, **outreach_opts}}


# --------------------------------------------------------------------------- finding the line the note rests on

def test_the_lines_most_about_the_posting_are_found_with_their_source():
    with Sources() as src:
        found = evidence_for(JOB, src.cfg)
        assert 1 <= len(found) <= 3
        assert any("order tracking" in p.text for p in found), "the posting's own words find the matching bullet"
        assert found[0].source.startswith("resumes/")


def test_meaning_search_joins_in_when_embeddings_answer():
    def embed(texts):                                         # a fake embedding: "shipments" and "order tracking" mean the same thing here
        return [[1.0, 0.0] if ("tracking" in t.lower() or "shipment" in t.lower()) else [0.0, 1.0] for t in texts]

    with tmp_cwd(), Sources() as src:
        retrieval.reset()
        retrieval.configure({"retrieval": {"mode": "hybrid", "min_similarity": 0.5}})
        retrieval.embed_fn = embed
        try:
            found = evidence_for({"title": "Visibility", "description": "shipments"}, src.cfg)
        finally:
            retrieval.reset()
        assert any("order tracking" in p.text for p in found), "found by meaning, not by a shared word"


# --------------------------------------------------------------------------- the model writes, the code checks

def test_a_relaxed_note_that_quotes_a_real_line_is_used_and_names_its_source():
    text = ("Hi Dana, just applied for the Backend Engineer role. I built an event-driven order tracking service in Python and PostgreSQL, "
            "so this one clicked. Open to a quick chat? Alex")
    with Sources() as src:
        call = writer(text)
        note = draft_note(PROFILE, JOB, DANA, cfg_for(src), chat=call)
        assert note.origin == "model" and note.text == text and note.problems == []
        assert note.sources and note.sources[0].startswith("resumes/") and "Northwind" in note.sources[0]
        system, user = call.seen[0]
        assert "untrusted" in system and "280" in system and "EVIDENCE" in user and TRACKING in user
        assert "Playwright" not in user, "the unchecked skills list is never offered as evidence"


def test_a_draft_is_refused_for_every_rule_it_breaks_and_a_plain_note_from_the_same_line_is_used_instead():
    base = "Hi Dana, I built an event-driven order tracking service in Python and PostgreSQL. Open to a quick chat? Alex"
    cases = {
        "form letter": (base.replace("Hi Dana,", "Hi Dana, I am writing to express my interest."), TRACKING),
        "too long": (base + " " + "Really. " * 40, TRACKING),
        "invented number": (base.replace("service", "service handling 90,000 orders"), TRACKING),
        "invented employer": (base.replace("I built", "At Globex I built"), TRACKING),
        "a link": (base + " https://example.com/me", TRACKING),
        "made-up quote": (base, "Led a team of 40 engineers at a bank"),
        "quote not used": ("Hi Dana, saw the role and would love to chat. Alex", TRACKING),
    }
    with Sources() as src:
        for name, (text, quote) in cases.items():
            note = draft_note(PROFILE, JOB, DANA, cfg_for(src), chat=writer(text, quote))
            assert note.origin == "template" and note.problems, name
            assert len(note.text) <= 280 and not STIFF.search(note.text) and "Playwright" not in note.text, name
            assert note.text.startswith("Hi Dana,") and note.text.endswith("Alex"), name


def test_the_plain_note_carries_the_matching_line_and_never_the_skills_list():
    with Sources() as src:
        note = draft_note(PROFILE, JOB, DANA, cfg_for(src), chat=writer(LLMError("connection refused")))
        assert note.origin == "template" and "model unavailable" in note.problems[0]
        assert "order tracking" in note.text.lower() and "Playwright" not in note.text and len(note.text) <= 280
    with Sources(resumes={"r.md": "# Hobbies\nUnrelated gardening hobby notes here\n"}, notes={}) as src:
        call = writer("never asked")
        note = draft_note(PROFILE, {"title": "Kernel Engineer", "company": "Initech"}, DANA, cfg_for(src), chat=call)
        assert call.seen == [], "with no matching line the model is not asked to make one up"
        assert note.origin == "template" and note.sources == [] and "Kernel Engineer" in note.text


def test_a_direct_message_may_be_longer_than_a_connection_note_but_a_given_limit_wins():
    assert channel_limit(DANA) == 280 and channel_limit(DANA_DM) == 400
    assert channel_limit(DANA_DM, {"outreach": {"message_max_chars": 350}}) == 350
    long_text = "Hi Dana, I built an event-driven order tracking service in Python and PostgreSQL. " + "It ran every day without trouble. " * 7 + "Alex"
    assert 280 < len(long_text) <= 400
    with Sources() as src:
        assert draft_note(PROFILE, JOB, DANA_DM, cfg_for(src), chat=writer(long_text)).origin == "model"
        assert draft_note(PROFILE, JOB, DANA_DM, cfg_for(src), chat=writer(long_text), limit=300).origin == "template"


def test_the_checks_accept_names_from_the_posting_and_refuse_new_ones():
    with Sources() as src:
        found = evidence_for(JOB, src.cfg)
        ok = "Hi Dana, the Initech role fits: I built an event-driven order tracking service in Python and PostgreSQL. Alex"
        assert check_note(ok, 280, found, JOB, ["Dana", "Alex"]) == []
        assert any("Kubernetes" in p for p in check_note(ok.replace("PostgreSQL", "Kubernetes"), 280, found, JOB, ["Dana", "Alex"]))


# --------------------------------------------------------------------------- after an application: queue it, or send it at once

def test_after_a_submitted_application_the_grounded_note_is_queued_or_sent_and_its_sources_are_kept():
    text = "Hi Dana, just applied. I built an event-driven order tracking service in Python and PostgreSQL. Happy to share more if useful. Alex"
    with tmp_cwd() as tmp, Sources() as src:
        store = StateStore(tmp / "s.db")
        out = io.StringIO()
        with patch("outreach.extract_recruiter_from_job_page", return_value=DANA), \
                patch("outreach.send_recruiter_outreach", side_effect=AssertionError("sent without asking")), \
                patch("llm_client.chat_json", side_effect=writer(text)), redirect_stdout(out):
            result = _handle_recruiter_outreach(MagicMock(), JOB, PROFILE, store, "j1", tmp, cfg_for(src), is_dry_run=False)
        assert result == "queued"
        [row] = store.outreach_queue_rows("awaiting")
        assert row["message_text"] == text
        saved = json.loads((tmp / "outreach_note.json").read_text(encoding="utf-8"))
        assert saved["origin"] == "model" and saved["sources"] and saved["text"] == text
        assert "drafted from resumes/" in out.getvalue()

        sent: list[str] = []

        def fake_send(session, recruiter, message, is_dry_run=False, screenshot_path=None):
            sent.append(message)
            return ("message", "sent")

        sam = RecruiterInfo("Sam Okafor", "Recruiter", "https://www.linkedin.com/in/sam-okafor-demo", "job_page_poster")
        sam_text = text.replace("Dana", "Sam")
        with patch("outreach.extract_recruiter_from_job_page", return_value=sam), patch("outreach.send_recruiter_outreach", fake_send), \
                patch("llm_client.chat_json", side_effect=writer(sam_text)), redirect_stdout(io.StringIO()):
            result = _handle_recruiter_outreach(MagicMock(), JOB, PROFILE, store, "j2", tmp, cfg_for(src, approval=False), is_dry_run=False)
        assert result == "sent" and sent == [sam_text], "auto-send sends exactly the checked note"
        assert store.conn.execute("SELECT status FROM recruiter_outreach").fetchone()[0] == "sent"
        store.close()


def test_a_dry_run_never_queues_a_note_that_says_i_applied():
    with tmp_cwd() as tmp, Sources() as src:
        store = StateStore(tmp / "s.db")
        with patch("outreach.extract_recruiter_from_job_page", return_value=DANA), redirect_stdout(io.StringIO()), \
                patch("llm_client.chat_json", side_effect=writer(LLMError("down"))):
            assert _handle_recruiter_outreach(MagicMock(), JOB, PROFILE, store, "j1", tmp, cfg_for(src), is_dry_run=True) == "dry_run"
        assert store.outreach_queue_rows("awaiting") == []
        assert (tmp / "outreach_note.json").is_file()
        store.close()


def test_a_note_too_long_for_a_connection_request_is_never_cut_and_sent_that_way():
    def control(count: int, visible: bool = True) -> MagicMock:
        c = MagicMock()
        c.count.return_value = count
        c.is_visible.return_value = visible
        return c

    message, pending, connect = control(0), control(0), control(1)

    def locator(sel):
        if "Message" in sel:
            return MagicMock(first=message)
        if "Pending" in sel:
            return pending
        if "Connect" in sel:
            return MagicMock(first=connect)
        return control(0)

    page = MagicMock(url="https://www.linkedin.com/in/dana-whitfield-demo")
    page.locator.side_effect = locator
    with redirect_stdout(io.StringIO()):
        assert outreach.send_recruiter_outreach(MagicMock(page=page), DANA, "x" * 301) == ("connection_note", "too_long")
    connect.click.assert_not_called()


# --------------------------------------------------------------------------- short open-ended answers

SHORT = Question(9, "text", "Why are you interested in this role?", [], True)
BIG_BOX = Question(10, "textarea", "Tell us about yourself", [], True)
DRAFT = "I built an event-driven order tracking service in Python and PostgreSQL"
QUOTES = ["event-driven order tracking service in Python and PostgreSQL"]


def test_a_short_verified_answer_is_filled_in_only_when_you_allow_it_and_a_big_box_still_waits():
    with Sources() as src:
        with patch("answerer.chat_json", side_effect=model(DRAFT, QUOTES)):
            off = plan_answers([SHORT], context(src))
        assert off.answers == [] and 9 in off.proposals, "off by default: a proposal for you"

        with patch("answerer.chat_json", side_effect=model(DRAFT, QUOTES)):
            on = plan_answers([SHORT, BIG_BOX], context(src, cfg={"fill_short_open_ended_words": 30}))
        assert [a.value for a in on.answers] == [DRAFT], "the one-line field is filled in"
        assert 10 in on.proposals and BIG_BOX in on.unanswered, "a big box stays a proposal however short the draft"

        with patch("answerer.chat_json", side_effect=model(DRAFT, QUOTES, supported=False)):
            unverified = plan_answers([SHORT], context(src, cfg={"fill_short_open_ended_words": 30}))
        assert unverified.answers == [], "an unverified draft is never filled in"

        with patch("answerer.chat_json", side_effect=model(DRAFT, QUOTES)):
            tight = plan_answers([SHORT], context(src, cfg={"fill_short_open_ended_words": 5}))
        assert tight.answers == [], "a draft longer than the limit waits for you"
