---
name: external-ats-explorer
description: "An Apply click landed on the employer's own application system (Ashby, iCIMS, SmartRecruiters, Taleo, Workday or a custom careers site)."
on: [external_tab]
when: ["start (your|an|the) application", "apply (for|to) this (job|position|role)", "candidate (home|portal)"]
---
Code already waited for the page, declined cookie banners, and stops by itself at a sign-in page, a CAPTCHA, a password to create or an emailed code.
1. Choose what starts or continues THIS application: "Apply", "Apply now", "Start application", "Next", "Continue", "Save and continue".
2. Prefer "Apply manually" or "Continue as guest" over "Apply with LinkedIn/Indeed/Google" or any sign-in.
3. Never choose "Create account", "Sign up", "Join talent community", "Upload later", or links to other jobs.
4. If nothing in the menu clearly moves this application forward, choose stop.
