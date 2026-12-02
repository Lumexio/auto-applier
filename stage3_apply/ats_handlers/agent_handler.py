"""The handler for every site nobody wrote a script for: the application agent behind the normal handler interface.

``prepare`` lets the agent walk the application until it is ready to submit (stage 3 then applies probation and the
dry-run rule exactly as for any other handler); ``submit`` re-checks readiness, clicks the one submit button, and reads
the outcome from the page itself.
"""

from __future__ import annotations

import time
from typing import Any

import path_memory
from agent import AgentStop, ApplyAgent
from page_state import take_snapshot

from ..confirm import looks_submitted
from .base import (
    BaseHandler,
    CaptchaEncountered,
    DuplicateApplication,
    LimitReached,
    LoginRequired,
    ManualStepRequired,
    NeedsHumanInput,
    PostingClosed,
    PreparedForm,
    SubmissionResult,
    UnsupportedForm,
)


class AgentHandler(BaseHandler):
    name = "agent"
    outcome_polls = 16

    def __init__(self, session: Any, *, timeout_s: int = 30) -> None:
        super().__init__(session, timeout_s=timeout_s)
        self._agent: ApplyAgent | None = None
        self._ready_button: Any = None                      # the submit button the agent stopped in front of
        self._errors_before: set[str] = set()

    # The agent decides the steps, so there is no fixed list of them and no site-specific success marker.
    def iter_steps(self, profile: dict[str, Any], job: dict[str, Any]):
        return iter(())

    def success_selector(self) -> str | None:
        return None

    # ---- preparing ---------------------------------------------------------

    def prepare(self, profile: dict[str, Any], job: dict[str, Any], *, checkpoint_callback=None) -> PreparedForm:
        self._job = job
        self._navigate(job["apply_url"])
        if self.before_fill:
            self.before_fill(self.session, job)            # the fit gate reads the posting from the page we just opened
        return self.run_from_current_page(profile, job)

    def run_from_current_page(self, profile: dict[str, Any], job: dict[str, Any]) -> PreparedForm:
        """Walk the application from wherever the session is now. Used directly when another handler hands over."""
        self._job = job
        store = getattr(self, "path_store", None)
        key = path = None
        if store is not None:                              # a path that worked on this site before is replayed first (path_memory.py)
            try:
                key = path_memory.key_for(job, self.session.current_url() if hasattr(self.session, "current_url") else job.get("apply_url", "")) or None
                path = path_memory.load(store, key) if key else None
            except Exception:
                key = path = None                          # no stored path is never a reason to fail an application
        agent = ApplyAgent(
            self.session, profile, job, solve=self._solve_questions, cfg=self.agent_cfg, llm_cfg=self.llm_cfg, trace_dir=self.trace_dir,
            path=path,
        )
        try:
            ready = agent.run()
        except AgentStop as stop:
            raise self._exception_for(stop) from stop
        finally:
            if agent.drifted and store is not None and key:
                try:
                    path_memory.note_drift(store, key, str(job.get("id") or "") or None, agent.drift_detail)
                except Exception as e:                     # logging a site change must never fail the application, but say so
                    print(f"[Stage 3] Could not record a path change ({type(e).__name__}: {e}).")
        self._agent, self._ready_button = agent, ready.submit
        self._walked = (key, list(agent.walked)) if key else None
        shot = self.session.screenshot() if hasattr(self.session, "screenshot") else b""
        return PreparedForm(steps=[], review_screenshot=shot, ats=self.name)

    def walked_path(self) -> tuple[str, list[dict[str, str]]] | None:
        """(path signature, the steps this walk took), for stage 3 to remember once the submission is confirmed."""
        return getattr(self, "_walked", None)

    @staticmethod
    def _exception_for(stop: AgentStop) -> Exception:
        reason = f"agent: {stop.reason}"
        if stop.kind == "closed":
            return PostingClosed(reason)
        if stop.kind == "duplicate":
            return DuplicateApplication(reason)
        if stop.kind == "captcha":
            return CaptchaEncountered(reason)
        if stop.kind == "login":
            return LoginRequired(reason)
        if stop.kind == "verification":
            return ManualStepRequired("verification_code", reason)
        if stop.kind == "account":
            return ManualStepRequired("account_required", reason)
        if stop.kind == "budget":
            return LimitReached(reason)
        if stop.kind == "needs_input":
            if stop.reason.startswith(("the form shows errors:", "the site rejected the last step:")):
                return UnsupportedForm(reason)
            return NeedsHumanInput([{"label": g, "kind": "text", "options": [], "reason": stop.reason} for g in (stop.gaps or [stop.reason])])
        return UnsupportedForm(reason)

    # ---- submitting --------------------------------------------------------

    def submit(self) -> SubmissionResult:
        if self._agent is None:
            raise UnsupportedForm("agent: nothing was prepared, so there is nothing to submit")
        snap = take_snapshot(self.session)
        if snap.captcha:
            raise CaptchaEncountered("agent: CAPTCHA at the submit step" + (f" ({snap.captcha_detail})" if snap.captcha_detail else ""))
        gaps = snap.required_gaps()
        if gaps:
            raise UnsupportedForm("agent: not ready to submit; still empty: " + ", ".join(gaps[:4]))
        button = self._agent.find_submit(snap, self._ready_button)
        if button is None:
            raise UnsupportedForm("agent: the submit button is missing or no longer unambiguous")
        baseline = self._current_url()
        self._errors_before = set(snap.errors)
        self.session.click_action(button)
        confirmed, evidence = self._observe_outcome(baseline)
        url = self._current_url()
        return SubmissionResult(ok=True, confirmation_url=url, raw={"status": "submitted", "button": button.label}, confirmed=confirmed, evidence=evidence)

    def _observe_outcome(self, baseline_url: str | None = None) -> tuple[bool | None, str]:
        """A page that says so, a redirect to a confirmation URL, or a NEW error message; otherwise unknown."""
        for _ in range(max(1, self.outcome_polls)):
            snap = take_snapshot(self.session)
            if snap.page_type == "confirmed":
                return True, "the page confirms the application was received"
            url = snap.url or self._current_url()
            if baseline_url and url != baseline_url and looks_submitted(url):
                return True, f"redirected to a confirmation page: {url}"
            fresh = [e for e in snap.errors if e not in self._errors_before]
            if fresh:
                return False, "form rejected the submit: " + "; ".join(fresh[:3])
            if snap.page_type in ("closed", "already_applied", "login", "captcha", "email_verification", "account_creation"):
                seen = f" ({snap.captcha_detail})" if snap.page_type == "captcha" and snap.captcha_detail else ""
                return None, f"after submitting, the page became: {snap.page_type}{seen}"
            self.session.wait_for_timeout(500)
        return None, "neither a confirmation nor an error appeared"
