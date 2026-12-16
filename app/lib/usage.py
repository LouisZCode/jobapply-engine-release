"""app/lib/usage.py — token usage per period, stored in the user's applications.db.

Claude's subscription plans expose no headless "percent of my plan left" query (the CLI only
has the interactive /usage screen), so the app can't draw a real allowance bar. What IS
measurable, exactly, is how many tokens each run consumed: every AI worker run here leaves a
trace whose tail carries the session totals — input, output, cache-read and cache-creation
tokens, plus the API-equivalent cost — covering every turn, tool call, MCP call and
sub-agent in that run. The traces read are:
  - the app's own jobs  (app/jobs/*.ndjson — answer bank, CV read, CV build)
  - the engine's workers (claude_applicator/output/agent_*.ndjson — the daily apply runs;
    since 2026-12-03 (STREAM-001 Stage B2) these may be pi traces, counted too — see
    _pi_record below)
  - the mail agent       (claude_applicator/output/mail_agent_run_*.ndjson)

PAGES-001 step 3 (2026-12-10): every NEW trace record is synced into the user's
applications.db table `ai_usage` (created by lib/dbschema.ensure_usage_table) — one row
per run, keyed by the trace path (INSERT OR IGNORE, so history survives trace cleanup:
a deleted trace's row stays). totals(period) then answers "last day / week / month"
with plain SQL over `at` (ISO local time of the run; day = last 24 h, week = 7 days,
month = 30 days).

The usage split by part (ONEAI-001 step 2, 2026-12-10): the writer's text calls land in
`<data root>/output/text_usage.ndjson` (one JSON line per call: at, part "writer"|"text",
worker, model, input, output, cache_read, cache_create, cost_usd) and are synced into
ai_usage too — source = "<file path>#<line number>" (the file is append-only, so a line
number is a stable key), INSERT OR IGNORE, idempotent like the traces.

totals(period) also returns the card's two breakdowns: "providers" (every provider with
tokens, cost and its % of the period's total cost) and "parts" (Applications / Gmail /
Writer / Profile & CV / Other, same columns). Provider = from the model id prefix /
worker (zai, zai-coding-cn -> Z.ai; anthropic/… or worker claude -> Claude; openai/… ->
Codex (OpenAI); openrouter/… -> OpenRouter; anything else -> Other).

Only the tail of each trace is read (the result event is the last line; a pi trace is
re-read whole, capped at 20 MB), and the parsed totals are cached per (path, size, mtime)
so a sync stays cheap however many runs have accumulated. Sync never writes anything but
the ai_usage table, and only when the DB file already exists — a missing DB (fresh user,
first run not set up yet) is simply no rows, never a created file.
"""
import glob
import json
import os
import sqlite3
import time
from datetime import datetime, timedelta

from . import dbschema, paths

_CACHE = {}  # path -> (size, mtime, record)
_TAIL_BYTES = 256 * 1024
_PI_MAX_BYTES = 20 * 1024 * 1024  # pi traces are read whole; skip monster files

PERIODS = ("day", "week", "month")  # the Connections page's "AI usage" switch
_PERIOD_DAYS = {"day": 1, "week": 7, "month": 30}

# ONEAI-001 step 2: the writer's per-call usage file (the engine appends one JSON
# line per text call; write.sh tags its calls "writer", other text calls "text").
_TEXT_USAGE_FILE = paths.engine_file("output/text_usage.ndjson")

# The breakdown labels (the Connections card's "By provider" / "By part" rows).
_PROVIDER_LABELS = {
    "zai": "Z.ai",
    "claude": "Claude",
    "codex": "Codex (OpenAI)",
    "openrouter": "OpenRouter",
    "other": "Other",
}
_PART_LABELS = {
    "round": "Applications",
    "mail": "Gmail",
    "writer": "Writer",
    "app job": "Profile & CV",
    # ONEAI-001 steps 2-3 (PAGES-001 Profile step): the Profile page's own text jobs
    # ("Fill from my CV", "Build my answer bank") run through worker_lib.sh text,
    # which tags their usage lines WORKER_LIB_TEXT_PART=profile — jobs.py sets it.
    "profile": "Profile & CV",
}


def _num(raw, *keys):
    for k in keys:
        v = raw.get(k)
        if isinstance(v, (int, float)):
            return int(v)
    return 0


