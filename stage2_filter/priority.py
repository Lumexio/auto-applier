"""Composite queue priority with a plain-language explanation (no model needed).

Three parts, each 0..1, weighted (``stage2.priority.weights`` in the config):

* skills   - the stage 2 fit score (``job["score"]``: skills found in the posting plus a seniority bonus);
* location - a preferred country named, a remote posting, or no place said;
* salary   - meets your ``min_salary`` floor, not listed, or possibly under it.

Postings that are plainly below the floor or in a place you cannot work were already dropped by the filters;
this only orders what is left. Preferred countries stay a strict tier on top (``queue_order``), exactly as before.
"""

from __future__ import annotations

from typing import Any

from .location import _ON_SITE, _REMOTE, location_tier, preferred_codes, prioritize
from .places import fold, places_in
from .relevance import skill_in

DEFAULT_PRIORITY_CFG: dict[str, Any] = {
    "weights": {"skills": 0.6, "location": 0.25, "salary": 0.15},
    "high": 0.70,      # at or above: "High priority"
    "medium": 0.45,    # at or above: "Medium priority"; below: "Low priority"
}
MAX_SKILLS_NAMED = 3


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _money(amount: float, currency: str) -> str:
    short = f"{amount / 1000:g}k" if amount >= 1000 else f"{amount:g}"
    return f"${short}" if currency.upper() in ("", "USD") else f"{short} {currency.upper()}"


def _skills_part(job: dict[str, Any], profile: dict[str, Any]) -> str:
    skills = [s.strip() for s in profile.get("skills") or [] if isinstance(s, str) and s.strip()]
    if not skills:
        return "profile lists no skills"
    description = str(job.get("description") or "")
    blob = f"{job.get('title') or ''} {description}"
    matched = [s for s in skills if skill_in(blob, s)]
    text = f"matches {len(matched)}/{len(skills)} skills"
    if matched:
        text += f" ({', '.join(matched[:MAX_SKILLS_NAMED])}{', ...' if len(matched) > MAX_SKILLS_NAMED else ''})"
    if not description.strip():
        text += " (title only)"
    return text


def _location_part(job: dict[str, Any], location_cfg: dict[str, Any]) -> tuple[float, str]:
    raw = str(job.get("location") or "").strip()
    folded = fold(raw)
    remote = bool(_REMOTE.search(folded)) or (bool(job.get("remote")) and not _ON_SITE.search(folded))
    mode = "remote" if remote else ("hybrid" if "hybrid" in folded else ("on-site" if _ON_SITE.search(folded) else ""))
    seen = sorted(places_in(raw).seen) if raw else []
    wanted = preferred_codes(location_cfg)
    where = ", ".join(seen[:4])

    if wanted:
        tier = location_tier(job, location_cfg)
        fit = {0: 1.0, 1: 0.7}.get(tier, 0.3)
    else:
        tier = None
        fit = 1.0 if remote else (0.8 if seen else 0.7)

    if not raw:
        return fit, "location not stated"
    if mode and where:
        text = f"{mode} ({where})"
    elif mode:
        text = f"{mode} (place not stated)"
    elif where:
        text = f"based in {where}"
    else:
        text = f"location '{raw[:40]}'"
    if tier == 2:
        text += " (not a preferred country)"
    return fit, text


def _salary_part(job: dict[str, Any], profile: dict[str, Any]) -> tuple[float | None, str]:
    floor = _num(profile.get("min_salary"))
    if floor is None:
        return None, ""                                       # no floor set: salary does not count either way
    wanted = str(profile.get("currency") or "USD").upper()
    label = _money(floor, wanted)
    low, high = _num(job.get("salary_min")), _num(job.get("salary_max"))
    posted = str(job.get("currency") or "").upper()
    if (low or high) and posted and posted != wanted:
        return 0.5, f"salary in {posted}, not compared to {label} floor"     # no exchange rates here: neutral, and said so
    if (high and high >= floor) or (low and low >= floor):
        return 1.0, f"meets {label} floor"
    if not low and not high:
        return 0.5, "salary not listed"
    return 0.2, f"salary may be under {label} floor"


def _cutoff(cfg: dict[str, Any], key: str) -> float:
    value = cfg.get(key)
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else DEFAULT_PRIORITY_CFG[key]


def _settings(priority_cfg: Any) -> tuple[dict[str, float], float, float]:
    """(weights, high, medium) from the config; anything malformed falls back to the default, piece by piece."""
    cfg = priority_cfg if isinstance(priority_cfg, dict) else {}
    weights = dict(DEFAULT_PRIORITY_CFG["weights"])
    given = cfg.get("weights")
    if isinstance(given, dict):
        for name, value in given.items():
            if name in weights and isinstance(value, (int, float)) and not isinstance(value, bool):
                weights[name] = max(0.0, float(value))
    return weights, _cutoff(cfg, "high"), _cutoff(cfg, "medium")


def _label(priority: float, high: float, medium: float) -> str:
    if priority >= high:
        return "High"
    return "Medium" if priority >= medium else "Low"


def priority_for(
    job: dict[str, Any],
    profile: dict[str, Any],
    location_cfg: dict[str, Any] | None = None,
    priority_cfg: dict[str, Any] | None = None,
) -> tuple[float, str]:
    """(priority 0..1, "High priority: matches 6/7 skills (...), remote (US), meets $60k floor"). Never raises."""
    weights, high, medium = _settings(priority_cfg)
    skill_fit = min(1.0, max(0.0, _num(job.get("score")) or 0.0))
    try:
        loc_fit, loc_text = _location_part(job, location_cfg or {})
        pay_fit, pay_text = _salary_part(job, profile or {})
        parts = [("skills", skill_fit), ("location", loc_fit)] + ([("salary", pay_fit)] if pay_fit is not None else [])
        total = sum(weights[name] for name, _ in parts)
        priority = (sum(weights[name] * fit for name, fit in parts) / total) if total else skill_fit
        priority = round(min(1.0, max(0.0, priority)), 2)
        said = ", ".join(t for t in (_skills_part(job, profile or {}), loc_text, pay_text) if t)
        return priority, f"{_label(priority, high, medium)} priority: {said}"
    except Exception as e:                                    # a ranking bug must never lose or stop a job
        return round(skill_fit, 2), f"{_label(skill_fit, high, medium)} priority: ranked by skill score only ({type(e).__name__})"


def _priority_of(job: dict[str, Any]) -> float:
    value = job.get("priority")
    return float(value) if isinstance(value, (int, float)) else float(_num(job.get("score")) or 0.0)


def queue_order(jobs: list[dict[str, Any]], location_cfg: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Best priority first (skill score breaks ties; rows stored before priorities existed use their score),
    then preferred countries moved to the front as a strict tier."""
    try:
        ranked = sorted(jobs, key=lambda j: (_priority_of(j), float(_num(j.get("score")) or 0.0)), reverse=True)
    except Exception:
        ranked = list(jobs)
    return prioritize(ranked, location_cfg)
