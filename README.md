# automated_job_application

A Claude-Code-driven LinkedIn auto-apply pipeline: it searches for roles matching your
criteria, fills out applications from your own answer bank (never inventing facts), and
records every outcome — so you get real market-response data instead of a manual slog.

> **Status:** a private project shared with a small circle of friends, non-commercial, not a
> product. It automates actions on your own LinkedIn account, which LinkedIn's User Agreement
> (§8.2) does not permit — use is at your own risk, and daily volumes are capped low on purpose.

## Setup

**Prerequisites (one-liner):** macOS, [Claude Code](https://claude.com/claude-code) installed
and logged in, Python 3.9 or newer, the `sqlite3` CLI, Node.js (for `npx`), and Google Chrome. Check them
all at once with:

```bash
bash setup/setup.sh --check
```

**Onboarding:** start the app (double-click `JobApply.command`, or open the JobApply desktop
app). It asks two things at the door — whether you have Chrome and an AI assistant installed
(it checks itself; if not, it links to the official download) and whether to add your CV now
— then opens on Home, which lists what's set up and what's missing, each with a link: connect
an AI → your info (name, email and a salary number are the only required fields, plus what to
apply for) → CV → the files a run prepares → sign in to LinkedIn once.

**Developer path:** open Claude Code in this folder and ask it to set up / onboard (or run
`/onboard`). The `onboard` skill drives the whole process conversationally — it interviews
you, then does the mechanical work itself:

- your identity, contact routing, work authorization, and compensation numbers (the
  compensation *floor* is never typed anywhere — only a target/range you approve is)
- a long-form background interview that becomes `claude_applicator/qa_bank.md`, the grounded
  fact/story bank the writer tool draws from for custom questions and cover letters (it can
  only use what's in that file — nothing is ever invented)
- your search strategy: which roles, which locations, which CV for which title
- writes `claude_applicator/profile.yaml` and renders the live engine docs from it
- builds your first role-tailored CV via the `cv-builder` skill
- bootstraps the database and output folder (`setup/setup.sh --init`)
- generates your daily-run launchd schedule (`setup/setup.sh --schedule HH:MM`) — you review
  and install it yourself; onboarding never runs `launchctl` for you
- walks you through connecting LinkedIn (you sign in by hand, once, in a dedicated Chrome
  window — the pipeline never sees or stores your credentials) and, optionally, Gmail
- ends with a live validation round in **prepare mode**, so you can review a real prepared
  application before anything is ever actually submitted

**Prepare → live graduation.** Every fresh install starts in `MODE: prepare`
(`claude_applicator/run_config.txt`): the agent fills out and walks every application to the
final Submit screen, then stops for you to review and send it by hand. Nothing is ever
auto-submitted until you flip `MODE:` to `live` yourself, once you trust what the pipeline is
producing on your own profile and search queries.

**Manual / advanced use.** `setup/setup.sh` also works stand-alone, subcommand style, if you'd
rather drive the mechanics yourself instead of going through the `onboard` skill:

| Command | What it does |
|---|---|
| `bash setup/setup.sh --check` | Verify prerequisites (safe, read-only). |
| `bash setup/setup.sh --init` | Create `claude_applicator/output/`, bootstrap `applications.db` from `schema.sql` (only if it doesn't already exist), render engine docs/config from `profile.yaml`. |
| `bash setup/setup.sh --schedule HH:MM` | Render the launchd plists for a daily run at the given time into `setup/generated/` and print the install commands (never installs or loads them itself). |
| `python3 setup/render_templates.py` | Re-render the engine docs (`CLAUDE.md`, `WRITER.md`, `MAIL_AGENT.md`, cv-builder's `SKILL.md`) and generated config from `claude_applicator/profile.yaml` — run this again any time you edit `profile.yaml` by hand. |

See `claude_applicator/profile.template.yaml` for the full field-by-field schema (or
`setup/test_profile.yaml` for a fully-filled fictional example), and `claude_applicator/RUN.md`
for day-to-day operating commands once you're up and running.

## Several people, one Mac (2026-11-25)

The app opens on a login page. Pick your name and enter your password, or "New here?
Create a user". Everything you then see — profile, CVs, answers, applications, AI keys,
schedule — is yours alone: it lives in `~/JobApply/users/<name>/`, outside the program.
The first person to create a user on a Mac that already has a setup from the version
before logins can bring it over with one checkbox.

The daily schedule is per person: install it from the Schedule page while logged in.
The password separates people who share this Mac; it does not encrypt files.

For development and tests: starting the server with `JOBAPPLY_DATA` set skips the
login page and runs the old single-user way against that folder.

## The app's pages (2026-12-11)

| Page | What you do there |
|---|---|
| Home | See if everything is ready (AI, your data, LinkedIn), keep the Mac awake for the daily run; a system check runs once a day |
| Profile | CVs (your saved CVs, the default one; click a CV to see its PDF next to the list; rename with the pencil; **create a CV** in a form with a live preview, or **update** an uploaded CV (your AI reads it into the form), **ask the AI to change something** (you accept each change), and save it as a PDF; the AI's time shows on each step — see `docs/CV_BUILDER.md`) · About you (the facts forms ask for; "Fill from my CV") · Background (your stories → the answer bank the writer uses) |
| Connections | LinkedIn; the one AI (provider, model, key or login, tested automatically); AI usage by day / week / month |
| Application Dashboard | Your applications with filters (date, status, company, prepared/submitted) · Don't apply to (companies, title words) |
| Schedule | Turn the daily run on, its time, how many per run, Prepare or Live; set up Gmail; test the writer |

When something fails the page says what happened in one plain sentence and what to do; the
technical text is under "Details" if someone needs it.

## Which AI the app uses (updated 2026-12-10)

One AI per user does everything: applications, the Gmail mail agent, the writer (answers and
cover letters), "Fill from my CV" and the answer bank. Pick it on **Connections → Intelligence**:
choose a provider, connect it, pick a model. Each provider shows its own status; the blue one is
the AI in use. Connecting or changing anything runs one short real test automatically.

| Provider | Connect with | Recommended model (the list offers a few more) |
|---|---|---|
| Z.ai | an API key (international or China account — the app finds which) | `glm-5.3-flash` |
| Claude | your Claude account login (Claude CLI) **or** an Anthropic API key | `claude-haiku-5-5` |
| Codex (OpenAI) | an OpenAI API key | `gpt-5.4-mini` |
| OpenRouter | an OpenRouter key | free text, e.g. `z-ai/glm-5.3-flash` |

Everything except the Claude account login runs through pi, a small program that runs the AI:
install it once with `curl -fsSL https://pi.dev/install.sh | sh` if the page says it is missing.
A run uses only what you connected in the app — the worker starts with an empty pi of its own
(none of the pi setup of the person at the keyboard) and records in the database which AI and
model ran each application. AI usage (tokens, cost, by provider and by part) is on Connections.

The AI CV builder is hidden until the CV creator (todo CV-001) replaces it.

## Logs and window size

- **Logs (LOG-001):** everything you do in the app is logged per user in
  `~/JobApply/users/<you>/data/logs/app-YYYY-MM-DD.ndjson`: pages, actions, failures with their
  reason, crashes, and each AI job's time and speed (keys and form contents never). The window's
  own log is `~/JobApply/logs/tower-YYYY-MM-DD.log`. Both keep 7 days, then move into `archive/`.
  Read them with `app/.venv/bin/python3 app/tools/show_log.py --user <you> [--errors] [--days N]`.
- **Any window size (RESP-001):** pages rearrange from the smallest window (960 px, the sidebar
  becomes icons) to a big screen (cards side by side). Developers check it with
  `app/tools/layout_check.py` (see `DESIGN.md` → Layout).

## How the job AI uses the browser

The AI acts on LinkedIn only through the browser tool — clicks, typing and choices — never through
scripts inside the page (scripts may only read). Its tab is brought to front when it starts, and if
two clicks in a row fail the round stops and says so ("The browser could not click on the page twice
in a row — the round stopped."). Before each round the app refreshes your saved program from the
latest version, so improvements reach every user without pressing Save.

## What keeps a live round safe (2026-12-13)

- **Only your switched-on searches run.** Each search in your profile can be switched off
  (`enabled: false`), capped (`max_pages`), and has a language (`lang`); the round skips switched-off
  ones and says so. Saving the Profile page keeps these settings.
- **"Applications per run" limits the whole round**, not each AI launch. "Applications per day"
  is a rolling 24 hours across all rounds.
- **Job languages:** a job is skipped when its post or a required language is not on your list
  (Profile → Job languages: English, German, Spanish). A checker decides, not the AI's guess; the
  guard refuses to start an application without the checker's stamp.
- **No accounts:** the AI never signs up or uses "Continue with Google/LinkedIn…" on other sites; it
  skips such jobs.
- **Your CV from the profile is always uploaded** — never an older resume LinkedIn has saved.
- **Every application is recorded through one small tool**, `claude_applicator/record.py`:
  `pending` right before Submit, `applied` after the confirmation, `prepared` in prepare mode. It
  checks duplicates, the blocklist, reapply waits, active interviews, silent companies and the
  language stamp first; the AI cannot write the database any other way. After every round,
  `reconcile_pending.py` settles a record left pending by a crash. Check the tool any time with
  `python3 claude_applicator/record_check.py` (throwaway database, cleans up after itself).
- **The AI provider not answering** (rate limit, overload, network): the round waits 1, 2, then
  4 minutes and retries, saying why; after 3 retries it stops with the reason.
- **After you change your CV**, the CVs tab offers to align your profile and answers with it; the
  AI proposes each change and you accept or skip it row by row.