def _pi_record(path, st):
    """STREAM-001 Stage B2 (2026-12-03): a pi round's trace IS pi's JSON event stream —
    one object per line (`session`, assistant/user `message_end`, `tool_execution_start`/
    `_end`, `agent_settled`, others possible), and every assistant `message_end` carries
    `message.usage` = {input, output, cacheRead, cacheWrite, totalTokens, cost:{total,...}}.
    This sums every assistant turn into the SAME record shape a Claude "result" event
    produces (cost = pi's own per-call catalog price, API-equivalent like Claude's).
    Counted only when at least one assistant turn actually carried usage; a file with no
    `session` line and no assistant `message_end` — an old plain-text pi trace — is never
    counted. `model` is the first model id an assistant message carries ("" when none)."""
    if st.st_size > _PI_MAX_BYTES:
        return None
    input_t = output_t = cache_read = cache_create = 0
    cost = 0.0
    turns = 0
    model = ""
    with_usage = False
    is_pi = False
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                if ev.get("type") == "session":
                    is_pi = True
                    continue
                if ev.get("type") != "message_end":
                    continue
                msg = ev.get("message")
                if not isinstance(msg, dict) or msg.get("role") != "assistant":
                    continue
                is_pi = True
                turns += 1
                if not model and isinstance(msg.get("model"), str):
                    model = msg["model"]
                raw = msg.get("usage")
                if isinstance(raw, dict):
                    with_usage = True
                    input_t += _num(raw, "input")
                    output_t += _num(raw, "output")
                    cache_read += _num(raw, "cacheRead")
                    cache_create += _num(raw, "cacheWrite")
                    c = raw.get("cost")
                    if isinstance(c, dict) and isinstance(c.get("total"), (int, float)):
                        cost += float(c["total"])
    except OSError:
        return None
    if not is_pi or not with_usage:
        return None
    return {
        "path": path,
        "name": os.path.basename(path),
        "ended_at": st.st_mtime,
        "input": input_t,
        "output": output_t,
        "cache_read": cache_read,
        "cache_create": cache_create,
        "cost_usd": cost,
        "turns": turns,
        "model": model,
        "_worker": "pi",
    }


