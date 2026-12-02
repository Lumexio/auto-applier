"""What the application agent sees: a compact, frame-aware snapshot of the current page.

The browser-side script gathers the visible text, every clickable thing, file inputs and visible error messages
from the page and all its iframes (and open shadow roots). Python then decides what each button *is*
(``classify_action``) and what kind of page this is (``classify_page``). Both are deterministic: the model only
ever chooses between actions this module has already judged safe, so a page can not talk it into anything else.
"""

from __future__ import annotations

import hashlib
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

from form_questions import JS_PRELUDE, Question, parse_questions

# Browser-side: which CAPTCHA frames on this page are a CHALLENGE a person must act on? Used by the page snapshot (the agent) and,
# through CAPTCHA_PROBE_JS, by the form handlers, so both ask the same question.
#
# Invisible reCAPTCHA / hCaptcha / Turnstile live in iframes too (Greenhouse puts one on every application form), but they show
# nothing and score the visitor silently: they are not a challenge and must never stop an application. To a naive check they
# look like one (a real iframe with a layout box), so each is excluded by what it says about itself or where it sits:
#   * the reCAPTCHA corner badge (.grecaptcha-badge) and any frame whose address says size=invisible / checkbox-invisible
#   * frames too small to hold a checkbox (this also covers display:none, which leaves a frame with no size), parked above the
#     page, or mostly outside the window on either side (the badge hangs off the right edge)
#   * frames that are hidden: reCAPTCHA keeps its puzzle (bframe) in a wrapper that is visibility:hidden / opacity:0 until it
#     decides to challenge, so a hidden puzzle is no challenge and a shown one is
# This only decides whether to STOP. Nothing here solves or avoids a challenge: when one is on screen the application is skipped.
CAPTCHA_FN = r"""
  const captchaChallenges = () => {
    const shown = (el) => {
      if (getComputedStyle(el).visibility === 'hidden') return false;                 // inherited, so a hidden wrapper is seen here
      for (let e = el; e && e.nodeType === 1; e = e.parentElement || (e.getRootNode() && e.getRootNode().host)) {
        if (parseFloat(getComputedStyle(e).opacity) === 0) return false;               // opacity multiplies down the tree
      }
      return true;
    };
    const found = [];
    for (const f of deepAll(document, 'iframe')) {
      const src = f.src || '';
      if (!/recaptcha|hcaptcha|turnstile|challenges\.cloudflare|captcha/i.test(src)) continue;
      if (f.closest('.grecaptcha-badge') || /[?&#]size=invisible/i.test(src) || /frame=checkbox-invisible/i.test(src)) continue;
      const r = f.getBoundingClientRect();
      if (r.width < 100 || r.height < 40) continue;
      if (r.bottom + window.scrollY <= 0) continue;
      const onScreen = Math.min(r.right, window.innerWidth) - Math.max(r.left, 0);
      if (onScreen < r.width * 0.6) continue;
      if (!shown(f)) continue;
      found.push({
        provider: /hcaptcha/i.test(src) ? 'hcaptcha' : /turnstile|challenges\.cloudflare/i.test(src) ? 'turnstile' : /recaptcha/i.test(src) ? 'recaptcha' : 'captcha',
        kind: /bframe|frame=challenge/i.test(src) ? 'puzzle' : 'checkbox',
        w: Math.round(r.width), h: Math.round(r.height),
      });
    }
    return found;
  };
"""
CAPTCHA_PROBE_JS = "() => {" + JS_PRELUDE + CAPTCHA_FN + " return captchaChallenges(); }"

