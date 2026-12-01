"""After a cycle in which a site kept sending the browser to a sign-in page: try to get the session back, once, without a password.

Procedure: skills/auth-wall-recovery/SKILL.md. Stage 3 already skipped those jobs without using up their attempts and stopped trying that
site for the rest of the cycle (``signed_out`` events). Here, with the browser closed:

  * ``stage3.auth_recovery.sync_cookies: true`` (Firefox only): the sign-ins of your own Firefox are copied into the bot's browser profile
    (the same copy ``python daemon.py --sync-cookies`` makes). The next cycle opens the site again and so checks whether that worked.
  * otherwise, or when there is nothing to copy: you are told which site and the command to sign in by hand.

The bot never types a password and never creates an account. Each cycle copies at most once, whatever the number of sites.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

DEFAULTS: dict[str, Any] = {"sync_cookies": False}


@dataclass
class Recovery:
    sites: list[str] = field(default_factory=list)       # sites that sent the browser to a sign-in page this cycle
    synced: bool | None = None                           # None = not tried; True/False = the copy ran and found something / nothing
    note: str = ""


def settings(cfg: dict[str, Any] | None) -> dict[str, Any]:
    return {**DEFAULTS, **(((cfg or {}).get("stage3") or {}).get("auth_recovery") or {})}


def signed_out_sites(state: Any, run_id: int | None) -> list[str]:
    """The sites stage 3 gave up on in this run because the session looked expired (oldest first, each once)."""
    rows = state.conn.execute(
        "SELECT payload FROM events WHERE event = 'signed_out' AND stage = 'stage3' AND run_id IS ? ORDER BY id", (run_id,)
    ).fetchall()
    sites: list[str] = []
    for row in rows:
        try:
            site = str(json.loads(row[0] or "{}").get("site") or "")
        except ValueError:
            continue
        if site and site not in sites:
            sites.append(site)
    return sites


def after_cycle(state: Any, cfg: dict[str, Any] | None, run_id: int | None, *, sync: Callable[..., bool] | None = None) -> Recovery:
    """Run once after stage 3 closed its browser. Never raises: a failed copy is reported, not fatal."""
    out = Recovery(sites=signed_out_sites(state, run_id))
    if not out.sites:
        return out
    opts = settings(cfg)
    browser = (cfg or {}).get("browser") or {}
    names = ", ".join(out.sites)
    if opts["sync_cookies"] and str(browser.get("type", "firefox")).lower() == "firefox":
        if sync is None:
            from import_profile import sync_system_firefox_profile as sync
        target = Path(str(browser.get("user_data_dir", "./.browser_profile"))) / "firefox"
        try:
            out.synced = bool(sync(target_dir=target))
        except Exception as e:                                # a locked or missing Firefox profile must not stop the daemon
            out.synced, out.note = False, f"{type(e).__name__}: {e}"
        if out.synced:
            out.note = f"copied the sign-ins of your Firefox into the bot's browser; the next cycle checks {names} again"
        else:
            out.note = out.note or "your Firefox had no sign-ins to copy"
    if not out.synced:
        login = " | ".join(f"python daemon.py --login https://{site}/login" for site in out.sites[:3])
        out.note = (out.note + "; " if out.note else "") + f"sign in again in the bot's own browser: {login}"
    print(f"[Auth] Signed out of {names}: {out.note}.")
    try:
        state.log_event("WARN", "auth", "auth_recovery", json.dumps({"sites": out.sites, "synced": out.synced, "note": out.note[:300]}), run_id=run_id)
    except Exception:
        pass
    return out
