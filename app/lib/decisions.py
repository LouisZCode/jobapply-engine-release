"""app/lib/decisions.py — read the decisions ledger (ANY-USER-001 C2), never write it.

<data root>/output/decisions/decisions.jsonl is append-only and written by the engine
(claude_applicator/cards.py). A broken line is skipped; the newest decision per job_id
wins. No AI and no network here. Never raises."""
import datetime
import json
import os

from . import paths

UTC_FMT = "%Y-%m-%d %H:%M:%S"
ALMOST_DAYS = 14
# Never a close call (the engine's cards.py NEVER_CLOSE); also hides marks of older rounds.
NOT_ALMOST = ("title_excluded", "location", "language", "blocklist", "cooldown", "ghost",
              "active_pipeline", "already_applied", "duplicate_posting", "closed")


def ledger_path():
    return os.path.join(paths.DATA_ROOT or paths.ENGINE_DIR, "output", "decisions",
                        "decisions.jsonl")


def latest():
    """{job_id: entry} — by `at`, and by file order within the same second."""
    out = {}
    try:
        with open(ledger_path(), encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    item = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(item, dict):
                    continue
                job_id = item.get("job_id")
                if not isinstance(job_id, str) or not job_id:
                    continue
                if job_id not in out or str(item.get("at") or "") >= str(out[job_id].get("at") or ""):
                    out[job_id] = item
    except OSError:
        return {}
    return out


def almost(taken_ids, hidden_ids, now=None):
    """The "almost matched" jobs, newest first: the newest word on the job is a skip
    marked close, not older than 14 days, no application row, not hidden. (A job that
    was matched later has that match as its newest word, so it drops out.) A wrong place or a
    title word the user excluded is no close call, whatever an older round marked."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    since = (now - datetime.timedelta(days=ALMOST_DAYS)).strftime(UTC_FMT)
    rows = []
    for job_id, item in latest().items():
        if (item.get("close") is not True or item.get("verdict") != "skip"
                or str(item.get("at") or "") < since
                or job_id in taken_ids or job_id in hidden_ids):
            continue
        if str(item.get("code") or "") in NOT_ALMOST:
            continue
        rows.append({key: str(item.get(key) or "")
                     for key in ("job_id", "at", "url", "title", "company", "location", "code")})
    rows.sort(key=lambda row: row["at"], reverse=True)
    return rows