_SNAPSHOT_BODY = r"""
  const base = (opts && opts.base) || 1;
  deepAll(document, '[data-aa-act], [data-aa-file]').forEach((e) => {
    e.removeAttribute('data-aa-act');
    e.removeAttribute('data-aa-file');
  });

  const dialogs = deepAll(document, '[role="dialog"], [aria-modal="true"], dialog[open]').filter(isVisible);
  const scope = dialogs.length ? dialogs[dialogs.length - 1]
    : (document.querySelector('main, [role="main"]') || document.body);
  const text = ((scope && scope.innerText) || '').replace(/[ \t]+/g, ' ').replace(/\n{3,}/g, '\n\n').trim().slice(0, 6000);

  const inChrome = (el) => !!el.closest('nav, header, footer, [role="navigation"], [role="banner"], [role="contentinfo"]');
  const actions = [];
  let n = 0;
  for (const el of deepAll(document, 'button, a[href], [role="button"], [role="link"], input[type="submit"], input[type="button"], [class*="dropzone" i]')) {
    if (!isVisible(el) || el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
    if (dialogs.length && !scope.contains(el)) continue;          // a dialog is open: the page behind it is not actionable
    const label = clean(el.getAttribute('aria-label') || el.innerText || el.value || el.getAttribute('title') || '').slice(0, 90);
    if (!label) continue;
    const id = base + n++;
    el.setAttribute('data-aa-act', String(id));
    let near = '';                                   // what surrounds an upload button ("Resume/CV *"): the button alone may only say "Upload"
    if (/upload|attach|browse|choose|select (a )?file|drop|add (a |your )?(resume|cv|file)/i.test(label)) {
      let up = el.parentElement;
      for (let hop = 0; up && hop < 4 && !up.matches('form, body, main, [role="dialog"]'); hop++, up = up.parentElement) {
        const around = clean(up.innerText || '');
        if (around.length > label.length + 3) { near = around.slice(0, 140); break; }
      }
    }
    actions.push({
      id, label, near, tag: el.tagName.toLowerCase(), role: el.getAttribute('role') || '', type: (el.getAttribute('type') || '').toLowerCase(),
      href: el.tagName === 'A' ? el.href : '', target: el.getAttribute('target') || '',
      in_form: !!el.closest('form, [role="dialog"]'), chrome: inChrome(el) && !el.closest('form, [role="dialog"], dialog'),
    });
    if (actions.length >= 60) break;
  }

  const files = deepAll(document, 'input[type="file"]').map((el, i) => {
    const id = base + i;
    el.setAttribute('data-aa-file', String(id));
    const label = labelFor(el) || '';
    return { id, label, name: el.name || '', accept: el.getAttribute('accept') || '', multiple: !!el.multiple,
             required: isRequired(el, label), has_file: !!(el.files && el.files.length) };
  });

  const errors = [];
  const errorNodes = deepAll(document, '[role="alert"], [aria-live="assertive"], .error, .errors, .error-message, [class*="error-message" i], ' +
    '[class*="field-error" i], [class*="invalid-feedback" i], .field_with_errors, .artdeco-inline-feedback--error, [aria-invalid="true"]');
  for (const e of errorNodes) {
    if (!isVisible(e)) continue;
    const t = clean(e.getAttribute('aria-invalid') === 'true' ? ('Invalid: ' + (labelFor(e) || 'a field')) : textOf(e)).slice(0, 140);
    if (t.length >= 3 && !errors.includes(t)) errors.push(t);
    if (errors.length >= 6) break;
  }

  return {
    url: location.href, title: document.title, text, actions, files, errors,
    password: deepAll(document, 'input[type="password"]').some(isVisible),
    captcha: captchaChallenges().length > 0,
    captcha_detail: captchaChallenges().slice(0, 3).map((c) => c.provider + ' ' + c.kind + ' ' + c.w + 'x' + c.h).join(', '),
  };
"""

SNAPSHOT_JS = "(opts) => {" + JS_PRELUDE + CAPTCHA_FN + _SNAPSHOT_BODY + "}"


@dataclass
class Action:
    id: int
    label: str
    tag: str = "button"
    role: str = ""
    type: str = ""
    href: str = ""
    target: str = ""
    in_form: bool = False
    chrome: bool = False
    frame: int = 0
    category: str = "other"
    near: str = ""                              # the text around an upload button, e.g. "Resume/CV * Upload"
    on_form_page: bool = True                   # set by classification: did the page show form fields? (unknown: assume it did)


@dataclass
class FileField:
    id: int
    label: str = ""
    name: str = ""
    accept: str = ""
    multiple: bool = False
    required: bool = False
    has_file: bool = False
    frame: int = 0

    @property
    def kind(self) -> str:
        return upload_kind(f"{self.label} {self.name}")


_COVER = re.compile(r"cover|letter", re.IGNORECASE)
_RESUME = re.compile(r"resume|résumé|\bcv\b|curricul", re.IGNORECASE)


