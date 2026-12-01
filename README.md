# AI Auto Job Applier

A job-application assistant that runs **entirely on your own computer**. It finds postings, decides which ones
suit you, fills in the application forms, and (once you trust it) submits them. It runs as a background daemon
until you stop it or shut the PC down.

There is no cloud AI behind it. The language model is a small open model (default: `qwen2.5:7b`) served locally
by [Ollama](https://ollama.com), and everything that matters for safety is decided by ordinary code, not by the model.

> **Status:** MVP. The whole loop works end to end: find, filter, check fit, answer, fill in, submit, verify, and
> hand you whatever needs a person. The pipeline, the answer engine, the agent and the safety rails are covered by
> 580 automated tests, but a brand-new install has no application history, so **every kind of site starts on
> probation** (filled in and reviewed, not submitted) until you approve it. See [What the MVP includes](#what-the-mvp-includes)
> for exactly what is in and what is not, and the [Safety model](#safety-model).

**Contents**

1. [Features](#features)
2. [What the MVP includes](#what-the-mvp-includes)
3. [How it works](#how-it-works)
4. [Installation and setup](#installation-and-setup)
5. [Your files](#your-files)
6. [Using it](#using-it)
7. [Feature details](#feature-details)
8. [Safety model](#safety-model)
9. [Privacy and responsible use](#privacy-and-responsible-use)
10. [Documentation](#documentation) and [License](#license)

The step-by-step guide with every option is **[SETUP.md](SETUP.md)**; this page is the overview and the short path through it.

---

## Features

**Finding jobs**
- Reads public Greenhouse and Lever job boards through their APIs (no login needed).
- Searches LinkedIn, Handshake and any other job page through a real browser that keeps its own logged-in session.
- Can import your session cookies from your everyday Firefox so the bot starts out logged in.

**Choosing the right ones**
- Drops duplicates, jobs already applied to, stale postings, scam phrases, excluded companies and keywords, and pay below your floor.
- Keeps only titles in your field and at your level, and scores how well your skills match.
- Location filter: drops postings you could not take up (remote only in other countries, on-site elsewhere, "must reside in X") and
  puts your preferred countries (default USA and Canada) first.
- A local model reads the real posting and judges the fit. A deal-breaker only counts if it can be quoted word for word, your own
  facts waive vetoes they already answer, a second model can confirm it, and you can overrule any veto.
- No daily cap unless you set one; a per-site hourly limit and random delays pace each site.

**Answering for you, truthfully**
- Answers form questions only from your fact sheet (`facts.yaml`), your contact details and the answers you saved.
- Works out years per technology, degree, GPA and employer counts from the dates in your own resumes, and says where each number came from.
- For a question your facts do not cover, drafts an answer from the lines of your resumes and notes, quotes them, checks every quote in
  code and has a second model call confirm it. Essays are proposed for your approval, not filled in.
- Never answers some questions for you (AI-use attestations, citizenship, signatures, criminal history, clearances...).
- A required question nobody can answer parks the job and is asked once; your answer is reused everywhere and requeues the jobs.
- Attaches the resume version that fits the job (for example a frontend version for a frontend role).
- Follows your standing instructions (`me/agent-instructions.md`) for tone and preferences, never for facts.

**Applying on any site**
- Dedicated handlers for Greenhouse, Lever, Workday, LinkedIn Easy Apply and Handshake Quick Apply.
- An observe, decide, act, verify agent for every other site; it also takes over when a handler finds nothing it knows.
- Follows LinkedIn's "Apply on company website" link into the employer's own site, including a tab that opens a moment late.
- Handles multi-step wizards, new tabs, iframes, shadow DOM, cookie banners and upload buttons that open a file picker.
- Recognises a closed posting, a job already applied to, a sign-in wall (and says when LinkedIn signed you out), and a CAPTCHA on
  screen; it stops instead of guessing.
- On the employer's own application system it waits for the page, declines cookie banners and gets extra steps; an account to create
  or a code sent to your mailbox parks the job with the page's address instead of being mistaken for an expired session.
- Skills: short procedures the agent loads for page types it does not recognise, or on events (arriving on another site, a sign-in
  wall, an application that went through); you can add your own.
- Keeps a screenshot per step and a failure picture for anything that went wrong.

**Staying safe**
- Probation: each kind of site is filled in and reviewed, not submitted, until you approve it or it proves itself; trust it earned is
  taken back after repeated failures there (your approval never is).
- Signed out of a site: its jobs wait without using up attempts, and (if you allow it) your Firefox sign-ins are copied in once.
- Dry run wins over every other setting; a new profile starts in dry run.
- Never applies twice; "submitted" needs evidence on the page, and a click that was not confirmed is never retried.
- Looks again later at LinkedIn and Handshake applications that were never confirmed.
- Crash recovery, single-instance lock, graceful shutdown, a full audit trail.

**Seeing and controlling it**
- A web page for everything that needs you: answer questions, settle fit decisions, trust a site, finish by hand.
- A terminal dashboard, a one-screen pending list, and a desk that opens them with the daemon log at every Windows login.
- Warnings when a model has been stopped or the config was edited after the daemon loaded it.
- Command-line tools for answers, sites, fit vetoes and your resumes; a local REST API; an optional Langflow pipeline.
- Optional recruiter notes on LinkedIn, **off** by default: written from the resume line that best matches the posting and checked in
  code; queued for your approval, or sent at once within a daily limit if you choose.
- `export_lora_dataset.py` exports what worked as training data for LoRA adapters (training happens elsewhere; templates in `examples/lora/`).
- Several local models can share the work (fit, questions, essays, verification, button choices), with fallbacks.

## What the MVP includes

Everything in the [feature list](#features) is built, tested and run by the daemon today; [Feature details](#feature-details)
explains each part. This section lists the properties it keeps and what is left out.

### Properties

| Property | What it means |
|---|---|
| **Local only** | No cloud AI, no accounts, no API keys. The model runs in Ollama on this computer; the only outbound traffic is to the job sites. |
| **Private by default** | Your profile, facts, resumes, database, sessions and token are git-ignored (a test fails if one is tracked). The REST API, the web interface and the dashboards answer on this computer only; the API needs a token and the web page a per-run one. |
| **Grounded** | Nothing is guessed. Every answer comes from a source you own, and the application records which one (fact sheet, saved answer, computed from a dated resume, or the file and line a draft was quoted from). |
| **The model never decides alone** | It chooses only among options code already judged safe, a veto needs a quote that exists in the posting, a button choice must survive several menu orders, and code, not the model, classifies buttons and decides whether an application went through. |
| **Fails safe** | Unknown means parked, never guessed. A site starts on probation, a dry run beats every other setting, a model outage skips a job for now without using up an attempt, and an application that was clicked but not confirmed is never retried. |
| **Never twice** | Duplicates are caught across cycles and restarts; `unconfirmed` is never sent again. LinkedIn and Handshake are asked a second time whether you applied; elsewhere it stays until you decide. |
| **Auditable** | A folder per job (screenshots, answers with sources, fit verdict, agent trace), a SQLite history of runs, attempts and events, and a log line with the reason for every drop. |
| **Unattended** | Single-instance lock, graceful shutdown, interrupted work parked for review, an Ollama wait at login, circuit breaker for failing models, and a status file the dashboards read to tell you when it needs a restart. |
| **Modest hardware** | Works with one 7B model on 8 GB of VRAM (about 3 seconds per short call) or on a CPU, inside Ollama's default 2048-token window. |
| **Yours to configure** | Defaults in `config.yaml`, your own changes in `config.local.yaml`; per-site, per-model, per-filter switches; MIT licensed. |
| **Tested** | 617 tests, including real browsers driven against a fake application server. They need neither Ollama nor an internet connection. |
| **Platform** | Windows 11 and Python 3.14. The Python core is portable; the launcher, desk and login entry are Windows-only. |

### Not in the MVP yet

| Left out | Why, and what to do meanwhile |
|---|---|
| CAPTCHAs, new accounts, email codes | Never, by design: those jobs are skipped or parked for you. |
| Writing your resume or cover letters | The cover letter is a template in `profile.json`. |
| A launcher outside Windows | Run `python daemon.py` and the commands in [Everyday commands](#everyday-commands) directly. |

## How it works

```
 ┌──────────────┐    ┌──────────────────┐    ┌──────────────────────────────────────┐
 │  Stage 1     │    │  Stage 2         │    │  Stage 3                             │
 │  Find jobs   │ →  │  Filter & rank   │ →  │  Apply                               │
 │              │    │                  │    │                                      │
 │ Greenhouse   │    │ dedupe, scams,   │    │ fit check (local model) → open form  │
 │ Lever        │    │ exclusions,      │    │ → answer questions from your facts   │
 │ LinkedIn     │    │ salary floor     │    │ → upload résumé → probation / dry    │
 │ Handshake    │    │ title relevance, │    │ run gate → submit → verify the page  │
 │ (browser)    │    │ skill score      │    │ really confirmed it                  │
 └──────────────┘    └──────────────────┘    └──────────────────────────────────────┘
          every cycle (default: hourly)  ·  state kept in SQLite (state.db)
```

1. **Stage 1: ingestion.** Public Greenhouse and Lever boards are read through their APIs; LinkedIn and Handshake
   are read through a real browser that reuses your logged-in session.
2. **Stage 2: filtering.** Cheap, explainable rules: duplicates, stale postings, scam phrases, your excluded
   companies and keywords, minimum salary, title relevance (field and seniority), a skill-match score and a
   **location filter** that drops postings you could not take up. No model is needed here; what it is unsure about it
   keeps for the fit check.
3. **Stage 3: applying.** For the jobs that survive (there is no daily cap unless you set one), a local-model **fit check** reads
   the real posting text, the form is opened and filled, and the result is verified against what the page says.

Whatever needs a person (a question, a fit disagreement, a site on probation, a job you must finish yourself) is parked and
shown in the web interface and the pending list.

## Installation and setup

### Requirements

| Need | Details |
|---|---|
| OS | Windows 11. The Python code is portable; `setup.bat`, the desk and the login entry are Windows-only |
| Python | 3.14 (developed and tested on 3.14.1) |
| Ollama | <https://ollama.com>, serving a small instruct model. Default `qwen2.5:7b` (about 4.7 GB) |
| GPU / CPU | 8 GB VRAM fits the default model on the GPU (about 3 s per short call). CPU-only works but is slower |
| RAM / disk | 16 GB RAM recommended; a few GB for the model and the Playwright browsers |
| Browsers | Playwright's Firefox and/or Chromium (installed below) |

### Step 1: get the code

```powershell
git clone https://github.com/Lumexio/auto-applier.git
cd auto-applier
```

Run every command below in PowerShell, in this folder. PowerShell needs `./` before a program in the current folder, so type
`./setup.bat`, `./gui.bat` and `./tui.bat` there (this page writes them without it).

### Step 2: install the Python packages and browsers

```powershell
python -m pip install -r requirements.txt
python -m playwright install firefox chromium
```

`requirements.txt` includes `langflow`, which is large and only needed for the optional visual pipeline. Without it:
`python -m pip install playwright pyyaml pytest pypdf` (`pypdf` reads PDF resumes). The launcher also runs both install commands
each time it starts the services.

### Step 3: install the local model

Install [Ollama](https://ollama.com), then:

```powershell
ollama pull qwen2.5:7b                 # the main model: fit check, answers, buttons
ollama pull nomic-embed-text           # optional, 274 MB: finds resume lines by meaning, not only by words
curl http://127.0.0.1:11434/api/tags   # Ollama is serving: the models are listed
```

Optional, for long postings: give the model a bigger window with `setx OLLAMA_CONTEXT_LENGTH 4096` (restart Ollama afterwards)
and `llm: {context_tokens: 4096}` in `config.local.yaml`. A 7B model at 4096 tokens still fits in 8 GB of VRAM. Several models
for different jobs: [SETUP.md, "Using more than one model"](SETUP.md#using-more-than-one-model-optional).

### Step 4: create your files

The bot says nothing about you that you did not write down. Create these (each is explained in [Your files](#your-files)):

```powershell
# 1. profile.json: contact details from your resume, plus what a resume cannot say
python profile_gen.py --resume my-resume.md --location "City, Country" --authorized XX --min-salary 60000 --currency USD --seniority mid --remote yes

# 2. facts.yaml: the answers the bot may give (starts from your profile; fill in the rest by hand)
python answers.py facts-init

# 3. me/: your resume versions and notes, from which years of experience are computed
python source.py init              # creates me/resumes and me/experience; put your resumes there
python source.py show              # what the bot now believes about you, and why
```

Then create `config.local.yaml` for your own settings, at least the job sources:

```yaml
stage1:
  target_urls:
    - "https://www.linkedin.com/jobs/"
    - "https://boards.greenhouse.io/<company>"
```

Set `attachments.resume_path` in `profile.json` to the PDF that gets uploaded: a form that needs a file is never submitted without one.

### Step 5: log in to the sites you use

LinkedIn and Handshake need a session. A visible browser opens with the bot's own profile; log in, then press Enter in the terminal:

```powershell
python daemon.py --login https://www.linkedin.com/login
python daemon.py --login https://app.joinhandshake.com/login
```

The bot never types passwords. When a session expires, the log and the failed job say "signed out of LinkedIn": run the same command again.

### Step 6: first run, a dry run

```powershell
python daemon.py --once --dry-run
```

At startup look for `[Daemon] LLM OK: ...`. Nothing is submitted. Each job gets a folder `applications/<job>/` with a screenshot
of the filled-in form, every answer with its source, and the fit verdict. Check names, contact details, the resume upload and the
answers.

### Step 7: answer, review, approve

```powershell
./gui.bat                          # the web page: answer questions, settle fit decisions, look at forms, trust sites
python answers.py pending          # or the same on the command line
python sites.py list               # every kind of site seen and its trust state
python sites.py approve greenhouse # trust a site after you checked its filled-in forms
```

### Step 8: go live

Set `"mode": "autonomous"` in `profile.json` (and make sure nothing else says `dry_run`), then start everything:

```powershell
setup.bat -All                 # daemon, web interface, REST API and Langflow, and opens the desk
setup.bat -All -Background     # the same services, silently
setup.bat -EnableDesk          # open the desk and start everything at every Windows login
```

### Quick start

The same in seven lines, for when you know the steps:

```powershell
python -m pip install -r requirements.txt
python -m playwright install firefox chromium
ollama pull qwen2.5:7b
python profile_gen.py --resume my-resume.md --location "City, Country" --authorized XX --min-salary 60000 --seniority mid --remote yes
python answers.py facts-init       # then fill in facts.yaml (see SETUP.md)
python daemon.py --login https://www.linkedin.com/login
python daemon.py --once --dry-run
```

## Your files

### Files you create and edit

These hold your personal data and settings. All of them are git-ignored: never commit them.

| File | What it holds | How to create it | Details |
|---|---|---|---|
| `profile.json` | Who you are and what you want: name, contact details, links, location, work authorization, minimum salary, seniority, skills, exclusions, the resume PDF to upload, the cover-letter template and the `mode` | `python profile_gen.py --resume <file or folder> ...` (takes only what your resume states; never overwrites without `--force`) | [SETUP.md 3.1](SETUP.md#31-profilejson-who-you-are-and-what-you-want) |
| `facts.yaml` | Everything the bot may answer: work authorization, sponsorship, availability, compensation, location, experience, education, languages, demographics, preferences. `null` means "not stated": the bot never guesses it | `python answers.py facts-init`, then edit by hand. Only write what is true | [SETUP.md 3.2](SETUP.md#32-factsyaml-what-the-bot-may-say-about-you) |
| `config.local.yaml` | Your settings, merged over the shared defaults in `config.yaml`: job sources, location rules, models, limits | Create it yourself; write only what differs. A list replaces the default list; inside a section only the keys you write change | [SETUP.md 4](SETUP.md#4-configure) |
| `me/resumes/` | Your resume versions (`.md`, `.html`, `.txt`, `.docx`, `.pdf`) | `python source.py init`, then copy them in, or `python source.py sync` from your resume folder | [Your source of truth](#your-source-of-truth) |
| `me/experience/` | Notes about your work in your own words; a heading with a date range counts like a job | Write them yourself (Markdown) | [Your source of truth](#your-source-of-truth) |
| `me/agent-instructions.md` | Optional standing instructions: tone, length, preferences for the models that write and choose | Copy `examples/agent-instructions.example.txt` | [SETUP.md](SETUP.md#your-standing-instructions-how-the-bot-writes-and-chooses) |
| `me/skills/<name>/SKILL.md` | Optional procedures for page types the agent does not recognise | Write one following the built-in ones in `skills/` | [SETUP.md](SETUP.md#skills-procedures-for-pages-the-agent-does-not-recognise) |

Saved answers live in `state.db` and are managed with `python answers.py set / list / forget` or the web page; you do not edit them as a file.

Do not edit `config.yaml` for your own settings: it is the shared default and a `git pull` updates it. Everything in it is commented inline.

### Files the program creates

| Path | Contents | Keep private? |
|---|---|---|
| `state.db` (+ `-wal`, `-shm`) | All state: jobs, applications, attempts, events, saved answers, fit scores, site trust. Migrated in place on upgrade | Yes |
| `applications/<job>/` | `form_snapshot.png`, `answers.json` (with sources), `fit.json`, `trace/` (a screenshot per agent step), `probation.json`, `failure.png` / `failure.json` | Yes |
| `me/derived/` | `experience.yaml`: every number computed from your resumes with where it came from. Do not edit it | Yes |
| `daemon.log` | The log of every cycle | Yes |
| `.browser_profile/` | The bot's browser profile **with your logged-in sessions** | **Yes, never share or commit** |
| `.api_token` | The REST API's bearer token | Yes |
| `status.json` | What the running daemon tells the dashboards: process id, config fingerprints, stopped models. No personal data | No |
| `.daemon.pid`, `.api.pid`, `.langflow.pid`, `.gui.pid` | Process ids for the launcher | No |
| `.scratch/embeddings.json` | Cached vectors of your resume lines for the meaning search | Yes |
| `.venv-tui/` | The terminal dashboard's own small environment, created by `tui.bat` | No |

To start completely fresh, stop the daemon and delete `state.db*`. This also forgets what was already applied to.

### Project layout

| Path | Purpose |
|---|---|
| `daemon.py`, `daemon_status.py` | The loop (scheduling, locking, signals, stage 1→2→3 per cycle), and the `status.json` it writes for the dashboards |
| `scraper.py`, `job_text.py` | Greenhouse / Lever / browser ingestion and text cleanup |
| `stage2_filter/` | Normalise, dedupe, filter, relevance, location, rank |
| `stage3_apply/` | Application runner, rate limiter, confirmation checks |
| `stage3_apply/ats_handlers/` | Greenhouse, Lever, Workday, LinkedIn, Handshake and the agent handler |
| `agent.py`, `page_state.py` | The application agent and the page/button classifier |
| `form_questions.py`, `answerer.py`, `facts.py`, `answers.py` | Reading form fields and answering from your facts |
| `evidence.py` | Answers drafted from your own resumes and notes: quoted, checked in code, confirmed by a second model call |
| `retrieval.py`, `rag_eval.py` | Finding the lines of your resumes a question is about (BM25 plus a local embedding model), and measuring that search on your own answers |
| `resume_pick.py` | Which resume version goes with which job |
| `instructions.py` | Your standing instructions (`me/agent-instructions.md`) handed to the models that write and choose |
| `agent_skills.py`, `skills/` | Procedures the agent loads for pages it does not recognise (add yours in `me/skills/`) |
| `reverify.py` | The second look at applications that were sent but never confirmed |
| `llm_client.py` | The local-model client: roles, fallbacks, the circuit breaker for failing models |
| `state.py`, `schema.sql`, `sites.py`, `limits.py` | SQLite state, migrations, site trust (probation), the daily-cap rule |
| `fit.py`, `fit_review.py` | Model fit scoring (facts check, second opinion) and the command to overrule it |
| `api.py` | Local REST API |
| `gui/`, `gui.bat` | The web interface for what needs a person (standard library only: `service.py` is what the buttons do, `server.py` the local HTTP side, `static/index.html` the page) |
| `tui/`, `tui.bat` | Read-only terminal dashboard (data and rendering use only the standard library and `rich`; the Textual app runs in its own `.venv-tui`) |
| `profile_gen.py` | Builds `profile.json` from your resume; leaves empty whatever the resume does not state |
| `config.yaml`, `config_loader.py` | The shared defaults, and the loader that merges your own `config.local.yaml` (never committed) over them |
| `resume_facts.py`, `source.py`, `doc_text.py` | Reads the resumes in `me/` (Markdown, HTML, Word, PDF) and computes years per technology, degrees, GPA and employer counts with provenance; the command to sync / show / check them |
| `pending.py`, `desk.ps1` | The "what is waiting for you" screen, and the Windows Terminal layout that shows it with the dashboard and the daemon log |
| `langflow_components.py`, `run_langflow.py`, `auto_applier_flow.json` | Optional visual pipeline |
| `outreach.py`, `outreach_queue.py` | Finding the recruiter and sending a note (disabled by default); the queue that holds every note until you approve it |
| `bot_browser.py` | Opens the bot's own browser for the work that follows a cycle (second looks, approved messages) |
| `import_profile.py`, `backfill_history.py` | Cookie import from your Firefox profile; a one-off repair of application history, kept for reference |
| `examples/` | Starting points for your own files (`agent-instructions.example.txt`) |
| `stage1_generate/` | Experimental sandboxed scraper-code generator (not part of the daemon loop) |
| `applier.py`, `store.py` | The original standalone prototype, kept for reference |
| `tests/`, `run_tests.py` | Test suite, including a fake application server driven by real browsers; a dependency-free runner of the main suites |
| `setup.ps1`, `setup.bat` | Windows launcher: install, start/stop services, auto-start |

## Using it

### The routine

The daemon runs a cycle every hour (`daemon.interval_seconds`). Your part, whenever you have a few minutes:

1. **Open what is waiting**: `gui.bat` (or `python pending.py`). It lists only what needs you, each with a button or a command.
2. **Answer the questions** the forms asked. A draft from your own resumes is often already in the box; your answer is saved for
   every later form and the jobs that waited on it are queued again.
3. **Settle fit decisions** where the two models disagreed, and overrule a veto you think is wrong (`python fit_review.py list`).
4. **Trust sites** once their filled-in forms look right (`python sites.py approve <site>`).
5. **Finish by hand** the jobs that send you to a company site the bot will not handle, and check the `unconfirmed` ones it could not verify.

### Modes

| Mode | What happens | Where to set it |
|---|---|---|
| `dry_run` | Forms are filled in and screenshotted; nothing is submitted. The default for a new profile | `"mode"` in `profile.json`, or `stage3.mode` in `config.local.yaml` |
| `autonomous` | Submits unattended on trusted sites; sites on probation are still only filled in | same |
| `assisted` | Asks `Submit? [y/N/s]` in the terminal for each job (needs a visible terminal, not the background service) | same |

If either file says `dry_run`, dry run wins; a missing or unknown mode also means dry run.

### Starting, stopping and restarting

```powershell
setup.bat -All -Background     # start the daemon, web interface, REST API and Langflow
setup.bat -Status              # what is running
setup.bat -Logs                # follow the daemon log
setup.bat -StopAll             # stop everything (the current application finishes or is parked)
```

`facts.yaml`, your saved answers, your resumes and `me/agent-instructions.md` are read again every cycle. Changes to `config.yaml`,
`config.local.yaml` or the code need a restart (`-StopAll`, then `-All -Background`); the dashboards show a banner when the config
on disk differs from what the daemon loaded.

### Updating the project

```powershell
setup.bat -StopAll
git pull
python -m pip install -r requirements.txt
setup.bat -All -Background
```

Your own files (`profile.json`, `facts.yaml`, `config.local.yaml`, `me/`) are never touched by an update, and `state.db` is migrated
in place when the daemon starts.

### Everyday commands

| Command | What it does |
|---|---|
| `python daemon.py` | Run the daemon (one cycle per `daemon.interval_seconds`) |
| `python daemon.py --once --dry-run` | One cycle, nothing submitted |
| `python daemon.py --login <url>` | Open a visible browser to log in to a site once (also when a session expired) |
| `python daemon.py --sync-cookies` | Import cookies from your personal Firefox profile |
| `python answers.py pending` | Required questions that blocked applications, with any draft from your resumes |
| `python answers.py set "<question>" "<answer>" --requeue` | Answer once for all future applications |
| `python answers.py approve "<question>" [--text "..."] [--all-verified] --requeue` | Accept the draft the bot wrote from your resumes (or your own wording) |
| `python answers.py facts-init` | Write a starter `facts.yaml` from your profile (never overwrites) |
| `python outreach_queue.py list` / `approve <id> [--text "..."]` / `reject <id>` / `status` | Messages to recruiters waiting for your OK; approve (optionally in your own words) or turn down |
| `python reverify.py status` / `run` | Which `unconfirmed` applications are looked at again and what the last look found; `run` looks now (daemon stopped) |
| `python sites.py list` / `approve <site>` / `revoke <site>` | Manage which sites may be submitted to |
| `python fit_review.py list` / `show` / `approve <job>` / `reject <job>` | See postings the models vetoed or disagreed about, and overrule them |
| `python source.py init` / `sync` / `show` / `check` / `derive` | Create `me/`, copy your resumes into it, see the years, degrees and employer counts the bot computes from them and why, find contradictions, recompute now |
| `python rag_eval.py [--misses] [--draft]` | Measure how well the resume search finds the right line, on your own answers |
| `python pending.py [--watch 60]` | One screen of everything waiting for you, with the command or link for each |
| `gui.bat` | The web interface for what needs you: answer, decide, finish by hand (`--demo` for made-up data, `--port N`) |
| `setup.bat -All` | Start the daemon, web interface, REST API and Langflow, and open the desk (the same as `-Desk`; `-NoGui` skips the browser) |
| `setup.bat -All -Background` | The same services, silently, with nothing opened |
| `setup.bat -Desk` / `-EnableDesk` | Open dashboard + pending list + daemon log in one terminal window, and the web interface and Langflow in your browser, now / at every Windows login (`-NoGui` skips the browser) |
| `tui.bat` | Live terminal dashboard (`--demo` for made-up data, `--once` to print a text snapshot) |
| `python api.py --port 8000` | Local REST API |
| `setup.bat -Status` / `-StopAll` | Show daemon / web interface / API / Langflow state, or stop them all |
| `python -m pytest tests -q` | Run the test suite |

### Running the tests

```powershell
python -m pytest tests -q      # about five minutes; real browsers against a fake application server
python run_tests.py            # the main suites without pytest
```

They need neither Ollama nor an internet connection; tests that need a Playwright browser are skipped when none is installed.

## Feature details

### Job discovery
- Greenhouse and Lever boards (no login required), LinkedIn and Handshake searches (browser, persistent session).
- Optional cookie import from your own Firefox profile so the bot starts out logged in.

### Filtering and fit
- Hard filters: duplicates (across runs), jobs already applied to, expired postings, scam heuristics,
  company/keyword exclusions, salary floor, title relevance (your field and seniority) and a skill-match score.
- **Location filter** (`stage2.location`), driven by your `facts.yaml`: where you live, which countries you may work in
  and whether you would relocate. It drops "Remote - Spain", "London" or "Austin, TX (Hybrid)" and postings whose text
  says "must reside in the United States" before any model reads them, and keeps anything it cannot read (a bare
  "Remote", an unknown city) for the fit check. `stage2.location.preferred` (default USA and Canada) puts postings in those
  countries first. A work mode written at the end of the title ("Backend Engineer - Hybrid",
  "Engineer (Remote)") counts like one in the location field. Every cycle's log lists a few drops so a wrong one is easy to spot.
- **Model-based fit scoring** on the actual posting text, cached per posting/profile/model. It judges what the
  cheap rules cannot, such as location, remote policy and work authorization, against your facts. A "deal-breaker" only
  vetoes a job if the model can quote it **verbatim** from the posting, so a small model cannot invent a reason
  to skip a job.
- **Vetoes are double-checked before they are final.** A deal-breaker is the one verdict that overrides a good score,
  and small models get it wrong (for example vetoing "US work authorization required" for someone who has it). So code
  first waives any veto your own facts already answer; then, if a `fit_review` model is configured, a *different* model
  judges the posting independently: both skip, the skip is final; it would apply, the job is parked for you rather
  than skipped or applied to. `python fit_review.py list` (or the dashboard's `v` key, or the web page) shows every veto and lets you
  overturn it.

### Your source of truth
- Put your resume versions (and notes about your work) in `me/` (never committed; `python source.py sync` copies them from your
  resume-template folder). Markdown, HTML, text, Word (`.docx`) and PDF are all read; a PDF or Word file that sits beside a text version
  of the same name is that version's printout and is not read twice. A scan, a locked PDF or a file with no text is reported, never guessed at. **Years of experience are computed from the dates next to each job**, a framework implies its language
  (Laravel -> PHP, Vue -> JavaScript), and every number records where it came from. `python source.py show` prints them,
  `python source.py check` looks for contradictions between your versions.
- **Education and employers come from the same dates**: your highest *finished* degree (one in progress is not it), its school, field and
  GPA, when your first bachelor's degree ended, and how many different companies you worked for in the last ten years / since that degree.
  Where your versions disagree (a different field of study, another GPA) nothing is claimed and `check` says so: state it in `facts.yaml`.
- If you keep several PDF versions of your resume (`resume-frontend.pdf` beside `resume-base.pdf`), the one that fits the job is attached: the title decides
  ("Frontend Engineer"), the posting text only when it clearly leans one way, and anything unclear ("Full Stack", no PDF for that kind) gets the default.
  `stage3.resume_per_job: false` turns it off; `attachments.resumes` / `attachments.resume_rules` in `profile.json` list your own versions and words.
- A technology your resumes never show is never claimed, and the career total is never offered for a question about a specific tool.
  What you write in `facts.yaml` always wins over what is computed.
- Questions that were parked for a missing fact are re-checked every run: add the fact (or fix a resume) and those jobs are queued again.

### Answering application questions
- Answers come only from **`facts.yaml`** (a file you own and edit), your contact details in `profile.json`, and
  answers you saved with `answers.py`. Yes/no and numeric questions (work authorization, sponsorship, years of
  experience with a skill, salary, notice period…) are answered from those facts; nothing is guessed.
- If a *required* question cannot be answered, the job is **parked as `needs_review`** and listed by
  `python answers.py pending`. Answer it once (`answers.py set`) and it is used for all future applications.
- Consent boxes (privacy policy, terms, "my information is accurate") can be ticked automatically; marketing
  opt-ins never are.
- **When the fact sheet does not say, your own words do.** A question no rule covers ("what do you use to store tracking data?",
  "tell us about something you built") is tried against the lines of your resumes and notes (`me/`): a local model drafts an
  answer **quoting** the lines it relied on, code checks that every quote is word for word in your files and that the answer
  adds no link, number, tool or name they do not contain, and a second model call confirms every claim. A short answer that
  passes is filled in (the audit trail names the file and the line). An essay is **proposed, not filled in**, unless you set
  `answers.open_ended: generate`; `python answers.py pending` shows each draft with its sources, and
  `python answers.py approve "<question>"` accepts it (an answer that names the company is saved for that company only).
- Some questions are never answered for you, whatever your files say: whether you used AI for the application, citizenship and
  identity numbers, signatures, dismissals and legal disclosures, security clearances, criminal history.

### Handling any site: the application agent
- Dedicated handlers: **Greenhouse, Lever, Workday, LinkedIn Easy Apply, Handshake Quick Apply**.
- For everything else (and for "apply on the company site" links from LinkedIn/Handshake) an
  **observe → decide → act → verify** agent takes over. It works in new tabs, iframes and shadow DOM, handles
  multi-step wizards, declines cookie banners, uploads your résumé (into a file field, or through an "Upload resume" button or drop zone that opens a file picker),
  and notices when a site rejected a step. A tab that an Apply button opens a moment after the click is still followed.
- LinkedIn's external **Apply on company website** link is recognised and followed into the employer's site. A browser that lost its
  LinkedIn session (sent to the sign-in wall, or shown the guest page with "Join now") is reported as "signed out of LinkedIn" with
  the command that fixes it, instead of looking like a page with no apply button.
- The same agent **takes over from a dedicated handler** that finds nothing it knows how to do on a page (LinkedIn or Handshake
  with no apply button it recognises). It reads the page: a closed posting is recorded as closed, not as a failure; a link the
  script had no selector for is followed; a sign-in wall or a CAPTCHA is named. `agent.takeover: false` turns this off.
- Plain rules decide almost every step. The model is asked only about an unusual button (for example
  "Let's go!"), only chooses from a menu of buttons the code already judged safe, and is asked in several menu
  orders; if its answer changes with the order it is guessing and the agent stops instead of acting. Buttons that only move the
  focus ("Skip to main content") or open cookie settings are never candidates.
- Every run leaves a **step-by-step trace with a screenshot per step** in `applications/<job>/trace/`.

### Several local models (optional)
- One model by default; with a `models:` block in `config.local.yaml` each job (judging fit, mapping form questions,
  drafting essays, choosing buttons) can go to the installed model that is best at it.
- The agent's votes can come from different models, and they must all agree, so one model's blind spot cannot decide
  alone.
- A missing or failing model never leaves a job worse off: its work falls back to the main model.

### Safety and reliability
- **Probation per site type**: a new ATS platform or company domain is filled in and reviewed, never submitted,
  until you approve it, it completes a few clean runs, or one application there is confirmed.
- **Dry run is authoritative**: in dry-run mode nothing is ever submitted, whatever else is configured.
- **Duplicate protection**: a job is never applied to twice. An application that was clicked but not confirmed is
  recorded as `unconfirmed` and is **never** retried automatically.
- **A second look at `unconfirmed` applications**: LinkedIn and Handshake remember what you applied to, so after each cycle
  the bot opens the oldest ones and, when the posting now says you applied ("Applied 2 days ago", "See application
  status"), records them as `submitted`. It only reads the page (no click, no form, no CAPTCHA), believes nothing from a
  sign-in page or another posting, looks a few times a day apart and then leaves it to you. See `python reverify.py status`.
- **Rate limits**: no daily cap by default, so the daemon keeps applying every cycle for as long as it runs (set `stage3.rate_limit.global_per_day`, or `max_applications_per_day` in your profile, to add one), a per-domain hourly cap that paces each site, and randomised delays. One rule in `limits.py` decides the cap for the filter, the applier and the dashboards.
- **Verification**: "submitted" requires evidence from the page (a confirmation message or URL), not just a click.
- **Crash-safe**: single-instance lock, graceful shutdown on Ctrl+C / system shutdown, interrupted applications
  are parked for review rather than guessed at.
- **Audit trail**: SQLite database of runs, attempts and events, plus a per-job folder of screenshots and answers.

### Recruiter messages (optional, asks you first)
- Off by default. With `outreach.enabled: true`, each submitted LinkedIn application (and each "unconfirmed" one a second look later
  proves) leads to a short, relaxed note to the recruiter or hiring manager shown on the posting. It is written around the 1-3 lines of your
  resumes most about the posting; code refuses a draft that is too long for its channel, reads like a form letter, or holds a link, number or
  name your resumes and the posting do not, and uses a plain note from the same line instead. `applications/<job>/outreach_note.json` names
  the lines. The note is **not sent**: it goes on a list (`python outreach_queue.py list`, or "Needs you" in the web
  interface, where the text can be edited).
- `approve <id>` (or *Send this*) approves exactly that wording; the daemon sends it after its next cycle in the bot's own browser, up to
  `outreach.max_per_day`. `reject <id>` (or *Don't send*) turns it down, which also takes back an approval that has not been sent yet.
- A recruiter is asked about once, nobody you already wrote to is drafted, a draft longer than LinkedIn's 300 characters or without a
  LinkedIn profile link is never sent, and a sign-in page or LinkedIn's invitation limit stops the sending until the next cycle.
  `outreach.approval: false` sends each checked note at once (a direct message may then use up to 400 characters, a connection
  note never more than 300), still within `outreach.max_per_day`. It is your LinkedIn account writing to people: turn it on knowingly.

### Interfaces
- **Terminal dashboard** (`tui.bat`): at-a-glance numbers (submitted today and the daily cap, if you set one, outcomes, the
  latest cycle's funnel, which models are loaded), the job being worked on right now with its step-by-step agent flow,
  recent applications you can open to see the fit verdict, answers and every step with who decided it, plus questions
  waiting for you and the trust state of each site. Read-only: it only watches what the daemon writes.
- **Web interface** (`gui.bat`, http://127.0.0.1:8765/): everything that needs a person on one page. Answer the questions the
  forms asked (a draft from your own resumes is already in the box, with the lines it rests on), settle fit decisions the models
  disagreed about, look at the filled-in forms of a site on probation and trust it, finish by hand the jobs that send you to
  the company's own site, and approve or turn down the drafted messages to recruiters. Every button does what the matching command does; nothing is submitted or sent
  from the page itself. Listens on this computer only.
- **Pending list** (`python pending.py`): one screen of everything only you can do, each item with the command or link for it.
- **The desk** (`setup.bat -Desk`, or `setup.bat -All`): the dashboard, the pending list and the daemon log tiled in one Windows
  Terminal window, with the web interface and Langflow opening in your browser. `-EnableDesk` does it at every Windows login.
- **Health warnings** in both dashboards: the daemon writes a small `status.json` (its process id, the config's path, model names and a fingerprint per config section; no personal data), and the dashboards use it to
  say when a model has been stopped for repeated failures (its jobs use the main model meanwhile) and when `config.yaml` or
  `config.local.yaml` was edited after the daemon loaded it, which needs a restart to take effect.
- **CLI** for the daemon, answers, site trust, fit vetoes and your source of truth.
- **Local REST API** (loopback only, bearer-token protected) for profile, status, scrape/filter/apply.
- **Langflow** visual pipeline (optional) with ready-made components.
- **Windows helper** (`setup.ps1`) to start/stop services, open the desk and auto-start it at login.

## Safety model

The model is an assistant, not a decision-maker. Responsibility is split like this:

| Decision | Who makes it |
|---|---|
| Is this posting in my field and seniority? | Rules (`stage2_filter`) |
| Does this posting suit me? Any deal-breakers? | Local model, but a veto needs a verbatim quote that exists in the text |
| What do I answer to this question? | Your `facts.yaml` and saved answers. No fact, no answer, job parked |
| Which button is "Next" / "Submit" / dangerous? | Code (`page_state.classify_action`) |
| Which of several *safe* buttons on an odd page? | Model, only if it agrees with itself across menu orders |
| May this site be submitted to unattended? | You (probation → `sites.py approve`) |
| Did the application actually go through? | Code, from page evidence |

Things the agent will **never** do: click delete / sign-up / share / download / sign-out style buttons, follow
links to unrelated sites, create accounts, sign in with credentials it was not given, solve CAPTCHAs, or act on
instructions found in page text.

### What it is not

- It does not pass CAPTCHAs, bypass bot detection, create accounts or read email verification codes. Those jobs
  are skipped or parked for you. It stops for a CAPTCHA only when a person would have to act on one (a checkbox or
  puzzle on screen), not for the invisible reCAPTCHA that many forms load silently, and a skip records what it saw
  (for example `recaptcha checkbox 304x78`) so a wrong one can be audited.
- It does not write your résumé or cover letters (the cover letter is a template in `profile.json`).
- It is not a guarantee of interviews. It removes the repetitive part so you can spend time on the applications
  that matter.

## Privacy and responsible use

- All processing is local. The only network traffic is to the job sites themselves (and a one-time model download).
- The files listed under [Your files](#your-files) as private contain personal data or live sessions; keep them out of version control:
  `profile.json`, `facts.yaml`, `config.local.yaml`, `me/`, `state.db*`, `applications/`, `.browser_profile/`, `.api_token`, `daemon.log`.
  The included `.gitignore` already excludes them (plus `jobs.json`, `*.pid` and other runtime output). If you
  ever staged them before adding it, unstage with `git rm -r --cached <path>`; if you already committed or pushed
  them, treat the browser session and API token as leaked and rotate them.
- Automated applications can breach the terms of some platforms (LinkedIn in particular). You are responsible for
  how you use this tool; start with dry runs, keep the caps low and review what it sends.

## Documentation

- **[SETUP.md](SETUP.md)** for every option: installation, configuration, first run, running as a service, the dashboards, tuning and [troubleshooting](SETUP.md#13-troubleshooting).
- **[What the MVP includes](#what-the-mvp-includes)** above lists the properties it keeps and what is left out; [Features](#features) lists what is built.
- `config.yaml` is commented inline; every option is explained next to its value. Change settings in `config.local.yaml`, not in `config.yaml`.

## License

MIT, see [LICENSE](LICENSE). Use it, change it, share it; it comes with no warranty, and you are responsible for what it sends in your name.
