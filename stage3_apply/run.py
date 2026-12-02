"""Stage 3 orchestrator: Autonomous multi-ATS application engine."""

from __future__ import annotations

import json
import random
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable

from answerer import DEFAULT_ANSWERS_CFG, AnswerContext, QuestionSolver, release_answerable
from evidence import PassageStore
from facts import load_facts, overlay_derived
from fit import DEFAULT_FIT_CFG, FitScorer, build_fit_gate
from llm_client import build_llm_cfg
from form_questions import EXTRACT_JS
import resume_pick
from resume_facts import ensure_derived
from sites import DEFAULT_PROBATION, site_fingerprint

from .ats_handlers import (
    AgentHandler,
    CaptchaEncountered,
    DuplicateApplication,
    FallbackHandler,
    FitDisputed,
    LoginRequired,
    ManualStepRequired,
    NeedsHumanInput,
    NotAFit,
    PostingClosed,
    UnsupportedForm,
    pick_handler,
)
from .confirm import wait_for_confirmation
from .ratelimit import RateLimiter, extract_domain

import apply_limits as limits     # (not 'limits': that name is the PyPI package Langflow needs)
from agent import DEFAULT_AGENT_CFG
from stage2_filter.location import DEFAULT_LOCATION_CFG, candidate_from, location_verdict
from stage2_filter.priority import queue_order

VALID_MODES = ("dry_run", "assisted", "autonomous")

# This many postings in a row on one site that send the browser to a sign-in page: the session expired, so the rest of that site's
# jobs wait for the next cycle instead of each one being tried (and marked) against a page that cannot work.
SIGN_IN_WALLS_BEFORE_GIVING_UP = 3
APPLY_TAB_WAIT_MS = 1500                # a second look for a tab an Apply click opens late (same wait as the scripts' own hand-over)

# What a failed attempt leaves in the job's folder; removed when the job is tried again so an old picture never describes a new run.
FAILURE_FILES = ("failure.png", "failure.json")


def resolve_mode(profile: dict[str, Any], stage3_cfg: dict[str, Any]) -> str:
    """Pick the effective run mode, failing safe.

    ``dry_run`` requested by *either* the config (CLI --dry-run, REST API, Langflow) or the profile
    always wins, so a profile that says "autonomous" can never turn an explicit dry run into a live
    one. A missing or unrecognised mode also resolves to ``dry_run`` instead of submitting.
    """
    profile_mode = profile.get("mode")
    cfg_mode = stage3_cfg.get("mode")
    if "dry_run" in (profile_mode, cfg_mode):
        return "dry_run"
    mode = profile_mode or cfg_mode
    if mode in VALID_MODES:
        return mode
    if mode:
        print(f"[Stage 3] Unknown mode {mode!r}; falling back to dry_run. Valid modes: {', '.join(VALID_MODES)}.")
    return "dry_run"


def _safe_dirname(name: str) -> str:
    """Job ids can be URLs; keep them usable as a single Windows-safe directory name."""
    return re.sub(r"[^\w.-]+", "_", name).strip("._")[:80] or "job"


def _quietly(fn: Callable[[], Any]) -> None:
    try:
        fn()
    except Exception:
        pass