def upload_kind(words: str) -> str:
    """resume | cover_letter | other: which document a file slot or upload button is for."""
    if _COVER.search(words):
        return "cover_letter"
    if _RESUME.search(words):
        return "resume"
    return "other"


def upload_button_kind(label: str, near: str) -> str:
    """The same for a button: its own words first, then the text around it, and only when that names one document (a wide wrapper that
    holds both a resume and a cover letter slot says nothing about this button)."""
    kind = upload_kind(label)
    if kind != "other":
        return kind
    cover, resume = bool(_COVER.search(near)), bool(_RESUME.search(near))
    return "cover_letter" if cover and not resume else "resume" if resume and not cover else "other"


@dataclass
class PageSnapshot:
    url: str = ""
    title: str = ""
    text: str = ""
    actions: list[Action] = field(default_factory=list)
    files: list[FileField] = field(default_factory=list)
    questions: list[Question] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    password: bool = False
    captcha: bool = False
    captcha_detail: str = ""                     # what was seen, e.g. "recaptcha checkbox 304x78": evidence for a skip that looks wrong
    page_type: str = "unknown"

    def signature(self) -> str:
        """Stable identity of what is on screen, so a loop (the same page again) can be recognised."""
        path = urllib.parse.urlparse(self.url).path
        parts = [path, self.title, re.sub(r"\s+", " ", self.text[:300]).lower(),
                 "|".join(sorted(a.label.lower() for a in self.actions)), "|".join(sorted(q.label.lower() for q in self.questions))]
        return hashlib.sha1("\n".join(parts).encode("utf-8")).hexdigest()[:16]

    def required_gaps(self) -> list[str]:
        """Required things that are still empty: questions without a value and required file inputs without a file."""
        gaps = [q.label or "(unlabelled field)" for q in self.questions if q.required and not q.value]
        gaps += [f"upload: {f.label or f.name or 'file'}" for f in self.files if f.required and not f.has_file]
        return gaps


# --------------------------------------------------------------------------- what is a button?

_NEVER = re.compile(
    r"\b(delete|remove|withdraw|discard|sign ?out|log ?out|deactivate|unsubscribe|create (an? )?(account|profile)|register|sign ?up|"
    r"join( now| us| our)?|download|print|share|refer(ral)?|job alerts?|create alert|subscribe|follow|report|flag|feedback|contact us|"
    r"help center|faq|privacy( policy)?|terms|cookie (policy|settings|preferences)|manage (cookies|preferences)|"
    r"customi[sz]e (cookies|cookie settings|(cookie )?preferences)|save (this )?job|save for later|"
    r"save (as )?draft|continue later|talent (network|community)|apply with (linkedin|indeed|google|facebook|seek|xing|apple)|"
    r"sign in( with)?|continue with (google|linkedin|facebook|apple|email)|log ?in( with)?|talk to|chat( with)?|watch|learn more|"
    r"view (all )?jobs|see (all )?jobs|search jobs|careers home)\b|^help$",
    re.IGNORECASE,
)
_COOKIE_REJECT = re.compile(
    r"\b(reject( all)?|decline( all)?|deny( all)?|only (necessary|essential|required)|(necessary|essential|required) (cookies )?only|refuse( all)?)\b",
    re.IGNORECASE,
)
_REVIEW_AND_SUBMIT = re.compile(r"review (and|&|\+) submit", re.IGNORECASE)
_SUBMIT = re.compile(r"\b(submit|send (my |your )?application|finish application|complete (my |your )?application|confirm (and|&) submit)\b", re.IGNORECASE)
_UPLOAD = re.compile(r"\b(upload|attach|choose (a )?file|browse|select (a )?file|add (a |your )?(resume|cv|file))\b", re.IGNORECASE)
_NEXT = re.compile(
    r"^(next( step)?|continue|save (and|&) continue|proceed|go to next( step)?|continue (to|with) [\w ]+|next:? [\w ]+|forward)\W*$",
    re.IGNORECASE,
)
_REVIEW = re.compile(r"\breview\b", re.IGNORECASE)
_APPLY = re.compile(
    r"\b(apply( now| today| here| online)?|apply (for|to) (this|the) (job|position|role|opening)|start (your |an? |my )?application|"
    r"begin (your )?application|i'?m interested|express (your )?interest|easy apply)\b",
    re.IGNORECASE,
)
_BACK = re.compile(r"^(back|previous|go back|cancel|close|dismiss|no|exit|skip)\W*$", re.IGNORECASE)
# Keyboard shortcuts within the page ("Skip to main content", LinkedIn's "Close jump menu"): they only move the focus, and on a form
# page an unknown button stops the agent, so these alone made it give up on LinkedIn and Dropbox postings.
_JUMP = re.compile(r"^(skip to\b.*|skip (navigation|nav|links)|(open|close) jump menu)$", re.IGNORECASE)

