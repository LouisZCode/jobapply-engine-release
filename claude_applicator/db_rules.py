#!/usr/bin/env python3
"""db_rules — the rules a NEW applications row must satisfy before it may be written.

DBTOOL-001 (owner pick 2026-12-13, Proposal-1): ONE implementation shared by the
two callers that can create an applications row.

  - guard_hook.py (the PreToolUse guard) parses an applications INSERT out of a
    tool payload (sqlite MCP write_query / the sqlite3 CLI / written script
    content) and checks the parsed row HERE — the guard's INSERT check stays the
    second line of defence on every path still allowed to write.
  - record.py (routine, DBTOOL-001) calls check_new_row() itself before it
    writes, so the SAME rules run on the tool path the worker is told to use.

The rules (PORT-001 B2, owner approved 2026-12-13, in the template's step-4.2
order, plus the LIVE-001 language stamp, LANG-001):

  LANG STAMP         while the env's JOBAPPLY_POSTING_LANGUAGES is non-empty, the
                     job needs <data_root>/output/lang_checks/<job_id>.json with
                     verdict pass (or unclear + verdict_worker pass); verdict skip
                     (either field) denies with the skip message; a missing or
                     unusable stamp denies with the run-check message — this one
                     rule fails CLOSED (re-running job_language.py is safe and
                     cheap); empty/unset languages = gate off
  1 DUPLICATE        job_id already has a row (any status incl. a B1 `pending`
                     row, and a `discarded` one) → dedup_violation; `discarded`
                     rows count for nothing else (ghost, reapply, the limits)
  2 REAPPLY          the company interviewed us then rejected us inside
                     REAPPLY_INTERVIEW_REJECT_COOLDOWN_DAYS (run_config.txt)
                     → skipped_reapply_cooldown
  3 ACTIVE PIPELINE  the company has an open outcome (invited / assessment /
                     interviewing / offer) → skipped_active_pipeline
  4 BLOCKLIST        profile.yaml job_search.company_blocklist and the entry is
                     not yet past its `until` date (a past date lifts itself, no
                     until = indefinite) → skipped_blocklist
  5 GHOST            >= GHOST_MIN_APPLIES rows all still no_response, oldest
                     >= GHOST_SEASONING_DAYS (run_config.txt) → skipped_ghost
  6 REAPPLY (repost) same company + same normalised title (gender tags, "all
                     genders", punctuation, case, word order and
                     remote/hybrid/onsite tokens ignored) inside
                     DUPLICATE_POSTING_WINDOW_DAYS → skipped_duplicate_posting

Fail-open doctrine (B2): every suppression check FAILS OPEN — an unreadable /
missing / locked DB, an unreadable profile.yaml or run_config.txt, or a
missing/unparsable knob turns that rule off for this call, never a deny on
guessed defaults (a wrong deny silently blocks a REAL application; a missed
suppression costs one duplicate the worker's own mandatory step-2/4.2 queries
should have caught). A missing DB allows (a first run has no rows). The DB is
only ever opened READ-ONLY (file:...?mode=ro): neither caller writes through
this module.

The LIMITS (CAP-001, separate from the rules above — record.py `pending` and
`prepared` only, never `applied`, and never the guard): `limit_denial` refuses a new
row once today's count reached DAILY_APPLY_CAP, or once this ROUND's own
count reached JOBAPPLY_ROUND_LIMIT. Unlike the suppression rules these FAIL CLOSED:
an unreadable count or a broken round setting refuses, it never allows.

Stdlib only (system python3 runs the guard hook; no YAML library — the
blocklist reader parses the two shapes that exist in the wild by hand).
Companies are matched case- and whitespace-insensitively EXACTLY (brand
variants stay the worker's prompt-side judgement).
"""
import json
import os
import re
import sqlite3
import time

_SUPPRESSION_DB_TIMEOUT = 0.75  # a tool call must not wait on a busy DB: give up and allow

# The two LANG-001 deny messages (verbatim the guard's — same text on every path).
LANG_SKIP_MESSAGE = ("GUARD BLOCKED: the language check said skip for job {} — log "
                     "skipped_language and continue.")
LANG_CHECK_MESSAGE = ("GUARD BLOCKED: run the language check first: python3 "
                      "job_language.py --jd-file <file> --allowed {} --job-id {}")