class PlaywrightSession:
    """Wraps a Playwright Page object into the BrowserSession protocol."""

    def __init__(self, page: Any, context: Any = None):
        self.page = page
        self.context = context
        self._main = page                                  # the tab the daemon owns; others are opened by applications
        self._pages_before: list[Any] = []
        self._opened: list[Any] = []                       # tabs the browser reports as newly opened (popups, target=_blank)
        self.settle_ms = 700                               # how long a click's consequences get to land before the page is read again
        # Called before any click that can move a form forward (click / click_action; ticking a box or picking an option cannot).
        # Stage 3 points it at the attempt's ``stamp_advanced`` so crash recovery knows a "Continue" or "Review and submit" -- which on
        # some sites sends the application -- may have been pressed, and never retries such an attempt. The agent's clicks that cannot
        # send anything (a cookie banner, the "Apply" that opens the form: page_state.cannot_send) are not stamped; a click by selector
        # from a site handler always is (nothing tells what that button does), so an attempt that died after one is parked for you.
        self.before_advance: Callable[[], None] | None = None
        self._wire(page)
        if context is not None:
            try:
                context.on("page", lambda p: self._opened.append(p))
            except Exception:
                pass

    def _advancing(self) -> None:
        if self.before_advance is not None:
            self.before_advance()

    def _wire(self, page: Any) -> None:
        """A JS alert/confirm/beforeunload dialog would freeze the page for good, so answer them all."""
        try:
            page.on("dialog", lambda d: _quietly(d.dismiss))
        except Exception:
            pass

    @property
    def url(self) -> str:
        return self.page.url

    def current_url(self) -> str:
        return self.page.url

    def goto(self, url: str, *, timeout_s: int = 30) -> None:
        self.page.goto(url, wait_until="domcontentloaded", timeout=timeout_s * 1000)
        try:
            self.page.wait_for_timeout(1500)
        except Exception:
            pass

    def wait_for_timeout(self, ms: int) -> None:
        try:
            self.page.wait_for_timeout(ms)
        except Exception:
            pass

    def fill(self, selector: str, value: str) -> None:
        if self.page.is_visible(selector):
            self.page.fill(selector, value)

    def select(self, selector: str, value: str) -> None:
        if self.page.is_visible(selector):
            try:
                self.page.select_option(selector, label=value)
            except Exception:
                try:
                    self.page.select_option(selector, value=value)
                except Exception:
                    pass

    def check(self, selector: str) -> None:
        if self.page.is_visible(selector):
            self.page.check(selector)

    def upload(self, selector: str, path: str) -> None:
        p = Path(path)
        if p.is_file() and self.page.locator(selector).count() > 0:
            self.page.set_input_files(selector, str(p.resolve()))

    def upload_resume_button(self, selector: str, path: str) -> None:
        """Upload through a chooser when a site creates no persistent file input."""
        p = Path(path)
        if not p.is_file():
            raise FileNotFoundError(path)
        with self.page.expect_file_chooser() as chooser:
            self.page.locator(selector).first.click()
        chooser.value.set_files(str(p.resolve()))

    def click(self, selector: str) -> None:
        if self.page.locator(selector).count() > 0:
            self._advancing()
            self._remember_pages()
            self.page.locator(selector).first.click()

    def wait_for(self, selector: str, *, timeout_s: int = 30) -> None:
        try:
            self.page.wait_for_selector(selector, timeout=timeout_s * 1000)
        except Exception:
            pass

    def has(self, selector: str, wait_timeout_s: float = 0) -> bool:
        try:
            if wait_timeout_s > 0:
                self.page.wait_for_selector(selector, timeout=int(wait_timeout_s * 1000))
                return True
            if selector.startswith("text="):
                txt = selector.split("text=", 1)[1]
                return self.page.get_by_text(txt).count() > 0
            return self.page.locator(selector).count() > 0
        except Exception:
            return False

    def text(self, selector: str) -> str:
        try:
            return self.page.locator(selector).first.inner_text()
        except Exception:
            return ""

    def screenshot(self) -> bytes:
        try:
            return self.page.screenshot()
        except Exception:
            return b""

    def requires_login(self) -> bool:
        return self.has("button:has-text('Sign In')") or self.has("form[action*='/login']")

    # ---- frames ---------------------------------------------------------------

    def _frame(self, index: int) -> Any:
        """The page's ``index``-th frame (0 = the page itself); sessions without frames behave as one."""
        frames = getattr(self.page, "frames", None)
        return frames[index] if frames and 0 <= index < len(frames) else self.page

    # ---- reading and answering the form's questions (see form_questions.py) ----

    def extract_questions(self) -> list[dict[str, Any]]:
        frames = getattr(self.page, "frames", None)
        if not frames:
            return self.page.evaluate(EXTRACT_JS, {"base": 1}) or []
        found: list[dict[str, Any]] = []
        for index, frame in enumerate(frames):
            try:
                items = frame.evaluate(EXTRACT_JS, {"base": 1 + index * 1000}) or []
            except Exception:
                continue                                   # a detached or cross-origin frame we cannot read
            for item in items:
                item["frame"] = index
                found.append(item)
        return found

    def fill_answer(self, q: Any, value: Any) -> None:
        """Put ``value`` into the control(s) tagged for question ``q``. Raises if the page does not take it."""
        target = self._frame(getattr(q, "frame", 0))
        sel = f'[data-aa-id="{q.id}"]'
        if q.kind in ("text", "textarea"):
            target.fill(sel, str(value))
        elif q.kind == "select":
            try:
                target.select_option(sel, label=str(value))
            except Exception:
                target.select_option(sel, value=str(value))
        elif q.kind == "radio":
            self._set_checked(target, f'{sel}[data-aa-opt="{q.options.index(value)}"]', True)
        elif q.kind == "checkbox":
            self._set_checked(target, sel, bool(value))
        elif q.kind == "checkbox_group":
            for text in value:
                self._set_checked(target, f'{sel}[data-aa-opt="{q.options.index(text)}"]', True)
        elif q.kind == "combobox":
            self._fill_combobox(target, sel, str(value))
        else:
            raise ValueError(f"unsupported question type {q.kind!r}")

    @staticmethod
    def _set_checked(target: Any, selector: str, want: bool) -> None:
        loc = target.locator(selector).first
        if loc.is_checked() == want:
            return
        try:
            loc.check(force=True) if want else loc.uncheck(force=True)
        except Exception:
            loc.evaluate("el => el.click()")           # styled controls whose real <input> is not clickable
        if loc.is_checked() != want:
            raise RuntimeError(f"could not set {selector} to {want}")

    @staticmethod
    def _open_combobox(loc: Any) -> None:
        """Open a dropdown without waiting 30 s on one that cannot be clicked the usual way (covered, or not a plain input)."""
        try:
            loc.click(timeout=3000)
        except Exception:
            loc.evaluate("el => { el.focus(); el.click(); }")

    @staticmethod
    def _pick_option(options: Any, value: str) -> bool:
        """Click the choice that reads ``value``: the exact one, else the only one containing it. Never one of several guesses."""
        try:
            texts = options.all_inner_texts()
        except Exception:
            return False
        want = " ".join(value.casefold().split())
        if not want:
            return False
        norm = [" ".join(t.casefold().split()) for t in texts]
        exact = [i for i, t in enumerate(norm) if t == want]
        partial = [i for i, t in enumerate(norm) if want in t]
        hit = exact[0] if exact else (partial[0] if len(partial) == 1 else None)
        if hit is None:
            return False
        options.nth(hit).click(timeout=3000)
        return True

    @staticmethod
    def _fill_combobox(target: Any, selector: str, value: str) -> None:
        loc = target.locator(selector).first
        PlaywrightSession._open_combobox(loc)
        target.wait_for_timeout(250)
        options = target.locator('[role="option"]')
        if PlaywrightSession._pick_option(options, value):          # it opened with every choice in it (and cannot be typed into)
            return
        try:
            loc.fill(value, timeout=3000)                           # a searchable one: type, and its list narrows
        except Exception:
            loc.press_sequentially(value, delay=20, timeout=5000)   # not a plain input: key presses
        target.wait_for_timeout(300)
        if PlaywrightSession._pick_option(options, value):
            return
        if options.count() > 0:
            raise RuntimeError(f"none of the choices reads {value!r}")  # never press Enter on whichever one happens to be highlighted
        loc.press("Enter")                                          # a free-text autocomplete: the typed text is the answer

    def combobox_options(self, q: Any, limit: int = 300) -> list[str]:
        """What a dropdown offers when it is opened (nothing for one that only searches as you type). The field is left as it was."""
        target = self._frame(getattr(q, "frame", 0))
        loc = target.locator(f'[data-aa-id="{q.id}"]').first
        self._open_combobox(loc)
        target.wait_for_timeout(250)
        try:
            texts = target.locator('[role="option"]').all_inner_texts()
        finally:
            try:
                loc.press("Escape", timeout=2000)
            except Exception:
                pass
        seen: list[str] = []
        for text in texts:
            text = " ".join(text.split())[:120]
            if text and text not in seen:
                seen.append(text)
        return seen[:limit]

    # ---- the whole-page view the application agent works from (see page_state.py) ----

    def snapshot_raw(self) -> list[dict[str, Any]]:
        from page_state import SNAPSHOT_JS

        frames = getattr(self.page, "frames", None)
        if not frames:
            data = self.page.evaluate(SNAPSHOT_JS, {"base": 1})
            return [dict(data, frame=0)] if isinstance(data, dict) else []
        out: list[dict[str, Any]] = []
        for index, frame in enumerate(frames):
            try:
                data = frame.evaluate(SNAPSHOT_JS, {"base": 1 + index * 1000})
            except Exception:
                continue
            if isinstance(data, dict):
                out.append(dict(data, frame=index))
        return out

    def click_action(self, action: Any) -> None:
        """Click a button/link the last snapshot tagged, adopting a new tab if the click opened one."""
        from page_state import cannot_send

        if not cannot_send(action):
            self._advancing()
        self._remember_pages()
        loc = self._frame(getattr(action, "frame", 0)).locator(f'[data-aa-act="{action.id}"]').first
        try:
            loc.click(timeout=6000)
        except Exception:
            loc.evaluate("el => el.click()")           # covered by an overlay, or an unusual custom control
        self.settle(self.settle_ms)                    # a popup announces itself while we wait for the page to settle
        if not self.adopt_new_page(wait_ms=0) and getattr(action, "category", "") == "apply":
            # An "apply on the employer's site" control may open its tab only after a tracking call (LinkedIn does): without a
            # second look the agent stayed on the posting, which by then only said "Did you finish applying?".
            self.adopt_new_page(wait_ms=APPLY_TAB_WAIT_MS)

    def upload_file(self, field: Any, path: str) -> None:
        self._frame(getattr(field, "frame", 0)).locator(f'[data-aa-file="{field.id}"]').first.set_input_files(str(Path(path).resolve()))

    def upload_via_button(self, action: Any, path: str) -> bool:
        """Press an upload button and hand the file to the picker it opens (a page that makes its file input only when pressed has none to fill in
        beforehand). True when the file's name then shows on the page: many sites show it, and it is the only sign a custom control gives."""
        target = Path(path).resolve()
        loc = self._frame(getattr(action, "frame", 0)).locator(f'[data-aa-act="{action.id}"]').first
        with self.page.expect_file_chooser(timeout=5000) as opened:
            loc.click(timeout=6000)
        opened.value.set_files(str(target))
        self.settle(self.settle_ms)
        try:
            return self.page.get_by_text(target.name, exact=False).count() > 0
        except Exception:
            return False

    def settle(self, ms: int = 700) -> None:
        """Let a click's consequences land (navigation, XHR re-render) before the page is read again."""
        try:
            self.page.wait_for_load_state("domcontentloaded", timeout=5000)
        except Exception:
            pass
        self.wait_for_timeout(ms)

    def _remember_pages(self) -> None:
        self._pages_before = list(getattr(self.context, "pages", []) or [])
        self._opened.clear()

    def adopt_new_page(self, wait_ms: int = 0) -> bool:
        """If the last click opened a new tab, work in it from now on. True when the session moved."""
        if self.context is None:
            return False
        if wait_ms:
            self.wait_for_timeout(wait_ms)
        fresh = [p for p in self._opened if not p.is_closed()] or [
            p for p in self.context.pages if p not in self._pages_before and not p.is_closed()
        ]
        if not fresh:
            return False
        self.page = fresh[-1]
        self._wire(self.page)
        try:
            self.page.bring_to_front()
            self.page.wait_for_load_state("domcontentloaded", timeout=10000)
        except Exception:
            pass
        return True

    def restore_main(self) -> None:
        """Close the tabs an application opened and go back to the daemon's own tab."""
        if self.context is not None:
            for p in list(self.context.pages):
                if p is not self._main and not p.is_closed():
                    _quietly(p.close)
        self.page = self._main

    def page_text(self, max_chars: int = 9000) -> str:
        """Visible text of the main content, for judging a posting that only exists on the page."""
        for selector in ("main", "[role='main']", "body"):
            loc = self.page.locator(selector)
            if loc.count() > 0:
                text = loc.first.inner_text()
                if len(text) > 200:
                    return text[:max_chars]
        return ""

    def captcha_challenges(self) -> list[dict[str, Any]]:
        """CAPTCHA challenges a person would have to act on, right now (see page_state.CAPTCHA_FN).

        An iframe whose address mentions a CAPTCHA provider is NOT a challenge: Greenhouse and many others load an invisible
        reCAPTCHA on every application form. Only a checkbox or puzzle that is on screen counts.
        """
        from page_state import CAPTCHA_PROBE_JS

        try:
            found = self.page.evaluate(CAPTCHA_PROBE_JS)
        except Exception:
            return []                      # a page that is navigating cannot be probed; the next check will see it
        return [c for c in found if isinstance(c, dict) and c.get("provider")] if isinstance(found, list) else []

    def has_captcha(self) -> bool:
        return bool(self.captcha_challenges())

    def captcha_evidence(self) -> str:
        """What the check saw, so a skip that looks wrong can be audited (e.g. 'recaptcha checkbox 304x78')."""
        return ", ".join(f"{c.get('provider')} {c.get('kind')} {c.get('w')}x{c.get('h')}" for c in self.captcha_challenges()[:3])


