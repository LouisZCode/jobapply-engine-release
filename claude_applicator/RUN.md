# RUN.md — quick commands

Run from the app directory:

```bash
cd ~/GitHub/automated_job_application/claude_applicator
```

| Command | What it does |
|---------|--------------|
| `./watch.sh` | Live run with the two-panel dashboard. |
| `./watch.sh prepare` | Dry-run — fills everything, stops at Submit. |
| `./watch.sh attach` | Dashboard on an already-running run (e.g. the 05:01 scheduled one). Ctrl-C closes the view, not the run. |
| `pkill -f "claude -p Run the LinkedIn auto-apply routine"` | **Stop a running run.** Needed after `attach` — Ctrl-C there only closes the dashboard, the run keeps going. This pattern hits only the apply agent (never your interactive `claude` session); the wrapper, `caffeinate`, and MCP servers wind down with it, Chrome stays up. |
| `tail -f "$(ls -t output/scheduled_*.log \| head -1)"` | Follow the latest scheduled run's wrapper log. |
| `tail -f output/live.log` | **Live feed** (`<data root>/output/live.log`): during a round, one readable line per step — wrapper lines, every worker step of every query/attempt (both trace dialects), the agent's run-log markers, a "still working" line every 30 s. Follows the newest round. |
| `cat output/live_<ts>.log` | A finished round's full live feed (one log per round). |
| `cat output/observed_<ts>.log` | Read a finished run's reasoning + actions as flat text. |
| `./db_report.sh` | Print the DB summary + refresh `applications_report.txt`. |
| `./reconcile_pending.py --db "$JOBAPPLY_DATA/applications.db" --run-log "$(ls -t output/run_*.log | head -1)"` | Dry-run check for leftover `pending` rows (add `--apply` to settle them — normally the wrappers do this after every round). |
| `./db_to_csv.sh` | Export the DB to `applications.csv` and open it in Numbers/Excel. |
| `python3 claude_applicator/record_check.py` | Check the record tool: runs `record.py` through all its steps (pending / applied / prepared, duplicates, language stamp, blocklist, the daily limit) on a throwaway temp database, then deletes exactly what it added. |
| `cat output/run_<ts>.log` | Read a run's own applied/skipped summary. |
| — | **A round stops itself after 3 hours** (CAP-001 b). `ROUND_MAX_MINUTES: 180` in your `run_config.txt` sets the limit (a missing line, `0` or a non-number means 180; a single-link apply has `APPLY_ONE_MAX_MINUTES: 30`). Test knobs: `JOBAPPLY_ROUND_MAX_SECONDS`, `JOBAPPLY_APPLY_ONE_MAX_SECONDS` (win over the file), `JOBAPPLY_KILL_GRACE_SECONDS` (wait between the polite and the hard stop, default 5). At the limit the log says `[3] time limit reached (180 min) — stopping the AI and ending the round`; the AI and everything it started are stopped (Chrome is never touched), pending rows are reconciled, the health line reads `stopped after 3 hours — N applications sent` and the round exits 71. |
| — | Stop codes of a round / apply (health `last_rc`; the process itself returns only 71 and the early ones): 1 query plan or Chrome failed · 64 launch refused · 65 AI unreachable · 66 program refresh failed · 67 browser self-test failed · 68 browser stop · 69 AI provider did not answer · 70 CV missing (a separate change) · 71 time limit reached. |
| — | In a wrapper log, `[render] refreshed the program (template newer / profile newer / missing)` (RENDER-001, 2026-12-13) means the round re-rendered your program from the current template/profile before starting. `[render] FAILED: Your saved program could not be refreshed — open Profile and press Save, then try again.` means the round stopped before any worker (rc 66): open Profile, press Save, run again. |
| — | In a wrapper log, `[uploads] 1 CV ready in output/uploads` (CVUPLOAD-001, 2026-12-14) means the round copied the CV(s) your profile names into `<data root>/output/uploads` — the only folder the browser tool uploads from. `[uploads] STOPPED: …` names the profile setting that points to a missing or unusable CV; the round stopped before any worker (rc 70, health note `stopped: your CV is not ready — …`): put the CV back (or choose it again in Profile), run again. Check by hand: `JOBAPPLY_DATA=<your data folder> python3 prepare_uploads.py` (copies only into `output/uploads`). |

| — | `MAIL_STEPS: on` / `MAIL_STEPS: off` in `run_config.txt` (MAILRUN-001) switches the round's two mail steps (the mail check before and after applying). Shipped and default: `off`. Off, the wrapper log shows `[0] mail check skipped (switched off in the settings)` and `[4] mail check skipped (switched off in the settings)`, and the 09:00 health check does not alert about mail. Keep it off until the mail test is done. |