SAFE_CATEGORIES = ("apply", "next", "review", "submit", "other")


def cannot_send(a: Any) -> bool:
    """True for a click that cannot send an application: a cookie-banner button, or the "Apply" that opens the form on a page that
    shows no form fields yet. Crash recovery does not count these as moving the form forward (PlaywrightSession.click_action), so an
    attempt that died right after them is simply tried again. An "Apply" on a page that already shows a form is NOT exempt: some
    sites put the button that sends the form outside the <form> element."""
    category = str(getattr(a, "category", "") or "")
    return category.startswith("cookie_") or (category == "apply" and not getattr(a, "on_form_page", True))


def classify_action(a: Action, page_has_form: bool, cookie_banner: bool = False) -> str:
    """Decide what clicking this would do. Anything destructive, off-purpose or account-related is ``never``."""
    label = a.label.strip()
    href = (a.href or "").strip().lower()
    if href.startswith(("mailto:", "tel:", "javascript:", "blob:", "data:")) or re.search(r"\.(pdf|docx?|zip)(\?|$)", href):
        return "never"
    if cookie_banner and not a.in_form:
        if _COOKIE_REJECT.search(label):
            return "cookie_reject"
        if re.search(r"\b(accept|allow|agree|got it|ok|okay)\b", label, re.IGNORECASE):
            return "cookie_accept"
    if _NEVER.search(label) or _JUMP.match(label):
        return "never"
    if _UPLOAD.search(label) and not _SUBMIT.search(label):
        return "upload"
    if _REVIEW_AND_SUBMIT.search(label):
        return "review"
    if _SUBMIT.search(label):
        return "submit"
    if _NEXT.match(label):
        return "next"
    if _REVIEW.search(label):
        return "review"
    if _APPLY.search(label):
        # "Apply" on a page that already shows the form, inside that form, is the submit button.
        return "submit" if (page_has_form and a.in_form) else "apply"
    if _BACK.match(label):
        return "back"
    return "other"


# --------------------------------------------------------------------------- what kind of page is this?

_CONFIRMED = re.compile(
    r"thank(s| you) for (applying|your (application|interest|submission))|(your )?application (has been |was )?(successfully )?(received|submitted|sent)|"
    r"we('ve| have) received your application|successfully (applied|submitted)|application complete",
    re.IGNORECASE,
)
_CLOSED = re.compile(
    r"no longer (accepting|available|open)|(position|job|role|posting|vacancy|opening) (has been |is |was )?(filled|closed|expired|removed)|"
    r"this (job|position|role|posting) (is )?(closed|expired|unavailable)|applications? (are |is )?(now )?closed",
    re.IGNORECASE,
)
_ALREADY = re.compile(r"(you('ve| have) )?already (applied|submitted)|duplicate application", re.IGNORECASE)
_LOGIN_TEXT = re.compile(r"(sign|log) in to (continue|apply|your account)|create an account to apply|please (sign|log) in|sign in or create", re.IGNORECASE)
# The page asks for a CODE the site just sent to your email or phone: only you can supply it. Only phrases that say a code was sent
# or must be entered (a "verification", "security", "one-time" or "N-digit" one): not a posting that says candidates "are sent a link
# to a coding test", a hint asking you to "verify your email address is correct", or a referral code field. classify_page also
# requires a short page with no Apply button and no email field of its own.
_VERIFY_CODE = re.compile(
    r"\b(we('ve| have)?|has been|was|have been) (just )?(sent|emailed|texted) (you )?an? (\d+[- ]digit )?(verification |security |confirmation |one[- ]time )?code\b|"
    r"\benter the (\d+[- ]digit |verification |security |confirmation |one[- ]time )+code\b|"
    r"\bcheck your (email|inbox) for (a|the|your) (\d+[- ]digit )?(verification |security |one[- ]time )?code\b|"
    r"\b(verification|security|one[- ]time) code (was|has been) sent\b|"
    r"\bverify your email( address)? (to continue|to apply|before (you )?continu\w*)",
    re.IGNORECASE,
)
_VERIFY_MAX_TEXT = 2000           # a verification screen is short; a long page with such a phrase is a posting or a form that mentions it
# Signing UP: a password to choose AND confirm (two password fields), not signing in. Only you should create accounts in your name.
_SIGN_UP = re.compile(r"\bconfirm (your |the )?(new )?password\b|\bre-?enter (your |the )?(new )?password\b|\brepeat (your |the )?(new )?password\b",
                      re.IGNORECASE)


