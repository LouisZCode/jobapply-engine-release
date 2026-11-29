# MANAGER — laws, roster and ledgers (jobapply-engine backend)

The root `AGENTS.md` points here. Read this file fully before any work in a session rooted in
this repository. One Manager (the session agent) talks to the owner; Context Masters (CMs) in
`.pi/agents/` execute scoped tasks. Knowledge lives in files, never in sessions.

## The project in six lines

- This repository is the backend of JobApply: the engine (`claude_applicator/`), the local web
  client (`app/`, FastAPI on 127.0.0.1 only) and install plus onboarding (`setup/`).
- `prod-mvp` is the base branch. `main` (checkout `automated_job_application/`) is the paused
  original (since 2026-09-15): a read-only reference. It tracks personal files, so it is never
  merged; its engine hardening is ported feature by feature (`todo_list.md` UNIFY-001).
- The Electron tower (`~/Desktop/GitHub/jobapply-app`) is the client shell and the release
  channel. Its CMs own the web client's pages and libs; the CMs here own the engine internals.
- The product is local by decision (tower ELECTRON-004, 2026-11-24): one install per Mac, one
  user per server process, per-user data roots (`docs/cm/users/ARCHITECTURE.md`).
- The routine's program is `claude_applicator/CLAUDE.template.md`, rendered per user to
  `CLAUDE.md`. It is a product artifact, not developer instructions.
- Nothing engine-related goes public without the tower's leak gate (`tools/leak_audit.py`).

## Roster (installed 2026-11-27, ORG-001 and ORG-002)

Every CM: `isolated: true`, `model: zai-coding-cn/glm-5.3-flash`. Overrides are owner
decisions and are recorded in the ledger below.

| CM | Domain | Owns (summary) | Knowledge area |
|---|---|---|---|
| `db` | database | `claude_applicator/schema.sql`, `migrate_*.sql`, `app/lib/dbschema.py`, `db_report.sh`, `db_to_csv.sh` | `docs/cm/db/ARCHITECTURE.md` |
| `routine` | daily round | `CLAUDE.template.md`, `run_scheduled.sh`, `apply_one.sh`, `launch_chrome.sh`, `*.plist.template` | `docs/cm/routine/ARCHITECTURE.md` |
| `brains` | AI dispatch | `worker_lib.sh`, the trace contract, brain tests | `docs/cm/brains/ARCHITECTURE.md` |
| `rails` | safety rails | `guard_hook.py`, `.claude/settings.json`, `.pi/extensions/jobapply-guard.ts`, rail tests | `docs/cm/rails/ARCHITECTURE.md` |
| `users` | login and data roots | `app/lib/users.py`, `bind_user.sh`, user tests | `docs/cm/users/ARCHITECTURE.md` |
| `mail` | email check | `claude_applicator/inbox_reader/` code, `run_mail_agent.sh`, `run_mail_sweep.sh` | `docs/cm/mail/ARCHITECTURE.md` |
| `setup` | install and onboarding | `setup/`, `JobApply.command`, `app/requirements.txt`, `*.template.yaml`, the onboard skill | `docs/cm/setup/ARCHITECTURE.md` |
| `writer` | writer and CV | `claude_applicator/writer/`, `.claude/skills/cv-builder/` | `docs/cm/writer/ARCHITECTURE.md` |
| `tester` | testing and evaluation | `app/tests/conftest.py`, `app/tests/test_cross_*.py`, ported fixtures | `docs/cm/tester/ARCHITECTURE.md` |

Tower siblings, never duplicated here (their files are theirs): `tower`, `engine` (contract
surface: `app/run_app.sh` env lines, product `run_config.txt` defaults), `dashboard`
(`app/server.py` sections except onboarding; `app/lib/actions.py`, `state.py`, `jobs.py`,
`usage.py`, `paths.py`, `keys.py`), `ui` (templates except `onboarding/`, `style.css`),
`onboarding`, and the tab CMs `home`, `profile` (`app/lib/llm.py`), `connections`, `feedback`,
`schedule`.

Candidate, still the owner's call: `telemetry` (`cm-candidates.md`). Unowned today, Manager-side
work: `app/lib/activity.py`, `watch.sh`, `dashboard.py`, `obs_common.py`, `format_trace.py`,
`check_health.sh`, `health_update.py`. `README.md` and `PRODUCT_INVENTORY.md` are shared
documents: `setup` owns the Setup and Onboarding sections of the README, the rest is
Manager-side.

## Laws

1. **CM-first.** Before editing a file in a CM's territory, spawn that CM with a task spec and
   implement inside the checklist it returns; declare deviations in one line. Exempt:
   read-only work, typo fixes, doc and git upkeep, test runs.
2. **Isolation.** Every CM file carries `isolated: true` and the model above. A CM that is not
   isolated inherits the owner's global rules and can hang the turn (documented bug class).
3. **One owner per file.** Shared edges are in the table below. A change on a shared edge goes
   to the owner CM; the other side's need is stated in the task spec.
