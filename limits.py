"""How many applications a day, decided in ONE place so the filter (stage 2) and the applier (stage 3) cannot disagree.

    stage3.rate_limit.global_per_day  in config.yaml        the default for everyone
    max_applications_per_day          in profile.json       yours, wins over the config when the key is there

``0``, a negative number or an empty value (``null``) means NO daily cap: the daemon keeps applying every cycle for as long as it runs. A number
is a cap. Something that is not a number is ignored (the next source is used), so a typo never removes a limit you meant to have.
Nothing here touches the per-site hourly cap or the delays between applications: those protect your logged-in accounts and stay.
"""
from __future__ import annotations

from typing import Any

_MISSING = object()


def _read(value: Any) -> tuple[bool, int | None]:
    """(usable, cap): cap None = no limit. A boolean or a word is not usable."""
    if value is None:
        return True, None
    if isinstance(value, bool):
        return False, None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return False, None
    return True, (n if n > 0 else None)


def resolve_daily_cap(profile: dict[str, Any] | None, stage3_cfg: dict[str, Any] | None) -> tuple[int | None, str]:
    """(cap, where it came from). ``cap`` None means no limit."""
    rate = (stage3_cfg or {}).get("rate_limit") or {}
    for label, source, key in (("profile.json", profile or {}, "max_applications_per_day"),
                               ("config.yaml", rate, "global_per_day")):
        value = source.get(key, _MISSING)
        if value is _MISSING:
            continue
        usable, cap = _read(value)
        if usable:
            return cap, label
    return None, "default"


def daily_cap(profile: dict[str, Any] | None, stage3_cfg: dict[str, Any] | None) -> int | None:
    return resolve_daily_cap(profile, stage3_cfg)[0]


def describe(profile: dict[str, Any] | None, stage3_cfg: dict[str, Any] | None) -> str:
    cap, source = resolve_daily_cap(profile, stage3_cfg)
    return f"{cap} applications a day (from {source})" if cap else f"no daily cap (from {source}); the per-site hourly cap still applies"