def _handle_recruiter_outreach(
    session: Any,
    job: dict[str, Any],
    profile: dict[str, Any],
    state: Any,
    job_id: str,
    app_dir: Path,
    cfg: dict[str, Any],
    is_dry_run: bool,
) -> None:
    outreach_cfg = cfg.get("outreach", {})
    # Opt-in: outreach drives a real LinkedIn account, so it only runs when explicitly enabled.
    if not outreach_cfg.get("enabled", False) or not state:
        return

    # With approval (the default) a drafted note is only queued for you; the daily cap then applies when the approved ones are sent (outreach_queue.py).
    approval = outreach_cfg.get("approval", True)
    max_per_day = outreach_cfg.get("max_per_day", 5)
    daily_count = state.get_outreach_count_today()
    if not approval and daily_count >= max_per_day:
        print(f"[Outreach] Daily recruiter outreach limit reached ({daily_count}/{max_per_day}). Pausing.")
        return

    try:
        from outreach import (
            craft_outreach_message,
            extract_recruiter_from_job_page,
            search_company_recruiter,
            send_recruiter_outreach,
        )

        own_profile = [profile.get("linkedin")]
        recruiter = extract_recruiter_from_job_page(session, exclude_urls=own_profile)
        if not recruiter:
            recruiter = search_company_recruiter(session, job.get("company", ""), exclude_urls=own_profile)

        if recruiter:
            if state.has_recruiter_been_contacted(recruiter.profile_url):
                print(f"[Outreach] Recruiter {recruiter.name} already contacted. Skipping.")
                return

            msg = craft_outreach_message(
                profile,
                job,
                recruiter.name,
                template=outreach_cfg.get("template"),
                llm_config=cfg.get("llm"),
            )
            if approval:
                import outreach_queue

                print(outreach_queue.hold_for_approval(state, cfg, job_id, job, recruiter, msg))
                return
            outreach_shot = app_dir / "recruiter_outreach.png"
            channel, out_status = send_recruiter_outreach(
                session,
                recruiter,
                msg,
                is_dry_run=is_dry_run,
                screenshot_path=outreach_shot,
            )
            state.record_outreach(
                job_id=job_id,
                company=job.get("company", ""),
                recruiter_name=recruiter.name,
                recruiter_url=recruiter.profile_url,
                message_text=msg,
                channel=channel,
                status=out_status,
            )
            print(f"[Outreach] Logged outreach for {recruiter.name} ({channel} -> {out_status})")
    except Exception as e:
        print(f"[Outreach] Note: Recruiter outreach encountered error: {e}")