def _result_record(path):
    """The usage record of one trace, or None if the trace has no usable usage: a run
    that's still going, one that was killed before it could finish, an old plain-text pi
    trace, or an oversized (>20 MB) pi trace. A pi trace with assistant message usage is
    counted via _pi_record (STREAM-001 Stage B2)."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (st.st_size, st.st_mtime)
    cached = _CACHE.get(path)
    if cached and cached[0] == key:
        return cached[1]

    record = None
    try:
        with open(path, "rb") as fh:
            if st.st_size > _TAIL_BYTES:
                fh.seek(-_TAIL_BYTES, os.SEEK_END)
            chunk = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    # Not a Claude "result" event down here. STREAM-001 Stage B2 (2026-12-03): a pi
    # round's trace carries no result event but IS counted — every assistant `message_end`
    # carries message.usage and _pi_record sums those turns (same record shape). Old
    # plain-text pi traces (no JSON at all) stay skipped, as does a pi trace without any
    # assistant usage.
    for line in reversed(chunk.splitlines()):
        line = line.strip()
        if not line.startswith("{") or '"result"' not in line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") != "result":
            continue
        raw = ev.get("usage") or {}
        if not isinstance(raw, dict):
            raw = {}
        record = {
            "path": path,
            "name": os.path.basename(path),
            "ended_at": st.st_mtime,
            "input": _num(raw, "input_tokens", "inputTokens"),
            "output": _num(raw, "output_tokens", "outputTokens"),
            "cache_read": _num(raw, "cache_read_input_tokens", "cacheReadInputTokens"),
            "cache_create": _num(raw, "cache_creation_input_tokens", "cacheCreationInputTokens"),
            "cost_usd": float(ev.get("total_cost_usd") or 0.0),
            "turns": int(ev.get("num_turns") or 0),
            "model": str(ev.get("model") or ""),
            "_worker": "claude",
        }
        break
    if record is None:
        record = _pi_record(path, st)
    _CACHE[path] = (key, record)
    return record


def _provider_of(worker, model):
    """The provider id a usage row belongs to — from the model id prefix first, then
    the worker (the owner's mapping, PAGES-001 3.3): zai/zai-coding-cn -> Z.ai,
    anthropic/… or worker claude -> Claude, openai/… -> Codex (OpenAI), openrouter/…
    -> OpenRouter; anything else -> "other" (one shared bucket)."""
    m = (model or "").strip()
    w = (worker or "").strip().lower()
    if m.startswith(("zai/", "zai-coding-cn/")):
        return "zai"
    if m.startswith("anthropic/") or w == "claude":
        return "claude"
    if m.startswith("openai/"):
        return "codex"
    if m.startswith("openrouter/"):
        return "openrouter"
    return "other"


def _part_label(part):
    """The display name of a part value (round/mail/writer/app job; anything else
    -> "Other" — the card's breakdown shows only these five names)."""
    return _PART_LABELS.get((part or "").strip(), "Other")


def _text_usage_records(path=None):
    """[(source_key, record)] — every parsable line of the writer's text-usage file.
    The source key is "<path>#<line number>" (1-based): the file is append-only, so
    a line number is stable. A bad/short line is skipped, never fatal; a missing
    file is no records. `at` comes from the line itself (the call's own end time,
    ISO local), falling back to the file's mtime when a line lacks one."""
    path = path or _TEXT_USAGE_FILE
    try:
        st = os.stat(path)
    except OSError:
        return []
    fallback_at = _iso_local(st.st_mtime)
    out = []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for n, line in enumerate(fh, start=1):
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                out.append(("{}#{}".format(path, n), {
                    "at": str(ev.get("at") or fallback_at),
                    "part": str(ev.get("part") or "text"),
                    "worker": str(ev.get("worker") or ""),
                    "model": str(ev.get("model") or ""),
                    "input": _num(ev, "input"),
                    "output": _num(ev, "output"),
                    "cache_read": _num(ev, "cache_read"),
                    "cache_create": _num(ev, "cache_create"),
                    "cost_usd": float(ev.get("cost_usd") or 0.0),
                }))
    except OSError:
        return []
    return out


def _trace_paths():
    patterns = [
        os.path.join(paths.JOBS_DIR, "*.ndjson"),
        paths.engine_file("output/agent_*.ndjson"),
        paths.engine_file("output/mail_agent_run_*.ndjson"),
    ]
    found = []
    for pattern in patterns:
        found.extend(glob.glob(pattern))
    return sorted(set(found))


def _part(path):
    """Which part of JobApply the trace came from: a daily apply round (agent_*.ndjson),
    the mail agent (mail_agent_run_*.ndjson) or one of this app's own jobs (answer bank,
    CV read, CV build)."""
    name = os.path.basename(path)
    if name.startswith("mail_agent_run_"):
        return "mail"
    if name.startswith("agent_"):
        return "round"
    return "app job"


def _iso_local(epoch):
    """The run's end time as ISO LOCAL time, the shape stored in ai_usage.at and
    compared in SQL ("YYYY-MM-DDTHH:MM:SS" — lexicographically sortable)."""
    return datetime.fromtimestamp(epoch).strftime("%Y-%m-%dT%H:%M:%S")


def sync(db_path=None):
    """Insert every trace's usage record that isn't in ai_usage yet (INSERT OR IGNORE,
    keyed by the trace path) and return how many rows were added. The table is ensured
    first (idempotent, dbschema.ensure_usage_table). A missing DB file is a no-op (0):
    the DB appears with the first run's setup — a page view never creates one."""
    db_path = db_path or paths.APPLICATIONS_DB
    if not os.path.isfile(db_path):
        return 0
    dbschema.ensure_usage_table(db_path)
    added = 0
    con = sqlite3.connect(db_path, timeout=5)
    try:
        for path in _trace_paths():
            rec = _result_record(path)
            if not rec:
                continue
            cur = con.execute(
                "INSERT OR IGNORE INTO ai_usage "
                "(source, at, part, worker, model, input, output, cache_read, cache_create, cost_usd) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (rec["path"], _iso_local(rec["ended_at"]), _part(rec["path"]),
                 rec.get("_worker") or "claude",
                 rec.get("model") or "",
                 rec["input"], rec["output"], rec["cache_read"], rec["cache_create"],
                 rec["cost_usd"]))
            added += cur.rowcount if cur.rowcount > 0 else 0
        # ONEAI-001 step 2: the writer's text calls sync too — same table, one row
        # per line (source = file#line, INSERT OR IGNORE: syncing twice adds nothing).
        for source, rec in _text_usage_records():
            cur = con.execute(
                "INSERT OR IGNORE INTO ai_usage "
                "(source, at, part, worker, model, input, output, cache_read, cache_create, cost_usd) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (source, rec["at"], rec["part"], rec["worker"], rec["model"],
                 rec["input"], rec["output"], rec["cache_read"], rec["cache_create"],
                 rec["cost_usd"]))
            added += cur.rowcount if cur.rowcount > 0 else 0
        con.commit()
    finally:
        con.close()
    return added