_GENDER_TAG_RE = re.compile(r"[(\[]\s*(?:[mdfwx]\s*/\s*){1,6}[mdfwx]\s*[)\]]", re.IGNORECASE)
_ALL_GENDERS_RE = re.compile(r"[(\[]\s*all\s+genders?\s*[)\]]", re.IGNORECASE)
_NON_WORD_RE = re.compile(r"[^\w\s]+", re.UNICODE)
_LOCATION_TOKENS = ("remote", "hybrid", "onsite")


def _one_line(value, limit=120):
    """A value from a SQL literal, flattened for a deny message (never multi-line)."""
    return re.sub(r"\s+", " ", str(value if value is not None else "")).strip()[:limit]


def _company_key(name):
    """Case- and whitespace-insensitive exact company key (COLLATE NOCASE's Python
    twin; deliberately NOT brand-variant fuzzy)."""
    return re.sub(r"\s+", " ", (name or "").casefold()).strip()


def _title_key(title):
    """Normalised title per the template's duplicate-posting rule: gender tags
    ((m/w/d), (f/m/d/x), [all genders]) and remote/hybrid/onsite tokens dropped,
    punctuation ignored, capitalisation ignored, word order ignored (sorted tokens).
    Empty for a title that normalises to nothing — never a match."""
    t = _GENDER_TAG_RE.sub(" ", title or "")
    t = _ALL_GENDERS_RE.sub(" ", t)
    t = _NON_WORD_RE.sub(" ", t)
    words = [w for w in t.casefold().split() if w not in _LOCATION_TOKENS]
    return " ".join(sorted(words))


def knob(config_path, key):
    """One `KEY: value` integer from run_config.txt — the same sed idiom the wrappers'
    worker_knob uses (first match, inline comment stripped). None when the file is
    unreadable or the value is missing/not a plain integer: that rule then does not
    enforce (no guessed defaults)."""
    try:
        with open(config_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = re.match(r"\s*{}\s*:\s*([^#\r\n]*)".format(re.escape(key)), line)
                if m:
                    v = m.group(1).strip()
                    return int(v) if re.fullmatch(r"\d+", v) else None
    except Exception:
        return None
    return None


def connect_applications_ro(db_path):
    """A READ-ONLY connection to the applications DB a row would land in — no caller
    ever writes through this module. None when the file is missing (a first run has
    no rows: allow), locked (the 0.75 s timeout spent waiting buys nothing — the
    original measured a 5.3 s stall with sqlite's default) or otherwise unreadable:
    fail open, never deny on an unreadable DB."""
    try:
        conn = sqlite3.connect("file:{}?mode=ro".format(db_path), uri=True,
                               timeout=_SUPPRESSION_DB_TIMEOUT)
        conn.execute("SELECT 1")
        return conn
    except Exception:
        return None


def _yaml_scalar(tok):
    """One YAML scalar without a YAML library: unquote, null forms → None."""
    t = tok.strip()
    if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'":
        return t[1:-1]
    if t in ("null", "~", ""):
        return None
    return t


def _split_flow_items(s):
    """Split a YAML flow sequence/mapping body on its TOP-LEVEL commas
    (quote- and brace-aware: a comma inside { ... } or [ ... ] never splits)."""
    parts, buf, quote, depth = [], [], None, 0
    for ch in s:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            buf.append(ch)
        elif ch in "{[":
            depth += 1
            buf.append(ch)
        elif ch in "}]":
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))
    return parts


def _flow_entry(inner):
    """One flow-style blocklist entry: { company: ..., until: ..., reason: ... }."""
    entry = {}
    for item in _split_flow_items(inner):
        if ":" not in item:
            continue
        k, _, v = item.partition(":")
        entry[k.strip().strip("\"'").lower()] = _yaml_scalar(v)
    return entry