def _count_clean_run(state: Any, page_url: str, job_id: str, probation: dict[str, Any]) -> None:
    site_key = site_fingerprint(page_url)
    if state.record_clean_run(site_key, job_id, probation["clean_runs_to_trust"]):
        released = state.release_probation(site_key)
        print(f"[Probation] '{site_key}' is now trusted after {probation['clean_runs_to_trust']} clean runs; {released} parked job(s) released.")


def _hold_for_probation(
    state: Any, tx: Any, handler: Any, job: dict[str, Any], job_id: str, app_dir: Path, site_key: str, page_url: str, probation: dict[str, Any]
) -> None:
    """Park a fully prepared application: it is ready to submit, but this kind of site has not earned that yet."""
    newly_trusted = state.record_clean_run(site_key, job_id, probation["clean_runs_to_trust"])
    clean = state.conn.execute("SELECT COUNT(*) FROM site_clean_runs WHERE site_key = ?", (site_key,)).fetchone()[0]
    note = (
        f"probation: '{site_key}' has not been approved yet ({clean}/{probation['clean_runs_to_trust']} clean runs). "
        f"Review applications/{app_dir.name}/ then: python sites.py approve {site_key}"
    )
    print(f"[Probation] {job['title']} @ {job['company']} is filled in and ready, but not submitted. {note}")
    try:
        (app_dir / "probation.json").write_text(
            json.dumps(
                {"site": site_key, "job": job["title"], "company": job["company"], "url": page_url, "handler": handler.name,
                 "clean_runs": clean, "needed": probation["clean_runs_to_trust"], "review": ["form_snapshot.png", "answers.json", "fit.json"],
                 "to_trust": f"python sites.py approve {site_key}"},
                indent=2,
            ),
            encoding="utf-8",
        )
    except OSError:
        pass
    if tx:
        tx.mark("needs_review", ats=handler.name, error=note[:300], error_code="probation")
    if newly_trusted:
        released = state.release_probation(site_key)
        print(f"[Probation] '{site_key}' is now trusted; {released} parked job(s) released and will be queued again.")


def _remember_path(state: Any, handler: Any, outcome: str) -> None:
    """After a CONFIRMED submission, keep the agent's walk so the next application on that site replays it (path_memory.py). An
    unconfirmed, rejected or failed attempt never changes a stored path. Never raises."""
    if outcome != "submitted" or state is None or not hasattr(handler, "walked_path"):
        return
    try:
        walked = handler.walked_path()
        if walked:
            import path_memory

            path_memory.save(state, *walked)
    except Exception as e:
        print(f"[Stage 3] Could not remember the application path ({type(e).__name__}: {e}).")


