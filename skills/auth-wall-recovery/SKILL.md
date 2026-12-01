---
name: auth-wall-recovery
description: "A job board or application system sent the browser to a sign-in page or a guest view."
on: [auth_wall]
---
This procedure is run by code (auth_recovery.py); no model chooses anything on a sign-in page.
1. The job is skipped without using up one of its attempts.
2. After a few sign-in walls in a row the rest of that site's jobs wait for the next cycle.
3. After the cycle, with stage3.auth_recovery.sync_cookies on, the sign-ins of your own Firefox are copied into the bot's browser once.
4. The next cycle checks the site again. Still signed out: you are told how to sign in (python daemon.py --login <site>).
Never type a password, never create an account.