def load_blocklist_entries(path):
    """job_search.company_blocklist entries from profile.yaml WITHOUT a YAML library
    (system python3 runs this hook) — both shapes that exist in the wild: PyYAML's
    block style (the app's Don't-apply-to card writes it) and the template-comment
    flow style, plus bare `- Company` lines. [] on ANY problem (file missing,
    unparsable shape): an unreadable blocklist must widen to nothing-matches, never
    to deny-everything. Expiry itself is applied by the rule, not here."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except Exception:
        return []
    start, base = None, -1
    for i, ln in enumerate(lines):
        if ln.lstrip().startswith("#"):
            continue
        m = re.match(r"^(\s*)job_search\s*:", ln)
        if m:
            start, base = i, len(m.group(1))
            break
    if start is None:
        return []
    key_indent = None
    entries = []
    for i in range(start + 1, len(lines)):
        ln = lines[i]
        if not ln.strip() or ln.strip().startswith("#"):
            continue
        indent = len(ln) - len(ln.lstrip())
        if indent <= base:
            break  # left the job_search block
        stripped = ln.strip()
        if key_indent is None:
            km = re.match(r"\s*company_blocklist\s*:", ln)
            if km:
                key_indent = indent
                # flow style on the key line itself: company_blocklist: [ {...}, ... ]
                inline = stripped.split(":", 1)[1].strip()
                if inline.startswith("[") and inline.endswith("]"):
                    for chunk in _split_flow_items(inline[1:-1]):
                        chunk = chunk.strip()
                        if chunk.startswith("{") and chunk.endswith("}"):
                            entries.append(_flow_entry(chunk[1:-1]))
                        elif chunk:
                            entries.append({"company": _yaml_scalar(chunk)})
            continue
        if indent < key_indent or (indent == key_indent and not stripped.startswith("- ")):
            break  # left the list block
        if stripped.startswith("- "):
            rest = stripped[2:].strip()
            if rest.startswith("{"):
                if rest.endswith("}"):
                    entries.append(_flow_entry(rest[1:-1]))
                continue  # unterminated flow entry: skip, never misparse
            if ":" in rest:
                k, _, v = rest.partition(":")
                entries.append({k.strip().strip("\"'").lower(): _yaml_scalar(v)})
            elif rest:
                entries.append({"company": _yaml_scalar(rest)})
        elif entries and ":" in stripped:
            # a continuation line of the previous block-style entry (until:/reason:)
            k, _, v = stripped.partition(":")
            entries[-1][k.strip().strip("\"'").lower()] = _yaml_scalar(v)
    return [e for e in entries
            if isinstance(e.get("company"), str) and e.get("company").strip()]


def lang_stamp_denial(job_id, *, data_root, allowed_languages):
    """The LANG-001 verdict for ONE job id: None to allow, the deny message otherwise.

    Gate off while allowed_languages is empty/unset. The stamp is read from
    <data_root>/output/lang_checks/<job_id>.json — the file `job_language.py
    --job-id <id>` writes (routine's side of the shared LIVE-001 contract). verdict
    pass, or unclear with verdict_worker pass, allows; verdict skip (either field)
    denies with the skip message; a missing, corrupt or unusable stamp denies with
    the run-check message — fail CLOSED, because re-running the checker is safe and
    cheap. A row with no job_id cannot name a stamp: no denial (record.py requires
    --job-id on every command; the guard only ever reaches here with digit ids it
    parsed out of the text)."""
    job_id = str(job_id or "").strip()
    if not job_id or not (allowed_languages or "").strip():
        return None
    stamp = None
    try:
        with open(os.path.join(data_root, "output", "lang_checks",
                               "{}.json".format(job_id)),
                  "r", encoding="utf-8") as fh:
            stamp = json.load(fh)
    except Exception:
        stamp = None
    verdict = (stamp or {}).get("verdict")
    worker = (stamp or {}).get("verdict_worker")
    if verdict == "pass" or (verdict == "unclear" and worker == "pass"):
        return None
    if verdict == "skip" or worker == "skip":
        return LANG_SKIP_MESSAGE.format(job_id)
    return LANG_CHECK_MESSAGE.format(allowed_languages, job_id)


def row_denials(conn, row, profile_path, config_path, waive_duplicate_of=None):
    """The deny message for the FIRST rule (template step-4.2 order) an applications
    row would break against an OPEN READ-ONLY connection, or None to allow. `row` is
    a plain {column: value} dict — the parsed SQL fields on the guard path, the
    named-argument record on the record.py path. Each DB query replicates the
    template's own documented SQL (steps 2 / 4.2) with the run_config values
    substituted as plain integers; a missing/unparsable knob turns that one rule
    off. Every failure inside lands in the caller's fail-open net."""
    # waive_duplicate_of (record.py only, ANY-USER-001 C4): the job the user approved for
    # submit. Its own `prepared` row is not a duplicate and never counts against itself.
    job_id = row.get("job_id")
    own = waive_duplicate_of if waive_duplicate_of == job_id else None
    company = row.get("company")
    title = row.get("title")

    # 1. DUPLICATE — the job_id already has a row, whatever its status (applied /
    #    prepared; a B1 pending row counts as present, same as the template's
    #    per-card dedup query).
    if job_id:
        found = conn.execute("SELECT status FROM applications WHERE job_id = ?",
                             (job_id,)).fetchone()
        if found and not (own and found[0] == "prepared"):
            return ("GUARD BLOCKED: DUPLICATE — job {} is already in applications "
                    "(status={}). Log dedup_violation: {} and continue with the next "
                    "job.").format(job_id, _one_line(found[0]) or "unknown", job_id)

    if not company:
        return None
    ck = _company_key(company)
    if not ck:
        return None

    # 2. REAPPLY — interviewed us, then rejected us, inside the cooldown (the
    #    template's reapply-suppression query, 90 d default).
    cooldown = knob(config_path, "REAPPLY_INTERVIEW_REJECT_COOLDOWN_DAYS")
    if cooldown:
        rows = conn.execute(
            "SELECT DISTINCT a.company, date(MAX(e_rej.event_at), '+{} days') "
            "FROM applications a "
            "JOIN application_events e_rej ON e_rej.job_id=a.job_id "
            "AND e_rej.event_type='rejection' "
            "JOIN application_events e_int ON e_int.job_id=a.job_id "
            "AND e_int.event_type IN ('interview_scheduled','interview_done') "
            "AND e_int.event_at <= e_rej.event_at "
            "WHERE a.status <> 'discarded' "
            "AND julianday('now') - julianday(e_rej.event_at) <= {} "
            "GROUP BY a.company".format(int(cooldown), int(cooldown))).fetchall()
        for name, eligible in rows:
            if _company_key(name) == ck:
                return ("GUARD BLOCKED: REAPPLY — {} interviewed us and then rejected "
                        "us within {} days (eligible again {}). Log "
                        "skipped_reapply_cooldown: {} (eligible again {}) and continue "
                        "with the next job.").format(_one_line(company), cooldown,
                                                     eligible, _one_line(company),
                                                     eligible)

    # 3. ACTIVE PIPELINE — a human process is underway (the template's
    #    active-pipeline query); a fresh read denies only what holds right now.
    for name, outcome in conn.execute(
            "SELECT DISTINCT company, outcome FROM applications "
            "WHERE outcome IN ('invited','assessment','interviewing','offer')").fetchall():
        if _company_key(name) == ck:
            outcome_s = _one_line(outcome)
            return ("GUARD BLOCKED: ACTIVE PIPELINE — {} is mid-process (outcome={}); "
                    "never send a second application while they are talking to us. Log "
                    "skipped_active_pipeline: {} ({}) and continue with the next "
                    "job.").format(_one_line(company), outcome_s, _one_line(company),
                                   outcome_s)

    # 4. BLOCKLIST — profile.yaml job_search.company_blocklist; a dated entry whose
    #    `until` is already past lifts itself (the template's expiry rule), a missing
    #    until is indefinite.
    today = time.strftime("%Y-%m-%d")
    for entry in load_blocklist_entries(profile_path):
        if _company_key(entry.get("company")) == ck:
            until = (entry.get("until") or "").strip()
            if until and until < today:
                continue  # expired entry — the template drops it
            shown = until or "indefinite"
            return ("GUARD BLOCKED: BLOCKLIST — {} is on the manual blocklist (until "
                    "{}). Log skipped_blocklist: {} (until {}) and continue with the "
                    "next job.").format(_one_line(company), shown, _one_line(company),
                                        shown)

    # 5. GHOST — the template's ghost-company query verbatim (all rows still
    #    outcome='no_response', oldest apply past the seasoning days).
    min_applies = knob(config_path, "GHOST_MIN_APPLIES")
    seasoning = knob(config_path, "GHOST_SEASONING_DAYS")
    if min_applies and seasoning:
        for name, n, first in conn.execute(
                "SELECT company, COUNT(*) AS n, date(MIN(applied_at)) AS first_applied "
                "FROM applications WHERE status <> 'discarded' AND job_id IS NOT ? "
                "GROUP BY company COLLATE NOCASE "
                "HAVING COUNT(*) >= {} "
                "AND SUM(CASE WHEN outcome <> 'no_response' THEN 1 ELSE 0 END) = 0 "
                "AND julianday('now') - julianday(MIN(applied_at)) >= {}".format(
                    int(min_applies), int(seasoning)), (own,)).fetchall():
            if _company_key(name) == ck:
                return ("GUARD BLOCKED: GHOST — {} has swallowed {} applications, all "
                        "silent since {} ({}+ days, no answer at all). Log "
                        "skipped_ghost: {} ({} applies, all silent since {}) and "
                        "continue with the next job.").format(
                            _one_line(company), n, first, seasoning,
                            _one_line(company), n, first)

    # 6. REAPPLY (repost) — the template's duplicate-posting query: same company,
    #    a title that is the SAME ROLE once cosmetic decorations are ignored,
    #    applied inside the window.
    window = knob(config_path, "DUPLICATE_POSTING_WINDOW_DAYS")
    if window and title:
        new_key = _title_key(title)
        if new_key:
            for r_id, r_title, r_at in conn.execute(
                    "SELECT job_id, title, applied_at FROM applications "
                    "WHERE company = ? COLLATE NOCASE AND job_id IS NOT ? "
                    "AND applied_at >= datetime('now', '-{} days')".format(int(window)),
                    (company, own)).fetchall():
                r_key = _title_key(r_title or "")
                if r_key and r_key == new_key:
                    return ("GUARD BLOCKED: REAPPLY — same role already applied at {} "
                            "as job {} on {} ({}-day duplicate-posting window). Log "
                            "skipped_duplicate_posting: {} — {} (already applied as job "
                            "{} on {}) and continue with the next job.").format(
                                _one_line(company), r_id, (r_at or "")[:10], window,
                                _one_line(company), _one_line(title), r_id,
                                (r_at or "")[:10])
    return None


def check_new_row(db_path, row, *, data_root, env=None, waive_duplicate_of=None):
    """Every rule a NEW applications row must satisfy BEFORE it is written.

    db_path    the applications.db the row would land in (read READ-ONLY; a missing,
               locked or unreadable DB means the suppression rules do not enforce
               this call — fail open, missing DB allows)
    row        {column: value} — at least job_id, company, title for the rules that
               need them (missing columns turn their rules off, as on the guard path)
    data_root  the per-user data root: profile.yaml and run_config.txt are read from
               here, the language stamp from <data_root>/output/lang_checks/<id>.json
    env        a Mapping (os.environ in production; any dict in tests) — only
               JOBAPPLY_POSTING_LANGUAGES is read (empty/unset = the language gate
               is off)

    Returns plain deny messages — empty list = the row may be written; non-empty =
    the FIRST message is the reason (language stamp first, then the suppression
    rules in the template's step-4.2 order; a caller denies on the first). The
    messages are byte-for-byte the guard's — one wording, every path."""
    if env is None:
        env = os.environ
    reasons = []
    allowed = (env.get("JOBAPPLY_POSTING_LANGUAGES") or "").strip()
    if allowed:
        message = lang_stamp_denial(row.get("job_id"), data_root=data_root,
                                    allowed_languages=allowed)
        if message:
            reasons.append(message)
    conn = connect_applications_ro(db_path)
    if conn is not None:
        try:
            message = row_denials(conn, row,
                                  os.path.join(data_root, "profile.yaml"),
                                  os.path.join(data_root, "run_config.txt"),
                                  waive_duplicate_of)
            if message:
                reasons.append(message)
        finally:
            try:
                conn.close()
            except Exception:
                pass
    return reasons


# --- the limits (CAP-001) ------------------------------------------------------

# The wrapper (run_scheduled.sh) reads DAILY_APPLY_CAP with a bare sed and NO default:
# a missing line leaves the variable empty, `(( USED >= DAILY_CAP ))` then reads it as
# 0 and the round launches nothing. The tool does the same — a missing or unreadable
# DAILY_APPLY_CAP means a cap of 0 (refuse), never "no limit".
DEFAULT_DAILY_CAP = 0

_ROUND_START_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

LIMIT_END_HINT = ("do not submit this one; write the QUERY #N COMPLETE line (SINGLE URL "
                  "COMPLETE in single-URL mode) to the run log and stop.")

# The wrapper's count_used() verbatim (run_scheduled.sh): live mode counts `applied`
# rows by applied_at plus unsettled `pending` rows by status_updated_at; prepare mode
# counts `prepared` rows. Today = since midnight on this
# Mac's clock (CAP-002, owner 2026-12-25; it was a rolling 24 hours, which let a full night
# block the next one). Stored times are UTC, so local midnight is turned into UTC.
_DAILY_COUNT_SQL = {
    "live": ("SELECT COUNT(*) FROM applications WHERE "
             "(status='applied' AND applied_at >= datetime('now','localtime','start of day','utc')) OR "
             "(status='pending' AND status_updated_at >= datetime('now','localtime','start of day','utc'))"),
    "prepare": ("SELECT COUNT(*) FROM applications WHERE status='prepared' AND "
                "status_updated_at >= datetime('now','localtime','start of day','utc')"),
}
# The round's own count: rows CREATED since the round started (first_seen is stamped
# once by record.py and never changes, so pending -> applied does not move a row in
# or out). The one exception is the approved job (ANY-USER-001 C4): it was created on
# an earlier day, so it counts by status_updated_at once it left `prepared`. The daily count starting again at midnight cannot change it; rows of other rounds
# and other days are older than the start stamp.
# Parameters: round start, approved job id ('' = none), round start.
_ROUND_COUNT_SQL = {
    "live": ("SELECT COUNT(*) FROM applications WHERE "
             "status IN ('applied','pending') AND "
             "(first_seen >= ? OR (job_id = ? AND status_updated_at >= ?))"),
    "prepare": ("SELECT COUNT(*) FROM applications WHERE "
                "(status='prepared' AND first_seen >= ?) OR "
                "(job_id = ? AND status IN ('applied','pending') AND status_updated_at >= ?)"),
}


def limit_denial(conn, kind, *, data_root, env=None):
    """The limit verdict for ONE new row of `kind` ('pending' = live mode, 'prepared' =
    prepare mode): None to allow, the plain line the job AI reads otherwise. `conn` is
    any open connection to the applications DB (record.py hands it the write
    connection it already holds its transaction on, so the count and the INSERT cannot
    be split by a second writer).

    (a) daily  — the wrapper's count_used() for this mode has reached DAILY_APPLY_CAP
        from <data_root>/run_config.txt (missing/unreadable = DEFAULT_DAILY_CAP = 0).
    (b) round  — only when env carries JOBAPPLY_ROUND_LIMIT (the wrapper exports it with
        JOBAPPLY_ROUND_START, a UTC 'YYYY-MM-DD HH:MM:SS'): rows created since that
        start have reached the limit. No JOBAPPLY_ROUND_LIMIT = no round limit (the
        tool run by hand, the self-check): only (a) applies.

    FAIL CLOSED, unlike the suppression rules: a count that cannot be read, a round
    limit that is not a number or a round start that is not a timestamp returns a
    refusal line — a limit that quietly turns itself off is the failure this exists
    to prevent."""
    if env is None:
        env = os.environ
    mode = "prepare" if kind == "prepared" else "live"
    cap = knob(os.path.join(data_root, "run_config.txt"), "DAILY_APPLY_CAP")
    if cap is None:
        cap = DEFAULT_DAILY_CAP
    round_raw = (env.get("JOBAPPLY_ROUND_LIMIT") or "").strip()
    round_start = (env.get("JOBAPPLY_ROUND_START") or "").strip()
    try:
        used = conn.execute(_DAILY_COUNT_SQL[mode]).fetchone()[0]
        if used >= cap:
            return ("LIMIT REACHED: {} of {} applications today — "
                    "{}").format(used, cap, LIMIT_END_HINT)
        if round_raw:
            if not re.fullmatch(r"\d+", round_raw) or not _ROUND_START_RE.match(round_start):
                return ("LIMIT CHECK FAILED: this round's limit setting is unreadable "
                        "(JOBAPPLY_ROUND_LIMIT / JOBAPPLY_ROUND_START) — {}").format(
                            LIMIT_END_HINT)
            limit = int(round_raw)
            approved = (env.get("JOBAPPLY_APPROVED_JOB") or "").strip()
            done = conn.execute(_ROUND_COUNT_SQL[mode],
                                (round_start, approved, round_start)).fetchone()[0]
            if done >= limit:
                return ("LIMIT REACHED: this round's {} applications are done — "
                        "{}").format(limit, LIMIT_END_HINT)
    except Exception as exc:
        return ("LIMIT CHECK FAILED: could not count the applications ({}) — "
                "{}").format(_one_line(exc, 80), LIMIT_END_HINT)
    return None