def _save_failure_evidence(session: Any, app_dir: Path, kind: str, error: BaseException) -> None:
    """Keep what the page looked like when the application went wrong (failure.png and failure.json), so the failure can be judged
    without reproducing it: a CAPTCHA that was not one, a "closed" posting that is open, a sign-in wall. Never raises: the failure
    itself is already being handled."""
    try:
        from datetime import datetime, timezone

        info: dict[str, Any] = {"kind": kind, "error": str(error)[:500], "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        shot = session.screenshot() if hasattr(session, "screenshot") else b""
        if shot:
            (app_dir / FAILURE_FILES[0]).write_bytes(shot)
        if hasattr(session, "current_url"):
            info["url"] = session.current_url()
        try:
            from page_state import take_snapshot

            snap = take_snapshot(session)
            info.update(page_type=snap.page_type, title=snap.title[:200], text=snap.text[:1500], errors=snap.errors[:6], captcha=snap.captcha_detail)
        except Exception:
            pass                                                # the picture and the address are still worth keeping
        (app_dir / FAILURE_FILES[1]).write_text(json.dumps(info, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _resolve_outcome(session: Any, handler: Any, job: dict[str, Any], res: Any, baseline_url: str, confirm_timeout: int) -> tuple[str, str]:
    """Decide what the submit click achieved: ('submitted' | 'unconfirmed' | 'rejected', evidence).

    1. the handler's own observation, taken before it dismissed any dialog;
    2. otherwise a confirmation page / marker (the URL must have moved off the pre-submit page);
    3. otherwise reload the posting: sites that remember applications now show it as applied.
    """
    if res.confirmed is True:
        return "submitted", res.evidence
    if res.confirmed is False:
        return "rejected", res.evidence
    if wait_for_confirmation(session, timeout_seconds=confirm_timeout, baseline_url=baseline_url):
        return "submitted", "confirmation page detected"
    try:
        if handler.verify_applied(job):
            return "submitted", "reloading the posting shows it as applied"
    except Exception:
        pass
    return "unconfirmed", res.evidence


def _load_facts_or_empty(cfg: dict[str, Any]) -> dict[str, Any]:
    """Your facts.yaml with what your resumes show (me/resumes, me/experience) underneath it: a value you state always wins."""
    path = cfg.get("paths", {}).get("facts", "facts.yaml")
    try:
        facts = load_facts(path)
    except Exception as e:                       # malformed YAML must not take the daemon down
        print(f"[Stage 3] Could not read {path}: {e}. Continuing without a fact sheet.")
        facts = {}
    else:
        if not facts:
            print(f"[Stage 3] No {path}: only your contact details can be filled in. Create it with: python answers.py facts-init")
    try:
        derived = ensure_derived(cfg)            # re-derived when a resume, the policy or the month changed
        if derived:
            facts = overlay_derived(facts, derived)
            n = len((derived.get("experience") or {}).get("years_by_skill") or {})
            print(f"[Stage 3] Resumes read ({len(derived.get('sources') or [])} files): {derived['experience'].get('total_years')} years of work, "
                  f"{n} technologies with years (what you state in {path} wins).")
            for conflict in derived.get("conflicts") or []:
                print(f"[Stage 3] Your resume versions disagree about a date, the shorter is used: {conflict}")
    except Exception as e:                       # the resumes are a bonus: never let them stop an application cycle
        print(f"[Stage 3] Could not read your resumes ({type(e).__name__}: {e}); using {path} only.")
    return facts


def _clean_lock(user_data_dir: Path) -> None:
    try:
        from import_profile import clean_stale_firefox_lock
        clean_stale_firefox_lock(user_data_dir)
    except Exception:
        pass


def _launch_context(p: Any, browser_type: str, base_data_dir: Path, headless: bool) -> Any:
    """Open the persistent browser context, retrying once and falling back to Chromium for Firefox."""
    user_data_dir = base_data_dir / browser_type
    user_data_dir.mkdir(parents=True, exist_ok=True)
    _clean_lock(user_data_dir)

    # ponytail: persistent context preserves pre-logged-in session cookies/tokens across runs
    launcher = getattr(p, browser_type, p.firefox)
    try:
        return launcher.launch_persistent_context(user_data_dir=str(user_data_dir), headless=headless)
    except Exception as launch_err:
        time.sleep(1)
        _clean_lock(user_data_dir)
        try:
            return launcher.launch_persistent_context(user_data_dir=str(user_data_dir), headless=headless)
        except Exception:
            if browser_type == "firefox":
                print("[Stage 3] Firefox profile locked or busy. Falling back to Chromium...")
                chrom_dir = base_data_dir / "chromium"
                chrom_dir.mkdir(parents=True, exist_ok=True)
                return p.chromium.launch_persistent_context(user_data_dir=str(chrom_dir), headless=headless)
            raise launch_err


def _pause_between_applications(rate_cfg: dict[str, Any], should_stop: Callable[[], bool] | None) -> None:
    """Random human-scale gap between applications (config: stage3.rate_limit.min/max_delay_seconds)."""
    low = float(rate_cfg.get("min_delay_seconds", 0) or 0)
    high = float(rate_cfg.get("max_delay_seconds", low) or 0)
    delay = random.uniform(min(low, high), max(low, high)) if max(low, high) > 0 else 0.0
    deadline = time.monotonic() + delay
    while time.monotonic() < deadline:
        if should_stop and should_stop():
            return
        time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))


ASSISTED_NO_TERMINAL = ("Assisted mode: the form was filled in, but nobody was at a terminal to approve sending it, so it was not sent. "
                        "It is not retried: apply by hand from the posting. To approve submits as they come, run python daemon.py in a "
                        "terminal.")


def _stdin_is_terminal() -> bool:
    try:
        return bool(sys.stdin) and sys.stdin.isatty()
    except (AttributeError, ValueError, OSError):        # no stdin, or a closed one
        return False


def _ask_to_submit(job: dict[str, Any]) -> str | None:
    """Assisted mode's question at the terminal: the answer, lower-cased, or None when nothing can answer (stdin closed)."""
    try:
        return input(f"Form pre-filled for {job.get('title')} @ {job.get('company')}. Submit? [y/N/s]: ").strip().lower()
    except (EOFError, OSError):
        return None


def stage3_run(
    jobs: list[dict[str, Any]],
    profile: dict[str, Any],
    state: Any = None,
    run_id: int | None = None,
    config: dict[str, Any] | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_tick: Callable[[], None] | None = None,
    interactive: bool | None = None,
) -> None:
    """Apply to ``jobs``.

    ``should_stop`` is polled between jobs so the daemon can shut down cleanly instead of being
    killed mid-application; ``on_tick`` is called once per job (the daemon uses it as a heartbeat).
    ``interactive`` says whether someone is at a terminal to approve each submit in assisted mode (default: whether stdin is one).
    Without one (the GUI, Langflow, a daemon started in the background) an assisted job is parked for you instead of sent.
    """
    if not jobs:
        print("[Stage 3] No jobs to apply.")
        return

    cfg = config or {}
    stage3_cfg = cfg.get("stage3", {})
    mode = resolve_mode(profile, stage3_cfg)
    is_dry_run = mode == "dry_run"
    can_ask = _stdin_is_terminal() if interactive is None else bool(interactive)
    max_attempts = stage3_cfg.get("max_attempts", 3)
    if is_dry_run:
        print("[Stage 3] DRY RUN: forms are prepared and screenshotted but nothing is submitted or recorded as an application.")

    rate_cfg = stage3_cfg.get("rate_limit", {})
    print(f"[Stage 3] Daily limit: {limits.describe(profile, stage3_cfg)}.")
    limiter = RateLimiter(
        state=state,
        per_day=limits.daily_cap(profile, stage3_cfg),
        per_domain_per_hour=profile.get("max_applications_per_domain_per_hour", rate_cfg.get("per_domain_per_hour", 5)),
    )
    limited_domains: set[str] = set()
    sign_in_walls: dict[str, int] = {}                 # domain -> postings in a row that sent us to a sign-in page this cycle

    llm_cfg = build_llm_cfg(cfg)                      # the `llm` block plus the optional `models:` roles; each component picks its own model from it
    answers_cfg = {**DEFAULT_ANSWERS_CFG, **cfg.get("answers", {})}
    fit_cfg = {**DEFAULT_FIT_CFG, **cfg.get("fit", {})}
    confirm_timeout = int(stage3_cfg.get("confirmation_timeout_seconds", 20))
    probation = {**DEFAULT_PROBATION, **(cfg.get("agent", {}).get("probation") or {})}
    agent_cfg = {**DEFAULT_AGENT_CFG, **{k: v for k, v in cfg.get("agent", {}).items() if k != "probation"}}
    facts = _load_facts_or_empty(cfg) if (answers_cfg["enabled"] or fit_cfg["enabled"]) else {}
    solver = (
        QuestionSolver(profile, facts, llm_cfg, answers_cfg, bank_get=state.get_answer if state else None, passages=PassageStore(cfg))
        if answers_cfg["enabled"] else None
    )
    if solver is not None and state is not None:
        try:                                         # a new fact, or a resume you just edited, un-parks the jobs that were waiting on it
            resolved, requeued = release_answerable(state, AnswerContext(profile=profile, facts=facts, cfg=answers_cfg, bank_get=state.get_answer))
            if resolved or requeued:
                print(f"[Stage 3] {resolved} parked question(s) can now be answered from your facts and resumes; {requeued} job(s) queued again.")
        except Exception as e:                       # never let housekeeping stop a cycle
            print(f"[Stage 3] Could not re-check the parked questions ({type(e).__name__}: {e}).")
    location_cfg = {**DEFAULT_LOCATION_CFG, **((cfg.get("stage2") or {}).get("location") or {})}
    candidate = candidate_from(facts, profile) if location_cfg["enabled"] else None
    jobs = queue_order(jobs, location_cfg)           # stage2.location.preferred first, then highest composite priority (whoever built the list)
    fit_gate = None
    if fit_cfg["enabled"]:
        fit_gate = build_fit_gate(
            FitScorer(profile, facts, llm_cfg, fit_cfg, state),
            lambda j: Path("applications") / _safe_dirname(str(j.get("id", j["apply_url"]))),
            location_check=(lambda j, text: location_verdict({**j, "description": text}, candidate, location_cfg)) if candidate else None,
        )

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("[Stage 3] Playwright is not installed. Run: pip install playwright && playwright install chromium")
        return

    # In autonomous mode, run headless unless user configures otherwise
    headless = is_dry_run or mode == "autonomous"
    browser_cfg = cfg.get("browser", {})
    browser_type = browser_cfg.get("type", "firefox").lower()
    base_data_dir = Path(browser_cfg.get("user_data_dir", "./.browser_profile")).resolve()

    with sync_playwright() as p:
        context = _launch_context(p, browser_type, base_data_dir, headless)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            session = PlaywrightSession(page, context)

            for job_index, job in enumerate(jobs):
                if should_stop and should_stop():
                    print("[Stage 3] Shutdown requested. Stopping before the next application.")
                    break
                if on_tick:
                    on_tick()

                job_id = str(job.get("id", job["apply_url"]))
                url = job["apply_url"]

                if state and state.is_already_submitted(url, max_attempts=max_attempts):
                    print(f"[Stage 3] Skipping already handled job: {job['title']} @ {job['company']}")
                    continue

                # A dry run submits nothing, so the submission budget does not apply to it.
                blocked = None if is_dry_run else limiter.blocked_reason(url)
                if blocked == "daily":
                    print("[Stage 3] Daily application limit reached. Stopping for this cycle.")
                    if state:
                        for waiting in jobs[job_index:]:
                            state.log_event("INFO", "stage3", "application_deferred", "Waiting: daily application limit reached.", run_id=run_id, job_id=str(waiting.get("id", waiting["apply_url"])))
                    break
                if blocked == "domain":
                    if state:
                        state.log_event("INFO", "stage3", "application_deferred", "Waiting: hourly limit for this job site reached.", run_id=run_id, job_id=job_id)
                    domain = extract_domain(url)
                    if domain not in limited_domains:
                        limited_domains.add(domain)
                        print(f"[Stage 3] Hourly limit reached for {domain}. Skipping its remaining jobs this cycle.")
                    continue
                if sign_in_walls.get(extract_domain(url), 0) >= SIGN_IN_WALLS_BEFORE_GIVING_UP:
                    continue                                    # already reported: this site waits for a fresh sign-in

                handler_cls = pick_handler(url)
                if handler_cls is AgentHandler and not agent_cfg.get("enabled", True):
                    handler_cls = FallbackHandler               # agent switched off: unknown sites are refused, not guessed at
                handler = handler_cls(session)
                handler.agent_cfg, handler.llm_cfg = agent_cfg, llm_cfg
                # Reusable paths (path_memory.py): saved only after a confirmed submit; a dry run writes nothing, drift counts included.
                handler.path_store = None if is_dry_run else state

                app_dir = Path("applications") / _safe_dirname(job_id)
                app_dir.mkdir(parents=True, exist_ok=True)
                for stale in FAILURE_FILES:
                    try:
                        (app_dir / stale).unlink(missing_ok=True)
                    except OSError:
                        pass
                if solver:
                    solver.begin_job(app_dir)
                    handler.solver = solver
                handler.before_fill = fit_gate
                handler.trace_dir = app_dir / "trace"

                print(f"\n[Stage 3] Processing: {job['title']} @ {job['company']} via {handler.name}")

                # A dry run must not touch application state: it would consume retry attempts and
                # could block the real run later. It is recorded in the events log instead.
                tx_ctx = state.transaction(job_id, run_id or 1, mode, evidence_dir=app_dir) if (state and not is_dry_run) else None
                tx = None
                submit_attempted = False
                try:
                    if tx_ctx:
                        tx = tx_ctx.__enter__()
                        tx.record_target(job.get("apply_url") or url)       # crash recovery: where this attempt was going
                        session.before_advance = tx.stamp_advanced          # ... and whether anything was clicked forward

                    job_profile, resume_note = resume_pick.for_job(profile, job) if stage3_cfg.get("resume_per_job", True) else (profile, "")
                    if resume_note:
                        print(f"[Stage 3] Resume for this job: {resume_note}")
                    if not is_dry_run and profile.get("auto_submit_require_known_salary"):
                        salary = job.get("salary_min")
                        floor = profile.get("min_salary") or 0
                        if not isinstance(salary, (int, float)) or salary < floor:
                            tx.mark("needs_review", ats=handler.name, error="Confirm annual salary meets your minimum before applying.", error_code="salary_review")
                            continue
                    if not is_dry_run and profile.get("auto_submit_require_known_location"):
                        city = str(profile.get("auto_submit_local_city") or "").casefold()
                        if not job.get("remote") and (not city or city not in str(job.get("location", "")).casefold()):
                            tx.mark("needs_review", ats=handler.name, error="Confirm this job is remote or located in your target city before applying.", error_code="location_review")
                            continue
                    handler.prepare(
                        job_profile,
                        job,
                        checkpoint_callback=(lambda step: tx.checkpoint(step)) if tx else None,
                    )
                    sign_in_walls.pop(extract_domain(url), None)      # a usable page: the session on this site is fine

                    # Save screenshot
                    screenshot_bytes = session.screenshot()
                    if screenshot_bytes:
                        (app_dir / "form_snapshot.png").write_bytes(screenshot_bytes)

                    if is_dry_run:
                        print(f"[Stage 3] [DRY RUN] Completed form prep for {job['title']}. Screenshot saved.")
                        if state and probation["enabled"]:
                            _count_clean_run(state, session.current_url(), job_id, probation)
                        _handle_recruiter_outreach(session, job, profile, state, job_id, app_dir, cfg, is_dry_run=True)
                        if state:
                            state.log_event(
                                "INFO",
                                "stage3",
                                "dry_run_prepared",
                                json.dumps({"title": job["title"], "company": job["company"], "ats": handler.name, "url": url}),
                                run_id=run_id,
                                job_id=job_id,
                            )
                        continue

                    if mode == "assisted":
                        # Human approval hook
                        user_ok = _ask_to_submit(job) if can_ask else None
                        if user_ok is None:                         # nobody at a terminal to ask: park it, never send unapproved
                            print(f"[Stage 3] Assisted mode but no terminal to approve {job['title']}: parked for you, not sent.")
                            if tx:
                                tx.mark("needs_review", ats=handler.name, error=ASSISTED_NO_TERMINAL, error_code="assisted_approval")
                            continue
                        if user_ok != "y":
                            if tx:
                                tx.mark("skipped", ats=handler.name)
                            continue
                    else:
                        print(f"[Stage 3] Autonomous submit triggered for {job['title']}...")

                    site_key = site_fingerprint(session.current_url())
                    if state and probation["enabled"] and not state.site_is_trusted(site_key, probation["clean_runs_to_trust"]):
                        _hold_for_probation(state, tx, handler, job, job_id, app_dir, site_key, session.current_url(), probation)
                        continue

                    baseline_url = session.current_url()
                    if on_tick:
                        on_tick()
                    if should_stop and should_stop():
                        if tx:
                            tx.mark("needs_review", ats=handler.name, error="Stopped before submission. Prepared application was not sent.", error_code="stopped")
                        continue
                    submit_attempted = True
                    if tx:
                        tx.stamp_submit_click()                     # committed BEFORE the click: a crash from here on may have applied
                    res = handler.submit()
                    if not res.ok:
                        # Nothing was clicked (e.g. the posting sends you to the employer's own site).
                        submit_attempted = False
                        if tx:
                            tx.clear_submit_click()
                        print(f"[Stage 3] No automated submit available for {job['title']} ({res.raw.get('status')}). Parked for manual review.")
                        if tx:
                            tx.mark("needs_review", ats=handler.name, error=f"no automated submit: {res.raw.get('status', 'unknown')}")
                        continue

                    outcome, evidence = _resolve_outcome(session, handler, job, res, baseline_url, confirm_timeout)
                    if outcome == "rejected":
                        # The site refused the submit (visible form errors): nothing was sent, a human has to look. The click stamp
                        # stays: the row leaves in_progress with the mark below, and "refused" is read from the page, so it may be wrong.
                        submit_attempted = False
                        print(f"[Stage 3] The form rejected the submit for {job['title']}: {evidence}")
                        if tx:
                            tx.mark("needs_review", ats=handler.name, error=evidence[:300], error_code="rejected_by_form")
                        continue

                    print(f"[Stage 3] Application result: {outcome}" + (f" ({evidence})" if evidence else ""))
                    if tx:
                        tx.mark(outcome, ats=handler.name, ats_id=res.ats_id, error=evidence[:300] if outcome == "unconfirmed" else None)
                    limiter.record(url, job_id)
                    if outcome == "submitted" and state:
                        state.record_site_submission(site_key)         # proof that this kind of site works end to end
                    _remember_path(state, handler, outcome)
                    if outcome == "submitted":  # never tell a recruiter "I applied" for an unconfirmed attempt
                        _handle_recruiter_outreach(session, job, profile, state, job_id, app_dir, cfg, is_dry_run=False)

                except CaptchaEncountered as e:
                    print(f"[Stage 3] CAPTCHA detected for {job['title']} @ {job['company']}: {e}. Marking skipped.")
                    _save_failure_evidence(session, app_dir, "captcha", e)
                    if tx:
                        tx.mark("skipped", ats=handler.name, error=f"CAPTCHA encountered: {e}"[:300])
                except ManualStepRequired as e:
                    # A verification code sent to your email, a new account to create: only you can do it. It waits for you (never
                    # retried blindly), with the exact obstacle as its reason and the page it showed.
                    print(f"[Stage 3] {job['title']} @ {job['company']}: {e}. Parked for you.")
                    _save_failure_evidence(session, app_dir, e.error_code, e)
                    if tx:
                        tx.mark("needs_review", ats=handler.name, error=str(e)[:300], error_code=e.error_code)
                except LoginRequired as e:
                    print(f"[Stage 3] Login required for {job['title']} @ {job['company']}. Marking skipped.")
                    _save_failure_evidence(session, app_dir, "login", e)
                    domain = extract_domain(url)
                    sign_in_walls[domain] = walls = sign_in_walls.get(domain, 0) + 1
                    if tx:
                        tx.mark("skipped", ats=handler.name, error="Login required")
                        tx.refund_attempt()           # the session's fault, not this job's: a signed-out browser must not use up every job's attempts
                        try:                          # "Sign in and continue" (resume_login.py) opens this page
                            tx.record_login_url(session.current_url() if hasattr(session, "current_url") else "")
                        except Exception:
                            pass
                    if walls == SIGN_IN_WALLS_BEFORE_GIVING_UP:
                        print(f"[Stage 3] {walls} postings in a row on {domain} sent the browser to a sign-in page: the session has probably expired, so "
                              f"that site's remaining jobs wait for the next cycle. Sign in again in the bot's own browser, for example: "
                              f"python daemon.py --login https://{domain}/login")
                        if state:
                            state.log_event("WARN", "stage3", "signed_out", json.dumps({"site": domain, "postings": walls}), run_id=run_id, job_id=job_id)
                except DuplicateApplication:
                    print(f"[Stage 3] Duplicate detected for {job['title']} @ {job['company']}.")
                    if tx:
                        tx.mark("duplicate", ats=handler.name)
                except PostingClosed as e:
                    print(f"[Stage 3] {job['title']} @ {job['company']}: {e}")
                    _save_failure_evidence(session, app_dir, "closed", e)          # permanent, so keep what it saw: a wrong "closed" loses the job for good
                    if tx:
                        tx.mark("skipped", ats=handler.name, error=str(e)[:300], error_code="closed")   # permanent: the posting is gone
                except NotAFit as e:
                    print(f"[Stage 3] Skipping {job['title']} @ {job['company']}: {e.summary}")
                    if tx:
                        # error_code makes this skip permanent (a CAPTCHA skip, which has none, stays retryable). A verdict is
                        # permanent; "the model could not be asked" is not a verdict, so that one is tried again next cycle.
                        unassessed = e.details.get("error") in ("llm_error", "review_unavailable")
                        tx.mark("skipped", ats=handler.name, error=e.summary[:300], **({} if unassessed else {"error_code": "not_a_fit"}))
                        if unassessed:
                            tx.refund_attempt()           # not the job's fault: a long outage must not block it for good
                    elif state:
                        state.log_event("INFO", "stage3", "dry_run_not_a_fit", json.dumps(e.details)[:2000], run_id=run_id, job_id=job_id)
                except FitDisputed as e:
                    print(f"[Stage 3] Parked {job['title']} @ {job['company']}: {e.summary}. Decide with: python fit_review.py list")
                    if tx:
                        tx.mark("needs_review", ats=handler.name, error=e.summary[:300], error_code="fit_disagreement")   # blocks retries until you decide
                    elif state:
                        state.log_event("INFO", "stage3", "dry_run_fit_disputed", json.dumps(e.details)[:2000], run_id=run_id, job_id=job_id)
                except NeedsHumanInput as e:
                    print(f"[Stage 3] {job['title']} @ {job['company']}: {e}. Parked; see: python answers.py pending")
                    if state:
                        state.add_pending_questions(job_id, e.questions)
                    if tx:
                        tx.mark("needs_review", ats=handler.name, error=str(e)[:300], error_code="needs_answers")
                    elif state:
                        state.log_event("INFO", "stage3", "dry_run_needs_answers", json.dumps(e.questions)[:2000], run_id=run_id, job_id=job_id)
                except Exception as e:
                    print(f"[Stage 3] Error during application: {e}")
                    # Once the submit button may have been clicked the outcome is unknown, and an
                    # unknown outcome must block retries (unconfirmed) rather than invite a duplicate.
                    may_have_submitted = submit_attempted and not isinstance(e, UnsupportedForm)
                    _save_failure_evidence(session, app_dir, "unconfirmed" if may_have_submitted else "failed", e)
                    if tx:
                        tx.mark("unconfirmed" if may_have_submitted else "failed", ats=handler.name, error=str(e),
                                error_code=None if may_have_submitted else getattr(e, "error_code", None))   # LimitReached: "limit"
                finally:
                    session.before_advance = None
                    if tx_ctx:
                        try:
                            tx_ctx.__exit__(None, None, None)
                        except Exception:
                            pass

                if hasattr(session, "restore_main"):
                    session.restore_main()
                if submit_attempted:
                    _pause_between_applications(rate_cfg, should_stop)
        finally:
            try:
                context.close()
            except Exception:
                pass
