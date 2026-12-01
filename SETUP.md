# Setup Guide

How to install, configure and run the AI Auto Job Applier. For what the project is and why it behaves the way it
does, read the [README](README.md) first: its [Features](README.md#features) list what is built, [What the MVP includes](README.md#what-the-mvp-includes)
the properties it keeps and what is left out, and [Installation and setup](README.md#installation-and-setup) the short path through this guide.

**Contents**
1. [Requirements](#1-requirements)
2. [Install](#2-install)
3. [Create your profile and fact sheet](#3-create-your-profile-and-fact-sheet)
4. [Configure](#4-configure)
5. [Log in to the sites you use](#5-log-in-to-the-sites-you-use)
6. [First run: a dry run](#6-first-run-a-dry-run)
7. [Review, approve, go live](#7-review-approve-go-live)
8. [Running it as a service](#8-running-it-as-a-service)
9. [REST API and Langflow](#9-rest-api-and-langflow-optional)
10. [Tuning for your hardware](#10-tuning-for-your-hardware)
11. [Files it creates](#11-files-it-creates)
12. [Testing](#12-testing)
13. [Troubleshooting](#13-troubleshooting)

---

## 1. Requirements

| Need | Details |
|---|---|
| OS | Windows 11. The Python code is portable; `setup.ps1` / `setup.bat` and the auto-start helper are Windows-only |
| Python | 3.14 (developed and tested on 3.14.1; other versions are untested) |
| Ollama | <https://ollama.com>, serving a small instruct model. Default: `qwen2.5:7b` (about 4.7 GB) |
| GPU / CPU | 8 GB VRAM fits the default model fully on the GPU (about 3 s per short call). CPU-only works but is slower |
| RAM / disk | 16 GB RAM recommended; a few GB for the model and the Playwright browsers |
| Browsers | Playwright's Firefox and/or Chromium (installed below) |

Everything runs locally. No account or API key is needed for the AI part.

## 2. Install

Open PowerShell in the project folder.

**Python packages**

```powershell
python -m pip install -r requirements.txt
```

`requirements.txt` includes `langflow`, which is large and only needed for the optional visual pipeline
([section 9](#9-rest-api-and-langflow-optional)). If you do not want it, install just the core:

```powershell
python -m pip install playwright pyyaml pytest
```

**Browsers**

```powershell
python -m playwright install firefox chromium
```

**Local model**

```powershell
ollama pull qwen2.5:7b
```

Check that Ollama is serving it:

```powershell
curl http://127.0.0.1:11434/api/tags
```

Ollama's default context window is only 2048 tokens. The project works inside that, but longer postings and forms
get trimmed. For better results raise it on **both** sides ([section 10](#10-tuning-for-your-hardware)).

## 3. Create your profile and fact sheet

You write two files. They are the *only* things the bot is allowed to say about you.

### 3.1 `profile.json`: who you are and what you want

Generate it from your résumé, then say what a résumé cannot:

```powershell
python profile_gen.py --resume my-resume.md --location "Lisbon, Portugal" --authorized PT --min-salary 60000 --currency EUR --seniority mid --remote yes
```

`profile_gen.py` (which `setup.ps1` also runs when `profile.json` is missing) reads a `.md`, `.html` or `.txt` résumé, or a folder of
résumé versions. It looks where you point it with `--resume`, then in `AUTO_APPLIER_RESUME_DIR` (default `./resume-template`),
then in `me/resumes`. From the résumé it takes your name, email, phone, links and the technologies listed in its skills section,
**and nothing else**: no skill is added for you. What a résumé cannot say (where you live, where you may work, the pay you need,
your level, whether remote is fine) stays empty unless you give the option shown above, and the command lists what is still
empty, because a wrong guess would be sent to employers. `--exclude-company` and `--exclude-keyword` (repeatable) fill the
exclusions. The profile it writes starts in `dry_run` (forms are filled in, nothing is submitted): change `mode` when you have
watched a few runs. It never overwrites an existing `profile.json` without `--force`. Or write the file by hand:

Create `profile.json` in the project folder:

```json
{
  "schema_version": "2.0",
  "name": "Ada Lovelace",
  "first_name": "Ada",
  "last_name": "Lovelace",
  "email": "ada@example.com",
  "phone": "+15551234567",
  "location": "London, UK / Remote",
  "remote_ok": true,
  "work_authorization": ["GB", "US"],
  "min_salary": 90000,
  "currency": "USD",
  "seniority": "senior",
  "skills": ["Python", "PostgreSQL", "Docker", "API Design", "TypeScript"],
  "linkedin": "https://www.linkedin.com/in/your-handle/",
  "portfolio": "https://example.com",
  "github": "https://github.com/your-handle",
  "exclusions": {
    "companies": ["Some Company I Won't Work For"],
    "keywords": ["unpaid", "commission-only"],
    "domains": []
  },
  "attachments": {
    "resume_path": "C:\\Users\\you\\Documents\\resume.pdf",
    "cover_template": "Dear Hiring Team,\n\nI am excited to apply...\n\nBest regards,\nAda Lovelace",
    "portfolio_url": "https://example.com"
  },
  "mode": "autonomous"
}
```

| Field | Meaning |
|---|---|
| `name`, `first_name`, `last_name`, `email`, `phone`, `linkedin`, `portfolio`, `github` | Contact details typed into application forms |
| `location`, `remote_ok`, `work_authorization` | Used by the model fit check and as answers to related questions (list of country codes) |
| `min_salary`, `currency` | Postings that state a pay range clearly below this are dropped |
| `seniority` | `junior`, `mid`, `senior`, `staff`, `lead`, ... Senior profiles automatically skip junior/intern roles |
| `skills` | Drives the skill-match score in stage 2 |
| `exclusions.companies / keywords / domains` | Never apply to these |
| `attachments.resume_path` | Absolute path to the résumé PDF that gets uploaded. **Required**: a form that needs a file and has none configured is parked, never submitted without it |
| `attachments.cover_template` | Cover-letter text for forms that have a cover-letter box |
| `attachments.resumes`, `attachments.resume_rules` | Optional, for [several resume versions](#several-resume-versions): `{name: path}` of your PDFs, and `{name: [words]}` that make a job title or posting name that kind |
| `mode` | `autonomous`, `assisted` or `dry_run` (see below). A generated profile starts as `dry_run`; leave it out to follow `stage3.mode` in the config |
| `max_applications_per_day`, `max_applications_per_domain_per_hour` | Optional overrides of the caps in `config.yaml` |

Optional keys for the relevance gate: `target_titles` (title words you want), `title_exclusions` (title words to
drop) and `exclude_junior_roles` (`true`/`false`, default depends on `seniority`).

**Modes.** `dry_run`: fill and review, never submit. `autonomous`: submit unattended. `assisted`: pause and ask
`Submit? [y/N/s]` in the terminal for each job (needs a foreground terminal, so it does not work as a hidden
background service). If **either** `profile.json` or `config.yaml` says `dry_run`, dry run wins; a missing or
unrecognised mode also means dry run.

### 3.2 `facts.yaml`: what the bot may say about you

Generate a starter file from your profile (it never overwrites an existing one):

```powershell
python answers.py facts-init
```

Then open `facts.yaml` and fill it in. Sections: `work_authorization`, `availability`, `compensation`,
`location`, `employment`, `experience` (including `years_by_skill`), `education`, `languages`, `demographics`,
`preferences` and `narrative`.

Rules the bot follows:

- It answers form questions **only** from this file, your contact details in `profile.json`, and answers you saved
  with `answers.py`.
- `null` means **not stated**. The bot does not pre-fill it and does not guess: a *required* question it cannot
  answer parks that job as `needs_review` and shows up in `python answers.py pending`.
- Nothing here is checked against reality. Only write what is true. Be especially careful with sponsorship,
  years of experience, salary and the `demographics` block (leave those `null` to never answer them).

## 4. Configure

`config.yaml` holds the defaults every user starts from and is commented inline. **Put your own changes in `config.local.yaml`**
next to it (create it yourself). It is never committed and is merged over the defaults, so a `git pull` can update the defaults
without touching your setup:

```yaml
# config.local.yaml: only what differs from config.yaml
stage1:
  target_urls:                          # a list replaces the default list as a whole, so repeat what you want to keep
    - "https://www.linkedin.com/jobs/"
    - "https://boards.greenhouse.io/<company>"
stage3:
  rate_limit: {global_per_day: 10}      # inside a section only the keys you write change
```

Everywhere this guide says "in `config.yaml`", the same setting works in `config.local.yaml`, and that is where it belongs.
The settings you will most likely touch:

### Job sources: `stage1.target_urls`

```yaml
stage1:
  target_urls:
    - "https://boards.greenhouse.io/<company>"      # public board, read via API, no login
    - "https://jobs.lever.co/<company>"             # public board, read via API, no login
    - "https://www.linkedin.com/jobs/search/?keywords=backend%20engineer&f_WT=2"   # needs a logged-in browser
    - "https://app.joinhandshake.com/job-search/"   # needs a logged-in browser
  max_pages: 10
```

Greenhouse and Lever boards are the most reliable sources. A URL on those domains that does not name a company is
skipped. Any other URL is opened in the browser and scraped.

Two things to know about company boards:

* A posting's apply link can point at the company's own careers site (Dropbox and CircleCI do) instead of Greenhouse. The
  agent still handles it, but that site is a new kind of site for [probation](#72-approve-sites-probation): prepared, not
  submitted, until you approve it or it has been prepared cleanly a few times.
* `stage2.stale_posting_days` counts from the date a posting was **first published**, and some companies keep evergreen
  listings open for years (Canonical's median is over two years). The built-in default is 30 days, which dropped 83% of
  the postings on seven boards tried, so `config.yaml` uses 90. If a board you added still yields almost nothing, check
  the stage 2 line of the log for how many postings were dropped as expired.

### Where you can work: `stage2.location`

```yaml
stage2:
  location:
    enabled: true
    remote_authorized: keep   # "Remote - US" when you may work there but live elsewhere: keep | drop
    check_description: true   # read "must reside in the United States" style sentences
    always_keep: []           # words that keep a posting whatever its location says, e.g. ["lisbon"]
    preferred: [US, CA]       # apply to postings located here FIRST; names or ISO codes
```

**Preferred places.** `preferred` sorts the queue, in stage 2 and again when stage 3 takes its jobs: postings that name a preferred country (or a state or
city of one) go first, postings that do not say where they are (blank, a bare `Remote`, `Americas`, `Worldwide`) come next, and postings that name only other
places come last. Within each group the best match comes first. It also keeps a *remote* posting tied to a preferred country for the fit check even when you
live elsewhere and your `authorized_countries` does not list it (`Remote - Canada`); on-site ones still need `willing_to_relocate`. It says nothing about work
authorization: what the forms are told still comes only from `facts.yaml`. Leave it empty to turn the ordering off. When stage 3 reads the real posting it
checks "must reside in ..." sentences against where you live, so a posting whose card showed no location is still refused if its text rules you out.

The filter removes postings you could not take up, before any model spends time on them. It reads **where you live**
(`location.country`, `location.city`), **where you may work** (`work_authorization.authorized_countries`) and **whether
you would relocate** (`location.willing_to_relocate`) from `facts.yaml`, with `profile.json` as the fallback. If it cannot
tell where you live it does nothing.

| Posting says | Result |
|---|---|
| Remote or based only in countries you cannot work from (`Remote Spain`, `London`, `Home based - EMEA`) | dropped |
| Anywhere, your region or country (`Home based - Worldwide`, `Remote - Americas`, `Remote - Mexico`) | kept |
| On-site or hybrid in a country you may work in but do not live in (`New York, NY`) | dropped, unless `willing_to_relocate: true` |
| Remote, tied to a country you may work in (`Remote - US`) | kept, or dropped with `remote_authorized: drop` |
| On-site or hybrid in another city of your own country (`Hybrid - Mexico City`) | dropped unless it is your city; a bare `Mexico City` (no mode stated) is kept |
| `Hybrid` / `In-Office` with no place named | dropped (you would have to be there, and nothing says where) |
| A work mode at the end of the **title** (`Backend Engineer - Hybrid`, `Engineer (Remote)`) while the location names none | the title's mode is used as if the location had said it; a title naming both (`(Hybrid or Remote)`), or a mode in the middle of a phrase (`Engineer - Hybrid Cloud Platform`), says nothing |
| A bare `Remote`, `Distributed`, an unknown city or empty | kept: the fit check judges it |
| The text says you must live in the United States / Germany / ... and names no place you live | dropped, unless the text also names your country |

It only drops what it is sure about, and a bug in it keeps the posting rather than stopping a cycle. The daemon prints the
number dropped and a few examples each cycle (`[Stage 2]   not for you: ...`), and the dashboard shows the count. `willing_to_relocate`
left empty counts as "not stated", which is treated like no. If it wrongly drops a place you do want, add a word from the
location to `always_keep`. Postings the filter keeps still go through the fit check, which has the last say.

> `stage1.blocklist`, `stage1.robots_respect` and `stage1.sandbox` belong to the experimental
> `stage1_generate/` scraper generator. The daemon's own ingestion does not read them.

### How often and how much

```yaml
daemon:
  interval_seconds: 3600        # one cycle per hour

stage3:
  mode: "autonomous"            # autonomous | assisted | dry_run
  max_attempts: 3               # failed postings are retried at most this often; unconfirmed ones never
  rate_limit:
    global_per_day: 0           # 0 (or empty) = no daily cap; a number = rolling 24 h cap on real submissions. max_applications_per_day in profile.json wins over this
    per_domain_per_hour: 5
    min_delay_seconds: 5        # random pause between applications
    max_delay_seconds: 15
  resume_per_job: true          # attach the resume version that fits the job (resume-frontend.pdf for a frontend title); false = always the default
```

#### Several resume versions

If you keep more than one PDF, name them `resume-<kind>.pdf` next to the default one (`resume-frontend.pdf` beside `resume-base.pdf`), or list them in
`profile.json` under `attachments.resumes` (`{"frontend": "C:/path/resume-frontend.pdf"}`). The version that fits the job is uploaded, decided by plain keywords and
no model: the job **title** first ("Frontend Engineer" picks `frontend`, "Backend Engineer" picks `backend`); only when the title names neither, the posting text,
and then only if it clearly leans one way (at least 4 keyword hits and twice the other kind's). Anything unclear (a "Full Stack" title, a tie, a kind you
have no PDF for) gets your default, `attachments.resume_path`, never the other kind. Replace the keywords per kind with `attachments.resume_rules`
(`{"frontend": ["react", "ui"]}`). `resume_per_job: false` always uploads the default. When a version other than the default is attached, the daemon log says which (`[Stage 3] Resume for this job: frontend version (resume-frontend.pdf)`).

### The model

```yaml
llm:
  endpoint: "http://127.0.0.1:11434/v1"
  model: "qwen2.5:7b"
  context_tokens: 2048          # prompt budget; see "Tuning for your hardware"
  timeout_seconds: 60
```

### Using more than one model (optional)

By default one model does every job. If you have several models installed you can give each job to the one that is
best at it. This is a `models:` block, off in the shipped `config.yaml` because it depends on what you have installed. Put yours in `config.local.yaml`:

```yaml
models:
  roles:                                  # a role = a model, plus any overrides of the llm block above
    judge: {model: "qwen2.5:7b"}
    pilot: {model: "qwen2.5-coder:7b", context_tokens: 4096}
  tasks:                                  # which role does which job
    fit: judge
    questions: judge
    agent: [judge, pilot]                 # one vote per entry, in turn
```

| Task | What the model does | Notes |
|---|---|---|
| `fit` | judges a posting against you | needs reading and judgement |
| `questions` | maps a form question to your facts | strict JSON; abstaining is the right answer when the facts do not say |
| `essay` | drafts a free-text answer from your resumes and notes (`answers.open_ended: propose` or `generate`) | quotes the lines it used; a draft is checked in code before anyone sees it |
| `verify` | confirms a drafted answer against the lines it quoted | give it a DIFFERENT model than `essay`/`questions` (for example `verify: heavy`); with `answers.require_independent_verifier: true` a draft is only trusted when it did |
| `agent` | chooses between buttons on an unfamiliar page | a list of roles: vote *k* is cast by role *k* in menu order *k*, and the votes must still all agree |

A task you do not list uses the `llm` block, so you can adopt this one job at a time.

What happens when something is missing:

- At startup the daemon checks every role that a task uses and prints a `[Daemon] Models:` line for each. A role
  whose model is not installed is not used; its tasks use the `llm` model instead.
- If a role's model fails while running (not loaded, out of memory, prompt too big for its window), that one request
  is retried on the `llm` model. Adding a model therefore cannot leave a job worse off than before it existed.
- Fit verdicts are cached per model, so changing the `fit` model re-judges postings instead of reusing old verdicts.
- **A model that keeps failing is left alone.** After two requests in a row that get no answer at all (Ollama
  restarting, out of memory, swapped out), that model is not asked again for two minutes: callers fail at once instead
  of waiting out a timeout per job, and a role goes straight to the `llm` model. After the cool-down one trial request
  goes through; success resumes normal use. A reply that is merely bad (broken JSON) does not count. The daemon log says
  `[LLM] model '…' did not answer 2 requests in a row` once per outage, and `is answering again` when it recovers.
  Tune with `llm.breaker: {failures: 2, cooldown_seconds: 120}`; `breaker: false` turns it off.
- **A role can ask for free RAM.** `min_free_ram_gb: 5.5` on a role (for a big model that spills into system RAM) means
  it is used only while that much RAM is available, or if it is already loaded; otherwise its work goes to the `llm`
  model and the log says so now and then. An unreadable RAM figure never blocks a role.
- **The `fit_review` task** (`tasks: fit_review: heavy`) names the model that gives a second opinion on a deal-breaker
  veto ([section 7.4](#74-fit-vetoes-check-what-the-models-skipped)). It must be a different model from `fit`'s; with no
  `fit_review` role, or the same model, there is no second opinion. If that role cannot be used right now (model down,
  or short of the RAM `min_free_ram_gb` asks for) the veto is postponed, never confirmed by the judge alone.
- **An outage never costs a job its attempts.** With `fit.on_llm_error: skip`, a job whose fit could not be checked is
  skipped for now and tried again next cycle without using up one of its `max_attempts`, however long the outage lasts.

Things to know when you add models:

- **Context size.** Ollama's OpenAI endpoint cannot set the window per request. Bake it into the model with a
  Modelfile (`PARAMETER num_ctx 4096`) and put the same number in the role's `context_tokens`.
- **Importing a model file into Ollama** (`ollama create name -f Modelfile` with `FROM path\to\model.gguf`) does not
  always pick up the chat format. Check `ollama show name --modelfile`: if it says `TEMPLATE {{ .Prompt }}`, the model
  would receive your system and user text without role markers and answer badly. Copy the `TEMPLATE` of a model of
  the same family (`ollama show qwen2.5:7b --modelfile`) into your Modelfile.
- **Swapping costs time.** Ollama loads and unloads models on demand. Two models that do not fit in VRAM together
  take 10 to 30 seconds to swap, so give a single model as many of the jobs as you can.
- **Measure before you trust.** General-purpose and code-tuned models fail differently: one may refuse to act, another
  may answer confidently and wrongly, a third may break the JSON format on long answers. Try a role on your own
  postings and forms before giving it a job where a wrong answer costs something.

### Fit check, answers and the agent

```yaml
fit:
  enabled: true
  min_score: 0.5                # below this the job is skipped for good
  deal_breakers_veto: true
  on_llm_error: "skip"          # "skip": never apply unchecked; the job is retried next cycle | "allow": apply anyway if the model is down

answers:
  enabled: true
  accept_consents: true         # tick privacy/terms/accuracy boxes (never marketing opt-ins)
  open_ended: "propose"         # essays: "review" parks them untouched | "propose" drafts one from your resumes/notes and parks it for your OK | "generate" fills in a verified draft
  answer_optional: false
  evidence: true                # a question the fact sheet cannot answer is tried against your resumes and notes (quoted, checked, verified)
  evidence_passages: 6          # how many lines of your sources one question may be shown
  require_independent_verifier: false   # true: a draft is only trusted when a different model than its author confirmed it (models.tasks.verify)

agent:
  enabled: true                 # false: sites without a dedicated handler are skipped
  takeover: true                # a handler that finds nothing it knows how to do (LinkedIn "no apply button") hands the page to the agent
  max_steps: 30
  max_seconds: 360
  consensus: 2
  allowed_domains: []           # extra sites the agent may follow to
  probation:
    enabled: true
    clean_runs_to_trust: 3      # 0 = only your approval (or a confirmed submission) can trust a site
```

**Uploads.** The agent attaches your resume (`attachments.resume_path`, or the version that fits the job) and, where a form has a slot for it, `attachments.cover_letter_path`. A form's own file
fields are filled in directly. A page that makes its file input only when a button is pressed (an "Upload resume" button, a "Drop your resume here or click to browse" zone) is handled too:
the agent presses the button once and hands the file to the picker that opens, but only for a button that names the resume or the cover letter (on its own or through the
label beside it), only when the form has no file field of that kind, and only when that file is configured and exists. A button for anything else (a photo, a transcript) is never pressed,
and a generic required slot gets `attachments.default_path` if you set one. The trace (`steps.jsonl`, the `so_far` of the next step) says which button was pressed and whether the page then showed the file's name.

**Messages to recruiters** are off (`outreach.enabled: false`). When you switch them on, each application that goes through on LinkedIn leads to
a short note to the recruiter shown on the posting, drafted from your profile (by the local model, or from `outreach.template` when the model
gives nothing usable). **The note is not sent.** It goes on a list, and nothing leaves your computer until you approve it:

```powershell
python outreach_queue.py list                          # what is waiting, with ids
python outreach_queue.py show 3                        # one in full
python outreach_queue.py approve 3                     # send it as drafted ...
python outreach_queue.py approve 3 --text "Hi Dana, ..."   # ... or in your own words (at most 300 characters)
python outreach_queue.py approve --all                 # every waiting one, as drafted
python outreach_queue.py reject 3                      # never; also takes back an approval that has not been sent
python outreach_queue.py status                        # on or off, counts, today's cap
```

The web interface shows the same list under *Needs you* with the text editable (*Send this* / *Don't send*), and the pending list counts it.
The daemon sends approved messages after its cycle, in the bot's own browser (so it is your LinkedIn account that writes), at most
`outreach.max_per_day` a day, and exactly the wording you approved. It does not send a message that is longer than 300 characters, to a link that is not a LinkedIn profile, or to
someone you already contacted; a sign-in page or LinkedIn's invitation limit stops the sending until the next cycle and the message stays approved.
A recruiter is asked about once (a note you turned down is not drafted again), and no more drafts are written while `outreach.max_waiting` wait for you.
`outreach.approval: false` sends without asking; leave it as it is.

## 5. Log in to the sites you use

LinkedIn and Handshake need a logged-in session. The bot uses its own persistent browser profile
(`.browser_profile/`). Two ways to give it a session:

**Log in once in the bot's browser** (recommended). A visible browser opens; log in, then press Enter in the
terminal to save the session:

```powershell
python daemon.py --login https://www.linkedin.com/login
```

Repeat for each site (for example `https://app.joinhandshake.com/login`). Use `--browser chromium` if you
configured Chromium.

**Or import cookies from your everyday Firefox profile:**

```powershell
python daemon.py --sync-cookies
```

With `browser.auto_sync_system_cookies: true` (the default) this also happens automatically each time the
daemon starts. Be aware that this copies live session cookies of your personal Firefox into `.browser_profile/`.

The bot never types passwords. If a site asks it to sign in mid-application, that job is parked.

## 6. First run: a dry run

Always start here. A dry run does everything except the final submit and **never counts against the daily cap**.

```powershell
python daemon.py --once --dry-run
```

At startup you should see a line like `[Daemon] LLM OK: ...`. If it says `WARNING`, fix Ollama first
([troubleshooting](#13-troubleshooting)). Then watch the three stages report: how many listings were scraped, how
many qualified, and what happened to each application.

Each job gets a folder, `applications/<job>/`:

| File | What it is |
|---|---|
| `form_snapshot.png` | Screenshot of the filled-in form, ready to submit |
| `answers.json` | Every question and the answer the bot chose, with its source |
| `fit.json` | The fit assessment: score, verdict, deal-breakers (with the quote) |
| `trace/` | For jobs the agent handled: `steps.jsonl` and one screenshot per step |
| `probation.json` | Written when a site is on probation: why it was held and how to release it |
| `failure.png`, `failure.json` | Written when an application went wrong: what the page looked like and what was happening. The web interface shows them next to the failed job |

Check that names, contact details, the résumé upload and the answers are right. Then look at the overall state:

```powershell
python answers.py pending
python sites.py list
python -c "import sqlite3; print(sqlite3.connect('state.db').execute('select status, count(*) from applications group by status').fetchall())"
```

## 7. Review, approve, go live

### 7.1 Answer anything it was missing

The easiest way is the web interface (section 9, "The web interface"): `gui.bat` opens a page with every waiting question, a
draft from your own resumes already in the box where there is one, and a button that saves your answer and queues the jobs
again. The commands below do the same.

`python answers.py pending` lists the *required* questions that stopped applications, most-needed first. Answer one
and it is reused everywhere:

```powershell
python answers.py set "Are you willing to relocate?" "No" --requeue
```

`--requeue` puts the jobs that were only waiting on that answer back in the queue (only while the posting is still
listed). Other commands: `answers.py list`, `answers.py forget "<question>"`, `answers.py requeue [JOB_ID]`.
You can also add the fact to `facts.yaml` and requeue.

Questions your fact sheet cannot answer are tried against your resumes and notes first (see "Answering application
questions" in the README). When that produces a draft, `pending` shows it under the question, with the files and the exact
lines it rests on, and whether a model confirmed it:

```powershell
python answers.py approve "Why do you want to join Acme?" --requeue     # accept the draft (saved for that company only if it names it)
python answers.py approve "Tell us about yourself" --text "My own wording" --requeue
python answers.py approve --all-verified --requeue                       # every draft a model confirmed
```

Nothing a model wrote is filled in unless it passed the checks, and an essay only when `answers.open_ended` is `generate`.

### 7.2 Approve sites (probation)

A kind of site (an ATS platform such as `greenhouse`, or a company domain) is **on probation** until it earns trust.
While on probation the application is filled in and reviewed but **not submitted**. It becomes trusted when you
approve it, when it has been filled in cleanly for `clean_runs_to_trust` different jobs (dry runs count), or when
one application there is confirmed. Because a new install has no confirmed submissions, expect to approve each
site type yourself the first time.

```powershell
python sites.py list                 # every site type seen, trust state, what is waiting on it
python sites.py approve greenhouse   # trust it and release the jobs parked on probation
python sites.py revoke greenhouse    # put it back on probation
```

Review a couple of `applications/<job>/` folders from a site before approving it. Use the name `sites.py list`
shows.

### 7.3 Go live

Make sure no `dry_run` is set in `profile.json` or `config.yaml` (`mode: autonomous`), then run the daemon:

```powershell
python daemon.py
```

Stop it with Ctrl+C. The current application finishes or is parked, then the daemon exits; a second Ctrl+C exits
immediately.

How outcomes are recorded:

| Status | Meaning |
|---|---|
| `submitted` | The site confirmed it (confirmation text or URL seen) |
| `unconfirmed` | Submit was clicked but no confirmation appeared. **Never sent again automatically**. On LinkedIn and Handshake the bot looks at the posting again later (below); anywhere else check the site |
| `needs_review` | Parked: needs an answer, the form rejected the submit, probation, or an interrupted run |
| `failed` | Error; retried up to `stage3.max_attempts` |
| `skipped` | A CAPTCHA challenge on screen (the reason names what was seen), login wall, closed posting, or a poor fit. Closed and not-a-fit are permanent; a CAPTCHA skip is retried later |
| `duplicate` | The site says it was already applied to |

#### A second look at `unconfirmed` applications

LinkedIn and Handshake remember what you applied to: a posting you applied to shows "Applied 2 days ago" and "See application status".
So after each cycle the daemon opens the oldest `unconfirmed` applications on those two sites and reads the page. When it says you
applied, the application is recorded as `submitted` (the note says which words were seen). Nothing else changes: the bot never clicks,
fills in or sends anything on that look, never answers a CAPTCHA, and a late confirmation does not make the site trusted
(probation is unchanged).

A look that proves nothing is written down and not held against the application: a redirect to a sign-in page (the log asks you to
sign in again with `python daemon.py --login <url>`, and that site's other postings wait for the next cycle), a CAPTCHA, or a page that
ended up on a different posting. A page that is fine but does not say you applied counts as one miss. After `max_checks` misses the
application is left to you.

```yaml
reverify:
  enabled: true
  sites: [linkedin, handshake]   # sites that remember applications; on any other site a second look proves nothing
  min_age_hours: 6               # time the site gets to show the application before the first look
  recheck_hours: 24              # between two looks at the same posting
  max_checks: 4                  # looks that found the posting without a sign of an application
  max_per_cycle: 5
```

```powershell
python reverify.py status    # each unconfirmed application, how often it was looked at and what the last look found
python reverify.py run       # look now (stop the daemon first: both use the bot's browser)
```

### 7.4 Fit vetoes: check what the models skipped

A "deal-breaker" the model quotes from a posting is the one fit verdict that overrides a good score, and small models
sometimes get it wrong (a posting says "US work authorization required" and the model decides you lack it, although
your facts say you have it). A veto is therefore checked three ways before it is final:

1. **Your own facts.** If the quote is already answered by `facts.yaml` (it asks for work authorization in a country you
   are authorized in, or names the city you live in) the veto is dropped by code. Citizenship, clearances, residence
   and relocation are never waived this way. If `requires_sponsorship` is unstated (`null`), a quote that mentions
   sponsorship is not waived: whether you need sponsorship is your decision, not an assumption.
2. **A second model.** With a `fit_review` role configured (see "Using more than one model") and a veto that
   overrides a good score (the fit score alone would have applied), a *different* model judges the posting on its own,
   without being told what the first said. If it also skips, the skip is final. If it would apply, **nothing is skipped
   or applied**: the job is parked (`needs_review`, code `fit_disagreement`). If it cannot be asked right now, the skip
   is postponed and tried again next cycle without using up one of the job's attempts.
3. **You.** Whatever the models said:

```powershell
python fit_review.py list             # every veto and disagreement, newest first
python fit_review.py show <job>       # the models' reasoning: score, the quoted deal-breakers, the second opinion
python fit_review.py approve <job>    # apply to it after all (queued again; no model can veto it)
python fit_review.py reject <job>     # skip it for good (no model is asked again)
```

The first few characters of the job id are enough. The dashboard's `v` key lists the same postings, disagreements first.
Switch the second opinion off with `fit.second_opinion: false`.

## 8. Running it as a service

`setup.bat` is the Windows launcher (it runs `setup.ps1`). With no arguments it shows an interactive menu;
the flags below skip the menu.

> **PowerShell does not run a program from the current folder by its bare name.** In PowerShell write `./setup.bat -All -Background`
> (and `./gui.bat`, `./tui.bat`); in Command Prompt, and in the Windows Run box, `setup.bat -All -Background` works as written.
> Every `setup.bat` / `gui.bat` / `tui.bat` command in this guide and in the README is written for Command Prompt.

| Command | What it does |
|---|---|
| `setup.bat -All` | Start everything and open it: the daemon, the web interface (port 8765), the REST API (port 8000) and Langflow (port 7860), and in front of you the dashboard, what is waiting for you and the daemon log in one Windows Terminal window, with the web interface and Langflow opening in your default browser once they answer (`-NoGui` leaves the browser out, `-Browser chromium` picks the engine the daemon applies with). The same as `setup.bat -Desk` |
| `setup.bat -All -Background` | Start the same four services silently, opening nothing (what the login entry and the "restart it" hints use) |
| `setup.bat -Gui` | Open the web interface for what needs you in your browser (starts it if it is not running) |
| `setup.bat -Daemon -Background` | Start only the daemon, detached |
| `setup.bat -Status` | Show what is running |
| `setup.bat -Logs` | Stream the live daemon log |
| `setup.bat -StopAll` | Stop the daemon, web interface, API and Langflow |
| `setup.bat -StopDaemon` | Stop only the daemon |
| `setup.bat -DryRun` | One dry-run cycle |
| `setup.bat -EnableAutoStart` / `-DisableAutoStart` | Start everything at Windows login, hidden (adds or removes a script in your Startup folder) |
| `setup.bat -Desk` | Open the desk now: dashboard, what is waiting for you, and the daemon log, tiled in one Windows Terminal window; the web interface and the Langflow web UI open in your default browser once they answer (`-NoGui` leaves the browser out) |
| `setup.bat -EnableDesk` / `-DisableDesk` | Open the desk at every Windows login and start the services there (replaces `-EnableAutoStart`; add `-DaemonOnly` to leave out the API, Langflow and the browser, or `-NoGui` to leave out only the browser) |
| `setup.bat -Login "<url>"` | Open the login browser for a site |
| `setup.bat -SyncCookies` | Import cookies from your personal Firefox |
| `setup.bat -Test` | Run the test suite |
| `-Browser "chromium"` | Add to any command to choose the browser engine |

The daemon writes `daemon.log` and holds a single-instance lock in `state.db`, so a second copy refuses to start.
If the machine lost power and the lock is stale, the launcher clears it when it can confirm the process is gone.
After a crash, anything that was mid-application is parked as `needs_review` rather than retried blindly.

> After changing code or `config.yaml`, restart the daemon: `setup.bat -StopAll`, then `setup.bat -All -Background`.

**The daemon tells the dashboards when it needs you.** While it runs it keeps a small `status.json` beside `state.db` (written every few
seconds, replaced in one step, removed when the daemon exits cleanly). It holds the daemon's process id, which config files it loaded
(a fingerprint per section, not the content) and which models it has stopped asking. The terminal dashboard and the web interface read it,
and only trust it while that process still holds the lock. They show two kinds of warning:

* **"config edited since the daemon started (llm, stage3)"**: the daemon reads `config.yaml` and `config.local.yaml` once, at start, so it
  is still running the old settings. The warning names the sections that differ and says how to restart.
* **"model ... is not answering"**: that model failed twice in a row and is left alone for two minutes (see "A model that keeps failing is
  left alone"); the line counts down and its jobs use the main model meanwhile. It disappears when the model answers again.

Nothing else uses the file, and a failed write is ignored, so it can never stop a cycle.

## 9. REST API and Langflow (optional)

### REST API

```powershell
python api.py --port 8000
```

It listens on loopback only and every request needs a bearer token, created on first start in `.api_token`
(or set `AUTO_APPLIER_API_TOKEN`).

```powershell
$token = (Get-Content .api_token -Raw).Trim()
Invoke-RestMethod http://127.0.0.1:8000/api/status -Headers @{ Authorization = "Bearer $token" }
```

| Route | Method | Purpose |
|---|---|---|
| `/api/profile` | GET / POST | Read `profile.json`, or merge the posted fields into it |
| `/api/status` | GET | The five latest runs plus counts of known, submitted and pending jobs |
| `/api/jobs` | GET | The contents of `jobs.json` (the last exported job list) |
| `/api/scrape` | POST | Fetch a Greenhouse/Lever board (`{"source": "greenhouse", "board": "acme"}`) |
| `/api/filter` | POST | Run stage 2 on a list of jobs |
| `/api/apply` | POST | Run stage 3 on a list of jobs. **A dry run unless the body has `"dry_run": false`** (the literal JSON `false`) |

### Langflow

```powershell
python run_langflow.py run --port 7860
```

Open <http://localhost:7860> and import `auto_applier_flow.json` for a visual Profile → Scraper → Filter → Applier →
Metrics pipeline built from this project's components. The Applier component defaults to dry run.

The components import this project's modules, so Langflow must be able to find the folder. Start it from the project
folder (the default), or set `AUTO_APPLIER_HOME` to the project's path first.

### Terminal dashboard

```powershell
tui.bat
```

The first run creates a small environment (`.venv-tui`, a few MB: Textual and PyYAML) and then opens the dashboard.
Textual lives in its own environment on purpose: installing it into the main one would upgrade `rich` and could break
Langflow. Open it in a second terminal window; it can stay open next to the daemon.

It is **read-only**. It reads `state.db` (opened read-only), `daemon.log`, the per-job folders under `applications/`
and asks Ollama which models are loaded; it never writes and never touches the daemon.

| Panel | Shows |
|---|---|
| Top line | whether the daemon is running (checked from its lock and process, never by signalling it), which models Ollama has loaded and how much GPU memory they use, the mode, and when the next cycle starts |
| Warnings (only when there is one) | under the top line, from the daemon's `status.json`: the config was edited after the daemon started (and how to restart it), or a model has been stopped for repeated failures and when it is asked again |
| Today | submissions in the last 24 hours against `stage3.rate_limit.global_per_day`, today's outcomes, all-time totals and a 7-day sparkline |
| Latest cycle | the funnel: scraped, what each filter removed, what reached stage 3, and what happened to it |
| Models | what is loaded now, and each configured role (`models:`) with whether its model is loaded and which tasks use it |
| Now | the job being worked on: `open ▸ fit 84% ✓ ▸ click "Apply" ▸ fill form ▸ click "Next" …`, a **◆** marking a step chosen by a model, and the reason for the latest step |
| Recent applications | newest first; **↑↓ and Enter** open a job: outcome, fit verdict and summary, answers by source, and a table of every agent step with who decided it and why |
| Needs you | questions waiting for an answer (`python answers.py pending`) and each site's trust state (`✓` trusted, `n/m` clean runs toward trust) |

Keys: `Enter` open the selected job, `Esc` back, `o` open that step's screenshot, `f` open the job's folder, `l` the
daemon log, `v` the fit decisions, `r` refresh now, `q` quit. It refreshes every two seconds.

`v` lists every posting skipped for fit and every one parked because the models disagree, the ones that need you first,
with the quoted deal-breaker and where it stands (`models disagree: your call`, `waiting for a 2nd opinion`,
`veto confirmed`, `vetoed by one model`, `low fit score`). `a` / `x` copy the `fit_review.py approve|reject <job>`
command for the selected row. A disagreement also appears in the "Needs you" panel on the main screen.

Other ways to run it: `tui.bat --demo` shows made-up data (handy to see what it looks like before the daemon has run),
`tui.bat --once` prints one text snapshot and exits (needs only `rich`, so `python -m tui --once` works in the main
environment too), and `tui.bat --selftest` drives the dashboard headlessly and prints PASS/FAIL.

If colours are missing, your shell has `NO_COLOR` set; unset it. If the dashboard says "daemon stopped" while you
know it runs, it may be running as another user or in WSL (the process check only sees this Windows session).

### The web interface: answer and decide in your browser

`gui.bat` (or `python -m gui --open`) serves a page at http://127.0.0.1:8765/ and opens it. `setup.bat -All -Background` starts
it with the other services, `setup.bat -Gui` opens it (starting it if needed), `-StopAll` stops it, and the desk opens it in your
browser at login unless you pass `-NoGui`. It reads the same files the daemon writes and changes only what you press. A banner under the
header shows the same two warnings as the terminal dashboard (config edited since the daemon started; a model that is not answering).

| Tab | What it is for |
|---|---|
| **Needs you** | **Messages to recruiters** (when outreach is on): the drafted note, editable; *Send this* approves it for the daemon, *Don't send* turns it down. **Questions the forms asked**: type an answer (or pick one of the form's options) and save: it is kept for every future form that asks the same, and the jobs that were waiting on it are tried again. A draft from your resumes and notes is already in the box with the lines it rests on and whether a second model confirmed it; an answer that names the company is saved for that company only. "Skip these jobs" ends them for good instead. **Fit models disagree**: *Apply anyway* queues the posting and no model can veto it; *Skip for good* ends it. **Sites on probation**: the filled-in forms (click a picture to see it whole, with the answers given and the questions left blank); *Trust* applies to the jobs held back and every later one at that kind of site. **Apply yourself** / **Check by hand** / **Other parked jobs**: open the posting, then say *I applied*, *try again* or *skip* |
| **Not confirmed** | Applications that were sent without a confirmation page (the bot never retries these on its own, so nothing is applied twice). Check, then say it went through, try again, or skip |
| **Failed** | The bot could not finish them; try again now or give up |
| **Saved answers** | Everything the bot may say, editable; add one before a form asks, or forget a wrong one |
| **Sites** | Trust or put back on probation |
| **Activity** | Latest outcomes, what is being applied to right now, the daemon log |

*I applied* records the posting as submitted by you; *try again* forgets the attempt so the next cycle queues it (only if the
posting is still listed), and the page asks first when that could apply twice; *skip* is final. None of the buttons submits an
application or contacts anyone: they record your decision and the daemon acts on it in its next cycle.

The page is meant for you alone. It listens on `127.0.0.1` (this computer) only; every request needs a random token that is
built into the page when it is served, a request from another website or another host name is refused, and postings are shown
as plain text, never as markup. If the port is taken, `python -m gui --port 9000`; `gui.bat --demo` shows it on made-up data.

### Your source of truth: resumes that answer for you

The bot answers only from what you state, never from imagination. Your resumes are the best statement of your experience you
already have, so it reads them: the folder `paths.source_dir` (`me/`, never committed) holds your resume versions and any notes
about your work, and the years a form asks for are **computed from the dates written next to each job**.

```powershell
python source.py sync      # copy your resume versions in from the resume-template folder (source.sync_from)
python source.py show      # what the bot now believes: years of work, years per technology, and why for each
python source.py check     # do your versions agree with each other, and with the "N+ years" they claim?
```

```
me/resumes/      resume-backend.md, resume-frontend.md, resume-base.html, resume-old.docx, resume-other.pdf ...   (what `sync` copies)
me/experience/   notes in your own words (.md); a heading with a date range ("## Acme, Backend (Mar 2019 - Present)") counts like a job
me/derived/      experience.yaml, written by the program: every number with where it came from. Do not edit it.
```

**Word and PDF files are read too.** A `.docx` is unpacked with the standard library; a `.pdf` needs `pypdf` (in `requirements.txt`; `python -m pip install pypdf`). Neither format
has Markdown's headings, so the reader restores only two things: a line that is nothing but a section name ("Experience", "WORK HISTORY", "Skills:") becomes a heading, and
a leading bullet glyph becomes a dash; Word's own heading and list styles are used too. Because of that, Markdown stays the safer source when you have both, and a PDF or Word file
that sits beside a text version with the same name (`resume-base.pdf` beside `resume-base.md`) is that version's printout and is **not read a second time** (so no job is counted twice).
A file with almost no text (a scan), whose fonts come out as symbols, that is password-protected, or a PDF when `pypdf` is missing is listed by `python source.py check` with the reason;
nothing is guessed from it. The old binary `.doc` format is not read: save it as `.docx`. Reading a PDF can split a job's title and its dates onto different lines; where a company
cannot be told, the employer counts stay unclaimed rather than guessed (`source.py check` says so).

How a number is worked out, in order:

1. **Named in a dated job**: Django appears in the bullets of a job from Mar 2019 to Dec 2022, so Django is 3.8 years. Overlapping jobs
   count once.
2. **Implied by a framework**: Laravel or Blade implies PHP, Vue / React / TypeScript imply JavaScript, Django implies Python.
   (Only technologies your resumes themselves list or put in bold are looked for, so the word "express" in a sentence proves nothing.)
3. **Dated projects only**: counted for their dates, never more than your job years.
4. **Listed in your skills but no dated job names it** (`source.experience.undated_skills`): counted as your career length. This is a
   statement your resumes do not date, so it is the one to look at: `python source.py check` lists them, and
   `undated_skills: off` makes those questions park again.
5. **Not shown anywhere in your resumes**: no claim at all. "Years of Kubernetes experience" parks; it is never answered with
   your career total (the total is offered only for questions that name nothing specific).

What you write in `facts.yaml` always wins, so to correct one number set it there (`experience: {years_by_skill: {Python: 3}}`).
A computed value is rounded as a person would (4.2 -> 4, 0.9 -> 1) and is recorded on the application as source `derived` with its
evidence; a value you stated is used exactly as written. `source.experience.count: jobs_and_projects` makes your projects count as
work too. If two resume versions give different dates for the same job, the shorter is used and `check` reports it.

**Education and companies** are worked out the same way, from the Education section and the job dates of every version:

| Fact (under `education:` / `experience:`) | Where it comes from |
|---|---|
| `highest_degree`, `school`, `field_of_study` | the highest degree whose dates are over (a master's marked "Present" or ending next year is not counted) |
| `gpa`, `gpa_scale` (and `gpa_degree`) | the GPA written next to that degree; none is claimed for a degree that states no GPA |
| `first_degree_graduated`, `first_degree_year` | when your first bachelor's degree ended (only a year written: December is assumed, and the report says so) |
| `companies_last_10_years`, `companies_since_first_degree`, `companies_since_first_degree_last_10_years` | different employers among the dated jobs that overlap that stretch; a job with no company name stops the count instead of guessing |

This answers "highest level of education", "GPA" (never a high-school or master's GPA, and never on another scale than the one written), "how many companies have you worked for in the past ten years / since you graduated" and "confirm your first degree completed in 2025 or 2026" (a plain yes or no from the year it ended). If two versions give a different field of study, GPA or end month, the value is left out and `python source.py check` names both versions; state the right one in `facts.yaml` (`education: {field_of_study: ...}`).

It refreshes by itself when a resume changes or the month turns ("Present" moves). And every run it re-checks the **parked
questions**: any that these facts can now answer are resolved and the jobs that were only waiting on them are queued again, so
fixing a resume or a fact un-parks the backlog without you running anything.

### Your standing instructions: how the bot writes and chooses

Put a short Markdown file at `me/agent-instructions.md` (copy `examples/agent-instructions.example.txt`) and every model that writes an answer, a recruiter note or picks a button on an unfamiliar page reads it first. Use it for style and preferences: "plain first person, under 60 words", "never use the word passionate", "prefer the company's own site when two buttons both fit". Optional `## answers`, `## essays`, `## outreach` and `## agent` sections apply to one task only; text above the first heading applies to all of them.

It steers wording and choices, never facts. The checks that refuse an invented number, link, employer or degree are code that runs after the model answers, and the model that double-checks a draft does not see this file. The text is cut after about 1500 characters (a small model has a small window), is re-read at the start of every cycle (no restart needed) and is switched off with `instructions: {enabled: false}`.

### Finding the right lines of your resumes (BM25 and meaning)

When a question is not on your fact sheet the bot looks for the lines of your resumes and notes it is about. It ranks them two ways and merges the lists: **BM25** (the distinctive words a line shares with the question: "PostgreSQL" finds PostgreSQL) and **meaning**, using a small local embedding model, so "have you managed other developers?" finds "Mentored four junior engineers" although they share no word.

    ollama pull nomic-embed-text

That is a 274 MB download, small enough to sit beside your other models. It is on by default (`retrieval: {mode: hybrid}`); `mode: keyword` turns it off. If the model is not pulled or Ollama is busy, search stays on BM25, prints one line saying so and tries again after five minutes. The vectors are kept in `.scratch/embeddings.json` (rebuilt when you change the model; only new or changed lines are embedded). A line that matches only by meaning must reach `min_similarity` (0.55), so an unrelated question still finds nothing and parks instead of being shown "whatever is nearest".

If the search finds nothing, or the model finds nothing to answer from the lines it was shown, the model may write a better search query (a handful of resume-style words, never an answer) and the search runs again: `answers: {query_rewrites: 1}` (0 turns it off, 2 is the most). A second search that returns the lines already tried is not drafted from again, and a draft that failed a check is never retried.

To see whether it works on YOUR resumes, run `python rag_eval.py`. It builds a test set from your own history (the answers you saved or approved and the drafts waiting in `answers.py pending`; the right line for each is the one holding its quotes or most of its words), runs the real search on every question and prints, for keyword-only and for hybrid search, how often the right line came first, in the top three and in the top `answers.evidence_passages`, how often nothing was found, and how many questions hybrid rescued or lost. `--misses` lists the questions whose line was not found; `--draft` also runs the full draft-and-check on a few of them with your models and reports whether the draft was verified and cited the right line. It reads `state.db` and `me/` and writes nothing. Approve a few drafts first: with no history there is nothing to measure.

Search only chooses which of your own lines the model sees. The quotes must still appear word for word in them, no number or link may be invented, and a second call confirms the draft, so a bad ranking can cost an answer but cannot create a false one.

### Skills: procedures for pages the agent does not recognise

When the agent reaches a page with several buttons and no obvious next step, it asks the model to choose one. If the page matches a **skill**, that skill's short procedure is added to the question. Five ship in `skills/`: a company landing page full of unrelated buttons, "apply on the company site", an assessment or video interview (the right answer is to stop and leave it to you), an account wall (it never creates an account) and the review-and-consent steps.

Add your own as `me/skills/<name>/SKILL.md`: a header with `name`, a one-line `description` and `when` (a list of case-insensitive regular expressions that are compared with the page's title, text and button labels), then the steps in plain words. A skill of yours with the same name replaces the built-in one. They are re-read every cycle; `agent: {skills: false}` turns them off, and every step's trace (`applications/<job>/…/steps.jsonl`) records which skill, if any, was loaded.

A skill only helps the model pick better. The model still answers with a number from the menu the code built, so a skill cannot add a button, press Submit, create an account or leave the sites the agent may visit, and text on a page can never write or load a skill.

### What is waiting for you, and the desk at login

```powershell
python pending.py              # print it once
python pending.py --watch 60   # redraw every minute
```

One screen of everything only you can do, each with the command or link to deal with it: questions the forms asked, jobs where
the fit models disagree, postings that send you to the company's own site ("apply for yourself", with the link), runs that were
cut off ("check by hand"), and sites on probation. Below it, what the machine is waiting on (second opinions, applications
sent but never confirmed). It is read-only and uses the same data as the dashboard.

`setup.bat -Desk` opens the **desk**: one Windows Terminal window with the live dashboard on the left, this list on the top
right (refreshed every minute) and the daemon on the bottom right. That last pane starts the services if they are not
running and then follows `daemon.log`. Closing the window does not stop anything.

Two web pages open in your default browser as soon as they answer: the web interface for what needs you
(http://127.0.0.1:8765/, up in seconds) and the Langflow web UI (http://localhost:7860, a minute or two to start; its page opens
by itself when it is ready). The REST API on port 8000 has no screen, so nothing opens for it. `-NoGui` leaves the browser out;
`-DaemonOnly` leaves out the web interface and Langflow, and with them the browser.

`setup.bat -EnableDesk` does this at every Windows login, so the first thing you see after logging in is what is pending and
the project running. Things to know:

* It replaces the old hidden login entry (`-EnableAutoStart`), because two entries would race. `-DisableDesk` removes the desk
  entry; `-EnableAutoStart` brings the old one back. Nothing else in your Startup folder is touched.
* The daemon pane **waits for Ollama** (up to 10 minutes) before it starts the daemon. The daemon checks the models only once,
  at start; one that starts before Ollama is ready runs the whole session without its extra models. If Ollama never answers
  it starts anyway and says so.
* After a quick restart the previous daemon's lock can still look fresh for two minutes and a new daemon refuses to start under
  it; the pane retries for a few minutes.
* "Boot" here means logging in: Windows has no desktop to show terminals on before that.
* Without Windows Terminal (`wt.exe`) it opens three ordinary windows instead.

## 10. Tuning for your hardware

**Give the model a bigger context window.** Ollama serves a small window by default (2048 tokens on the machine this was
built on), and the daemon prints the real figure at startup (`The model server's context window is only N tokens`;
prompts are then sized to the smaller of that and `llm.context_tokens`). Do not read it from `ollama ps`: its CONTEXT
column shows what the *loaded instance* was started with, which can come from a request option rather than the server
default. If you have the VRAM (a 7B model at 8k context adds only about 0.5 GB), raise both:

```powershell
setx OLLAMA_CONTEXT_LENGTH 8192
```

then restart Ollama, and in `config.yaml` set `llm.context_tokens: 8192`. At startup the daemon measures the
server's real window and sizes prompts to the smaller of the two numbers.

**Smaller machines.** Pick a smaller model in `llm.model` (for example a 3B instruct model) and `ollama pull` it.
Quality drops, and the guards stay the same: the model can only choose from vetted options and every answer must
be grounded in `facts.yaml`. You can also lower `agent.consensus` to `1` (fewer model calls on ambiguous pages;
less safe) or set `fit.enabled: false` to skip the fit check.

**No model at all.** Features that need it degrade rather than guess: with `fit.on_llm_error: skip` a job whose fit
cannot be checked is not applied to and is tried again on a later cycle (with `allow` it is applied to unchecked, which
is only sensible if you run without a model on purpose), the agent stops on ambiguous pages, and questions it cannot
answer from the facts park the job.

**Bigger machines.** A larger model improves the fit check; avoid models too big for your VRAM, because spilling
into system RAM slows each call dramatically.

## 11. Files it creates

| Path | Contents | Keep private? |
|---|---|---|
| `state.db` (+ `-wal`, `-shm`) | All state: jobs, applications, attempts, events, saved answers, fit scores, site trust | Yes |
| `applications/<job>/` | Screenshots, answers, fit assessment, agent traces | Yes |
| `daemon.log` | Log of every cycle | Yes |
| `.browser_profile/` | The bot's browser profile **with logged-in sessions** | **Yes, never share or commit** |
| `.api_token` | REST API bearer token | Yes |
| `.daemon.pid`, `.api.pid`, `.langflow.pid`, `.gui.pid` | Process ids for the launcher | No |
| `status.json` | What the running daemon tells the dashboards: process id, config fingerprints, stopped models (removed when it exits cleanly) | No |
| `profile.json`, `facts.yaml`, `config.local.yaml` | Your personal data and settings | Yes |
| `me/` | Your resume versions and notes (`resumes/`, `experience/`) and what is computed from them (`derived/`) | **Yes** |
| `.venv-tui/` | The terminal dashboard's own small environment, created by `tui.bat` | No |

If you put the project under version control, ignore all of the above.

To start completely fresh, stop the daemon and delete `state.db*`. This also forgets what was already applied to,
so the bot could apply to the same postings again. Upgrades migrate `state.db` in place automatically; stop the
daemon first.

## 12. Testing

```powershell
python -m pytest tests -q
python run_tests.py
```

The suite has 505 tests under pytest and takes about five minutes. It includes real-browser tests against a fake application server. `run_tests.py` is a
dependency-free runner of the main suites (it does not need pytest).
Tests that need a Playwright browser are skipped if none is installed. The suite is built around local fake
servers and stubbed models, so it does not need Ollama or an internet connection.

## 13. Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| `[Daemon] LLM WARNING` at startup | Ollama is not running or the model is missing. Start Ollama, run `ollama pull qwen2.5:7b`, check `llm.endpoint` and `llm.model` |
| "The model server's context window is only 2048 tokens" | Informational. Raise `OLLAMA_CONTEXT_LENGTH` and `llm.context_tokens` ([section 10](#10-tuning-for-your-hardware)) |
| `profile_gen.py` fails with "Resume markdown source not found" | There is no résumé folder in the expected layout. Set `AUTO_APPLIER_RESUME_DIR` to yours, or write `profile.json` by hand ([section 3.1](#31-profilejson-who-you-are-and-what-you-want)) |
| `PyYAML is required to read config.yaml` | `python -m pip install pyyaml` |
| Nothing is ever submitted | Probation is working as designed: run `python sites.py list`, review, then `python sites.py approve <site>`. Also check that no `dry_run` is set and the daily cap is not full |
| "Daily application limit reached" | You set a daily cap and it is full (the start of each stage 3 run prints which one applies and where it came from). There is no daily cap by default: set `stage3.rate_limit.global_per_day: 0` AND `max_applications_per_day: 0` (or delete that line) in `profile.json`, because the profile's number wins over the config |
| Jobs piling up as `needs_review` | `python answers.py pending`, answer or add the facts, then `--requeue` |
| "Another daemon instance is actively running" | A daemon is already running (`setup.bat -Status`). If it is not, the lock is stale: `setup.bat -StopAll` |
| LinkedIn / Handshake return nothing | Session expired. Run `python daemon.py --login <url>` again |
| "signed out of LinkedIn" | The bot's browser lost its LinkedIn session (it was sent to the sign-in wall, or the posting showed "Join now"). Run `python daemon.py --login https://www.linkedin.com/login`; after three walls in a row the rest of LinkedIn waits for the next cycle and no job pays an attempt for it |
| `[Auth] Signed out of ...` after a cycle | Sites that kept showing a sign-in page. With `stage3.auth_recovery.sync_cookies: true` your Firefox sign-ins were copied into the bot's browser and the next cycle checks again; otherwise sign in with the command it prints |
| A job skipped with `account_required` / `email_code_required` | The site wants a new account with a password, or a code sent to your mailbox. The bot never does either: apply by hand, or decide it in the web interface |
| `[Probation] '<site>' ... back on probation` | A site that had earned trust failed `agent.probation.demote_after_failures` applications in a row; it is filled in for review again until it proves itself or you run `python sites.py approve <site>` |
| A site is always `unsupported` / parked | Open `applications/<job>/trace/` and read the last step and screenshot. Usually a CAPTCHA, a login wall, a button the agent will not press, or a site that redirects elsewhere (add trusted hosts to `agent.allowed_domains`) |
| An application shows `unconfirmed` | Submit was clicked but no confirmation appeared. LinkedIn and Handshake postings are looked at again by the bot (`python reverify.py status` says when); for any other site check by hand. The bot will not send it again |
| Firefox profile locked | Close any Firefox using `.browser_profile`; the launcher normally clears stale locks |
| A dashboard says "config edited since the daemon started" | You changed `config.yaml` or `config.local.yaml` after the daemon loaded it, so it still runs the old settings. Restart: `setup.bat -StopAll`, then `setup.bat -All -Background` |
| A dashboard says a model "is not answering" | That model failed twice in a row (Ollama restarting, out of memory, swapped out). It is asked again after the cool-down shown, and its jobs use the main model meanwhile. If it keeps happening, check `ollama ps` and the memory the model needs |
| `setup.bat -All` opened three ordinary windows instead of one | Windows Terminal (`wt.exe`) is not installed; the desk falls back to plain windows. Use `setup.bat -All -Background` if you want nothing opened |
| The wrong resume version was attached, or always the default | The title decides: "Full Stack", a tie, or a kind with no `resume-<kind>.pdf` keeps the default on purpose. The daemon log line `[Stage 3] Resume for this job:` appears only when a non-default version was used. `stage3.resume_per_job: false` turns it off |

Logs: `daemon.log` (or `setup.bat -Logs`). Database events: `select * from events order by id desc limit 20;`
in `state.db`.
