"""Why a job ended up where it did, in one plain sentence.

``explain(status, error_code, error_message)`` turns what stage 3 stores on an application row into the reason a person reads
("Waiting for login", "Missing experience answer", "Application confirmed"). It is the only place that wording lives: the state store
writes it into ``applications.decision_reason``, and the dashboard, ``pending.py``, the web interface and the digest all show it.

Standard library only: the terminal dashboard (tui/data.py) imports it in its own small environment.
"""

from __future__ import annotations

import re

MAX_DETAIL = 110

# What happened after a confirmed submission, in the usual order (state.py enforces it; the dashboards list it in this order).
LIFECYCLE_STAGES = ("submitted", "replied", "interview", "rejected", "offer")

# Why stage 2 dropped a posting before it was ever queued (the stage2_drops table).
DROP_REASONS: dict[str, str] = {
    "salary": "Salary below minimum",
    "location": "Location ineligible",
    "excluded": "Excluded by your filters",
    "scam": "Looks like a scam",
}

# "How many years of experience ...", "Years of professional experience": years AND experience, in either order. Not "What year did you
# graduate?" nor "Do you have experience with Kubernetes?" (a yes/no question, not an experience figure).
_EXPERIENCE = re.compile(r"\b(years?|yrs)\b.*\bexperience\b|\bexperience\b.*\b(years?|yrs)\b", re.IGNORECASE)
# The pay itself said to be too low, within a few words ("salary below minimum", "pay is under your floor"). Not a summary that merely
# mentions a minimum of something else next to "salary not listed".
_SALARY_TOO_LOW = re.compile(r"\b(salary|pay|compensation|wage)\b[^.;|,]{0,25}?\b(below|under|less than|too low)\b", re.IGNORECASE)


def _short(text: str, limit: int = MAX_DETAIL) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _without_prefix(text: str) -> str:
    """The message without the "agent: " its handler puts in front."""
    return text[len("agent: "):] if text.startswith("agent: ") else text


def _after_colon(text: str) -> str:
    return text.split(": ", 1)[1] if ": " in text else text


def _fit(message: str) -> str:
    low = message.lower()
    if low.startswith("not somewhere you can work"):
        return "Location ineligible"
    if _SALARY_TOO_LOW.search(message):
        return "Salary below minimum"
    rest = _after_colon(message) if low.startswith("not a fit") else message
    return f"Not a fit: {_short(rest)}" if rest else "Not a fit"


def _missing_answer(message: str) -> str:
    asked = _after_colon(message).split("; ")[0] if ": " in message else ""
    if _EXPERIENCE.search(asked):
        return "Missing experience answer"
    return f"Missing answer: {_short(asked)}" if asked else "Missing answer to a required question"


_NEEDS_REVIEW_CODES = {
    "probation": "Held: new site on probation",
    "fit_disagreement": "Fit disagreement — your call",
    "salary_review": "Salary not confirmed — check before applying",
    "location_review": "Location not confirmed — check before applying",
    "stopped": "Stopped before submitting",
    "assisted_approval": "Not sent: assisted mode had nobody to approve it",
}


def explain(status: str | None, error_code: str | None = None, error_message: str | None = None) -> str:
    """The plain-language reason for an application row. Never raises; an unknown status still reads as words."""
    status = str(status or "")
    code = str(error_code or "")
    message = " ".join(str(error_message or "").split())
    low = message.lower()

    if status == "submitted":
        if low.startswith("applied by hand"):
            return "Applied by you"
        if low.startswith("confirmed on a later look"):
            return "Application confirmed (on a second look)"
        return "Application confirmed"
    if status == "unconfirmed":
        return "Unconfirmed — queued for second look"
    if status == "in_progress":
        return "Applying now"
    if status == "duplicate":
        return "Already applied"
    if status == "failed":
        if code == "interrupted":
            return "Interrupted before submitting — tried again next cycle"
        if code == "limit":                                          # the exact exploration limit that was hit
            return _short(_without_prefix(message)) or "Stopped: hit an exploration limit"
        return f"Failed: {_short(message)}" if message else "Failed"

    if status == "skipped":
        if code == "declined":
            return "Declined by you"
        if code == "closed":
            return "Posting closed"
        if low.startswith("captcha"):
            return "Blocked by CAPTCHA"
        if low.startswith("login required"):
            return "Waiting for login"
        if code == "not_a_fit" or low.startswith(("not a fit", "not somewhere you can work")):
            return _fit(message)
        if low.startswith(("fit could not be assessed", "fit veto not confirmed")):
            return "Fit not settled — tried again next cycle"
        return f"Skipped: {_short(message)}" if message else "Skipped by you"

    if status == "needs_review":
        if code == "needs_answers":
            return _missing_answer(message)
        if code in ("verification_code", "account_required"):          # the exact obstacle only you can clear
            fallback = "Blocked: the site wants a verification code" if code == "verification_code" else "Blocked: the site requires creating a new account"
            return _short(_without_prefix(message)) or fallback
        if code == "rejected_by_form":
            return f"Form rejected the submission: {_short(message)}" if message else "Form rejected the submission"
        if code in _NEEDS_REVIEW_CODES:
            return _NEEDS_REVIEW_CODES[code]
        if low.startswith("no automated submit"):
            return "Apply by hand on the company's site"
        if low.startswith("interrupted"):
            return "Interrupted — check whether it went through"
        return f"Needs review: {_short(message)}" if message else "Needs review"

    return status.replace("_", " ") or "Unknown"