def _asks_for_verification_code(snap: "PageSnapshot") -> bool:
    if len(snap.text) > _VERIFY_MAX_TEXT or not _VERIFY_CODE.search(snap.text):
        return False
    if any(a.category == "apply" for a in snap.actions):
        return False                                       # a job page that merely describes the hiring process
    if len(snap.questions) > 2 or any(q.input_type == "email" or "email" in q.label.lower() for q in snap.questions):
        return False                                       # a form step (it asks for your email; it does not want a code from it)
    return True


def classify_page(snap: PageSnapshot) -> str:
    """confirmed | already_applied | closed | captcha | email_verification | account_creation | login | form | job_page | unknown
    (first match wins)."""
    text = snap.text
    if snap.captcha:
        return "captcha"
    has_form = bool(snap.questions or snap.files)
    if _CONFIRMED.search(text) and not has_form and not any(a.category == "submit" for a in snap.actions):
        return "confirmed"
    if _ALREADY.search(text) and not has_form:
        return "already_applied"
    if _CLOSED.search(text) or re.search(r"\b404\b|not found", snap.title, re.IGNORECASE):
        return "closed"
    if _asks_for_verification_code(snap):
        return "email_verification"
    if snap.password and _SIGN_UP.search(text):
        return "account_creation"
    if snap.password or (_LOGIN_TEXT.search(text) and len(snap.questions) <= 2):
        return "login"
    if has_form:
        return "form"
    if any(a.category == "apply" for a in snap.actions):
        return "job_page"
    return "unknown"


def build_snapshot(raw_frames: list[dict[str, Any]], questions: list[Question]) -> PageSnapshot:
    """Merge the per-frame results (main frame first) into one classified snapshot."""
    snap = PageSnapshot(questions=questions)
    texts: list[str] = []
    for fr in raw_frames:
        index = int(fr.get("frame", 0))
        if index == 0:
            snap.url, snap.title = str(fr.get("url", "")), str(fr.get("title", ""))
        texts.append(str(fr.get("text", "")))
        snap.password = snap.password or bool(fr.get("password"))
        snap.captcha = snap.captcha or bool(fr.get("captcha"))
        snap.captcha_detail = snap.captcha_detail or str(fr.get("captcha_detail") or "")
        for e in fr.get("errors", []):
            if str(e).strip().rstrip('.').casefold() == 'job moved to in progress under clicked apply':
                continue  # LinkedIn tracking notification, not a validation error.
            if e not in snap.errors:
                snap.errors.append(e)
        snap.actions += [Action(frame=index, **{k: v for k, v in a.items() if k in Action.__dataclass_fields__}) for a in fr.get("actions", [])]
        snap.files += [FileField(frame=index, **{k: v for k, v in f.items() if k in FileField.__dataclass_fields__}) for f in fr.get("files", [])]
    snap.text = "\n".join(t for t in texts if t.strip())[:8000]

    has_form = bool(snap.questions or snap.files)
    banner = bool(re.search(r"cookie|consent", snap.text, re.IGNORECASE))
    for a in snap.actions:
        a.category = classify_action(a, has_form, banner)
        a.on_form_page = has_form
    snap.page_type = classify_page(snap)
    return snap


def take_snapshot(session: Any) -> PageSnapshot:
    """Snapshot the session's page and all its frames. A session that cannot do this yields an empty, unknown page."""
    raw = getattr(session, "snapshot_raw", None)
    frames = raw() if callable(raw) else []
    extract = getattr(session, "extract_questions", None)
    try:
        questions = parse_questions(extract()) if callable(extract) else []
    except Exception:
        questions = []
    return build_snapshot(frames, questions)