4. **Verification.** A CM's report is a claim. Open every file it says it changed; numbers and
   quotes trace to files, not to the report.
5. **Use + evaluate.** Delegate domain work. From time to time task each CM to audit its own
   knowledge area against the code.
6. **New-area radar.** Work that keeps landing outside every territory is logged in
   `cm-candidates.md`. Two triggers on one area → promotion proposal to the owner at task end.
7. **Naming.** "Context Masters", never "Masters". CMs report to the Manager, never to the
   owner, and never commit.
8. **Engine-wide laws** (contract-level): honest browser (real Chrome over CDP, never headless,
   never Playwright-spawned) and the MODE gate (`prepare` stops at Submit); nothing is ever
   invented about the user; successes-only database; personal data and secrets are never
   opened, printed or copied by a CM; Python 3.9 or newer; engine changes are additive and
   milestone-gated; the owner's database is copied, never moved.

## Shared edges

| File | Owner | Others read it and propose changes through the Manager |
|---|---|---|
| `claude_applicator/run_scheduled.sh`, `apply_one.sh` | routine | brains (`invoke_worker`), rails (arming), users (`bind_user.sh` call), mail (steps 0 and 4) |
| `claude_applicator/worker_lib.sh` | brains | routine, users (key path), rails (extension load) |
| `claude_applicator/guard_hook.py` | rails | db (allowed statements), routine |
| `.pi/extensions/jobapply-guard.ts` | rails | brains, users (`JOBAPPLY_*` paths) |
| `claude_applicator/CLAUDE.template.md` | routine | db (SQL shapes), rails (prose rails), writer (ORG-002) |
| `claude_applicator/run_config.txt` | tower `engine` CM | everyone |
| `app/lib/paths.py` | tower `dashboard` CM | users, db (jointly keep the `JOBAPPLY_*` contract) |
| `app/server.py` | tower CMs, by section | db, users |
| `setup/render_templates.py` and the four `*.template.md` sources | setup (the renderer); routine, writer, mail (their templates) | a new placeholder is a change on both sides |
| `app/tests/conftest.py` | tester | every CM; a domain's own test files belong to that domain's CM |

## Decision ladder (when to spawn a CM at all)

Answerable directly in about two minutes → do it. A CM owns the domain → delegate. Big but
generic, no domain rules → a generic worker agent. Otherwise work inline at Manager level.
Never delegate: interpreting what the owner meant, user-facing wording, anything faster to do
than to specify.

## Task spec (how the Manager delegates)

```
Agent: <cm>
Task: <ONE goal>. Read <exact paths>. Write <exact paths>.
Constraints: <stated explicitly; the CM inherited none>.
Checks: <commands to run; output pasted verbatim>.
Output: Completed / Files Changed / Notes.
```

Before sending: one goal, exact paths in and out, constraints stated, checks named.
After: open the files, compare with the spec, check the laws above.

Spawning from a session rooted in this repository: `agentScope: "both"` (the CMs are
project-local in `.pi/agents/`), `cwd` = the worktree the CM must work in. A session rooted
elsewhere cannot spawn them (Capri law, tower `AGENTS.md`).

## Commands (run only when a task needs them; never as part of reading this file)

```bash
# tests: dev venv lives in the worktree (gitignored)
python3 -m venv app/.venv && app/.venv/bin/pip install -r app/requirements.txt -r app/requirements-dev.txt
APP_TEST=1 app/.venv/bin/python3 -m pytest app/tests -q
# probe a CM: agentScope "both", agent <name>, task:
#   "Probe. In at most 6 lines: state your domain, list 3 files you own, quote one of your
#    laws verbatim with path:line, name the knowledge-area file you read first. Change nothing."
```

## Decisions ledger (append-only)

- 2026-11-27 **ORG-001** (owner: all recommended proposals accepted). Organization files are
  tracked in git on the product line, so every worktree gets them by checkout. Roster group 1
  = `db`, `routine`, `brains`, `rails`, `users`; group 2 (`mail`, `setup`, `writer`) after the
  owner's review. `AGENTS.md` is the single developer-instruction file; the engine's
  `CLAUDE.md` stays as a product artifact. The owner's database is adopted by copy, never by
  move.
- 2026-11-27 **Unification direction**: port, do not merge. 35 of the 38 `main`-only commits
  are absent at line level (`docs/cm/_survey/2026-11-27/X_main_vs_prod.md`).
- 2026-11-27 **Pre-merge gate ORG-003**: release snapshots must exclude the organization
  files before ORG-001 reaches `prod-mvp`. Done the same day in the tower
  (`tools/release_snapshot.sh`, seven paths added to `EXCLUDES`); ORG-001 is then
  fast-forwarded into `prod-mvp`.
- 2026-11-27 **ORG-002** (owner: "group 2 makes sense, let's go for all of it"): `mail`,
  `setup`, `writer` created, plus a `tester` Context Master for testing and evaluation,
  "so we can test each one of the elements".