def totals(period, db_path=None):
    """{runs, input, output, cache_read, cache_create, total, cost_usd, providers,
    parts} for one period — day = last 24 h, week = 7 days, month = 30 days, compared
    over `at` (ISO local) with a Python-computed local cutoff. The two breakdowns
    (PAGES-001 3.3, owner 2026-12-10) group the SAME period's rows: providers = every
    provider with tokens, cost and its % of the period's total cost (100% when only
    one), parts = Applications / Gmail / Writer / Profile & CV / Other with the same
    columns. Both are sorted by cost (highest first) and hold only rows with usage.
    A missing/empty DB is the all-zero bucket with two empty lists."""
    period = period if period in PERIODS else "day"
    bucket = {k: 0 for k in ("runs", "input", "output", "cache_read", "cache_create")}
    bucket["total"] = 0
    bucket["cost_usd"] = 0.0
    bucket["providers"] = []
    bucket["parts"] = []
    db_path = db_path or paths.APPLICATIONS_DB
    if not os.path.isfile(db_path):
        return bucket
    cutoff = (datetime.now() - timedelta(days=_PERIOD_DAYS[period])).strftime(
        "%Y-%m-%dT%H:%M:%S")
    con = sqlite3.connect(db_path, timeout=5)
    try:
        try:
            row = con.execute(
                "SELECT COUNT(*), COALESCE(SUM(input),0), COALESCE(SUM(output),0), "
                "COALESCE(SUM(cache_read),0), COALESCE(SUM(cache_create),0), "
                "COALESCE(SUM(cost_usd),0) FROM ai_usage WHERE at >= ?",
                (cutoff,)).fetchone()
            groups = con.execute(
                "SELECT part, worker, model, "
                "COALESCE(SUM(input),0)+COALESCE(SUM(output),0)"
                "+COALESCE(SUM(cache_read),0)+COALESCE(SUM(cache_create),0), "
                "COALESCE(SUM(cost_usd),0) FROM ai_usage WHERE at >= ? "
                "GROUP BY part, worker, model", (cutoff,)).fetchall()
        except sqlite3.Error:
            return bucket  # e.g. the table is not there yet — nothing recorded
    finally:
        con.close()
    bucket["runs"] = int(row[0])
    bucket["input"], bucket["output"] = int(row[1]), int(row[2])
    bucket["cache_read"], bucket["cache_create"] = int(row[3]), int(row[4])
    bucket["total"] = bucket["input"] + bucket["output"] + bucket["cache_read"] + bucket["cache_create"]
    total_cost = float(row[5])
    bucket["cost_usd"] = round(total_cost, 2)

    # The two breakdowns — aggregated in Python from the (part, worker, model) groups
    # (the provider mapping needs the model prefix; a period's rows are few).
    providers = {}
    parts = {}
    for part, worker, model, tokens, cost in groups:
        tokens, cost = int(tokens), float(cost)
        pkey = _provider_of(worker, model)
        cell = providers.setdefault(pkey, {"tokens": 0, "cost": 0.0})
        cell["tokens"] += tokens
        cell["cost"] += cost
        lkey = _part_label(part)
        cell = parts.setdefault(lkey, {"tokens": 0, "cost": 0.0})
        cell["tokens"] += tokens
        cell["cost"] += cost
    bucket["providers"] = _breakdown(providers, _PROVIDER_LABELS, total_cost)
    bucket["parts"] = _breakdown(parts, None, total_cost)
    return bucket


def _breakdown(cells, labels, total_cost):
    """[{id, label, tokens, cost, pct}] sorted by cost (highest first) — one entry per
    non-zero bucket; pct = the bucket's % of the period's total cost, whole numbers
    (100 when it is the only bucket)."""
    out = []
    for key, cell in cells.items():
        if cell["tokens"] == 0 and round(cell["cost"], 2) == 0:
            continue
        pct = 100.0 if total_cost <= 0 else round(cell["cost"] / total_cost * 100)
        out.append({
            "id": key,
            "label": labels[key] if labels else key,
            "tokens": cell["tokens"],
            "cost": round(cell["cost"], 2),
            "pct": int(pct),
        })
    out.sort(key=lambda item: (-item["cost"], -item["tokens"]))
    return out


def fmt_tokens(n):
    """1234 -> '1.2k', 1234567 -> '1.2M' — for the compact usage line."""
    n = int(n or 0)
    if n >= 1_000_000:
        return "{:.1f}M".format(n / 1_000_000).replace(".0M", "M")
    if n >= 1_000:
        return "{:.1f}k".format(n / 1_000).replace(".0k", "k")
    return str(n)
