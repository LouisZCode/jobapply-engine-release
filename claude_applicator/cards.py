#!/usr/bin/env python3
"""cards.py — the per-page card scan and the decisions ledger (ANY-USER-001 C2 + C3).

  page   --query N --page P --cards-file F   remember the page's cards and judge, without
                                             AI, the ones the rules already decide
  done   --query N --page P                  decisions on stdin, one per line:
                                             job_id|code|reason[|close]
                                             prints NEXT PAGE or STOP QUERY: ...
  report [--round TS]                        did the scan agree with the worker?

Files, all under <JOBAPPLY_DATA>/output/decisions/ (this script is their only writer):
  decisions.jsonl          the append-only ledger (C2)
  pages/<round>.json       the cards of every page of one round, with the scan verdicts
  streak_<round>.json      matches per (query, page), for the early stop

run_config.txt knobs: CARD_SCAN off|compare|on (default compare: record only, the worker
evaluates every card as usual) and STOP_AFTER_EMPTY_PAGES (default 4, 0 = never).

The scan uses the SAME suppression rules as record.py and the guard (db_rules), plus the
profile's job_search.exclude_title_keywords and a 14-day memory of the worker's skips.
The applications DB is opened READ-ONLY. FAIL SOFT: any problem prints one line and exits
0 — a broken helper never stops a round. Stdlib only (no PyYAML), Python 3.9+.
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import sqlite3
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

UTC_FMT = "%Y-%m-%d %H:%M:%S"

CODES = ("already_applied", "duplicate_posting", "blocklist", "cooldown", "active_pipeline",
         "ghost", "title_excluded", "role_mismatch", "level", "location", "language",
         "no_answer", "letter_review", "account_required", "captcha", "unreadable",
         "closed", "submit_failed", "other")
MATCH = "match"
# "Almost matched" is for real close calls. Not title_excluded and not location: the user ruled
# those out, and LinkedIn fills remote searches with hybrid jobs (111 of 119 close marks in one
# round, 2026-12-23). app/lib/decisions.py NOT_ALMOST hides older marks of other codes.
CLOSE_BY_DEFAULT = ("level", "no_answer", "letter_review")
NEVER_CLOSE = ("title_excluded", "location", "language", "blocklist", "cooldown", "ghost",
               "active_pipeline", "already_applied", "duplicate_posting", "closed")
MEMORY_CODES = ("role_mismatch", "level", "location", "language", "title_excluded")
# Codes that only happen AFTER a card passed the gate (the report counts them as matched).
AFTER_GATE_CODES = ("no_answer", "letter_review", "account_required", "captcha",
                    "submit_failed")
MEMORY_DAYS = 14
DEFAULT_STOP_AFTER = 4
MANUAL_STREAK_HOURS = 6   # no round id: an old page count must not leak into a new run

# db_rules deny messages carry the run-log marker of their rule.
_RULE_MARKERS = (
    ("skipped_duplicate_posting", "duplicate_posting"),
    ("dedup_violation", "already_applied"),
    ("skipped_reapply_cooldown", "cooldown"),
    ("skipped_active_pipeline", "active_pipeline"),
    ("skipped_blocklist", "blocklist"),
    ("skipped_ghost", "ghost"),
)


class Unavailable(Exception):
    """A plain reason why this call cannot do its work."""


# --- paths, small readers -------------------------------------------------------

def data_root():
    root = os.environ.get("JOBAPPLY_DATA")
    if not root:
        raise Unavailable("JOBAPPLY_DATA is not set")
    return root


def decisions_dir():
    return os.path.join(data_root(), "output", "decisions")


def ledger_path():
    return os.path.join(decisions_dir(), "decisions.jsonl")


def round_id():
    return (os.environ.get("JOBAPPLY_ROUND_ID") or "").strip() or "manual"


def _safe_name(value):
    return re.sub(r"[^A-Za-z0-9_-]+", "_", value)[:80]


def pages_path(rnd):
    return os.path.join(decisions_dir(), "pages", _safe_name(rnd) + ".json")


def streak_path(rnd):
    return os.path.join(decisions_dir(), "streak_{}.json".format(_safe_name(rnd)))


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc).strftime(UTC_FMT)


def utc_before(**delta):
    then = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(**delta)
    return then.strftime(UTC_FMT)


def read_json(path):
    """A dict from path; {} when the file is missing or unusable."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "{}.tmp.{}".format(path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, path)


def read_ledger():
    try:
        with open(ledger_path(), "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.read().split("\n")
    except FileNotFoundError:
        return []
    out = []
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue  # a torn line never hides the others
        if isinstance(item, dict):
            out.append(item)
    return out


def append_ledger(entries):
    if not entries:
        return
    os.makedirs(decisions_dir(), exist_ok=True)
    with open(ledger_path(), "a", encoding="utf-8") as fh:
        for entry in entries:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def config_value(key):
    """The raw `KEY: value` of run_config.txt, or "" (same shape as db_rules.knob)."""
    try:
        with open(os.path.join(data_root(), "run_config.txt"), "r",
                  encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = re.match(r"\s*{}\s*:\s*([^#\r\n]*)".format(re.escape(key)), line)
                if m:
                    return m.group(1).strip()
    except OSError:
        pass
    return ""


def scan_mode():
    value = config_value("CARD_SCAN").lower()
    return value if value in ("off", "compare", "on") else "compare"


def stop_after():
    value = config_value("STOP_AFTER_EMPTY_PAGES")
    return int(value) if value.isdigit() else DEFAULT_STOP_AFTER


# --- profile.yaml without a YAML library ------------------------------------------

def profile_lines():
    try:
        with open(os.path.join(data_root(), "profile.yaml"), "r",
                  encoding="utf-8", errors="replace") as fh:
            return fh.read().splitlines()
    except OSError:
        raise Unavailable("cannot read profile.yaml")


def top_block(lines, key):
    """The lines of one top-level `key:` block (the key line first), comments and blank
    lines dropped."""
    out = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if out:
            if not line[0].isspace() and not stripped.startswith("- "):
                break
            out.append(line.rstrip())
        elif re.match(r"^{}\s*:".format(re.escape(key)), line):
            out.append(line.rstrip())
    return out


def profile_hash(lines):
    """Changes whenever the job_search or location part of the profile changes."""
    text = "\n".join(top_block(lines, "job_search") + top_block(lines, "location"))
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


def exclude_keywords(lines):
    """job_search.exclude_title_keywords: flow ([a, b], possibly over several lines) or
    block style. Only a DIRECT child of job_search counts."""
    from db_rules import _split_flow_items, _yaml_scalar
    block = top_block(lines, "job_search")[1:]
    if not block:
        return []
    child = len(block[0]) - len(block[0].lstrip())
    for i, line in enumerate(block):
        m = re.match(r"^\s{%d}exclude_title_keywords\s*:\s*(.*)$" % child, line)
        if not m:
            continue
        inline = re.sub(r"(^|\s)#.*$", "", m.group(1)).strip()
        items = []
        if inline.startswith("["):
            j = i
            while "]" not in inline and j + 1 < len(block):
                j += 1
                inline += " " + re.sub(r"\s#.*$", "", block[j]).strip()
            if "]" not in inline:
                raise Unavailable("exclude_title_keywords is not readable")
            items = _split_flow_items(inline[1:inline.rindex("]")])
        elif inline:
            if inline not in ("null", "~"):
                raise Unavailable("exclude_title_keywords is not a list")
        else:
            for sub in block[i + 1:]:
                indent = len(sub) - len(sub.lstrip())
                if indent < child or not sub.strip().startswith("- "):
                    break
                items.append(re.sub(r"\s#.*$", "", sub.strip()[2:]))
        values = [_yaml_scalar(item) for item in items]
        return [v.strip() for v in values if v and v.strip()]
    return []


def title_keyword(title, keywords):
    """The first keyword found in title as a whole word, any case; else None."""
    for keyword in keywords:
        if re.search(r"(?<!\w){}(?!\w)".format(re.escape(keyword)), title, re.IGNORECASE):
            return keyword
    return None


# --- cards ------------------------------------------------------------------------

def _clean(value, limit=200):
    text = "" if value is None else str(value)
    return re.sub(r"\s+", " ", text.replace("|", "/")).strip()[:limit]


def load_cards(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
        if isinstance(data, str):   # the page script returned JSON.stringify(...)
            data = json.loads(data)
    except (OSError, ValueError):
        raise Unavailable("cannot read the cards file")
    if not isinstance(data, list) or not data:
        raise Unavailable("the cards file holds no list of cards")
    cards, seen = [], set()
    for item in data:
        if not isinstance(item, dict):
            continue
        card = {key: _clean(item.get(key)) for key in ("job_id", "title", "company",
                                                       "location")}
        card["url"] = _clean(item.get("url"), 500)
        if not card["job_id"]:
            m = re.search(r"/jobs/view/(?:[^/?#]*-)?(\d+)", card["url"])
            card["job_id"] = m.group(1) if m else ""
        if card["job_id"]:
            if card["job_id"] in seen:
                continue
            seen.add(card["job_id"])
        cards.append(card)
    if not cards:
        raise Unavailable("the cards file holds no list of cards")
    return cards


# --- the scan ----------------------------------------------------------------------

def open_db():
    import db_rules
    path = os.path.join(data_root(), "applications.db")
    if not os.path.exists(path):
        # A first run: no rows yet, the blocklist still applies.
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE applications (job_id, company, title, status, "
                     "outcome, applied_at)")
        conn.execute("CREATE TABLE application_events (job_id, event_type, event_at)")
        return conn
    conn = db_rules.connect_applications_ro(path)
    if conn is None:
        raise Unavailable("cannot read applications.db")
    return conn


def rule_code(message):
    for marker, code in _RULE_MARKERS:
        if marker in message:
            return code
    return "other"


def memory_skips(ph):
    """{job_id: (code, at)} — the worker's LATEST word on a job is one of the memory
    codes, less than 14 days old, under the same job_search + location settings."""
    since = utc_before(days=MEMORY_DAYS)
    latest = {}
    for item in read_ledger():
        if item.get("by") == "worker" and item.get("job_id"):
            latest[str(item["job_id"])] = item
    return {job_id: (item.get("code"), str(item.get("at") or ""))
            for job_id, item in latest.items()
            if item.get("verdict") == "skip" and item.get("code") in MEMORY_CODES
            and item.get("ph") == ph and str(item.get("at") or "") >= since}


def judge(cards):
    """Set card["scan"] = {"code": "" (open it) or a skip code, "reason": ...}."""
    import db_rules
    lines = profile_lines()
    keywords = exclude_keywords(lines)
    memory = memory_skips(profile_hash(lines))
    profile = os.path.join(data_root(), "profile.yaml")
    config = os.path.join(data_root(), "run_config.txt")
    conn = open_db()
    try:
        for card in cards:
            code, reason = "", ""
            message = db_rules.row_denials(conn, card, profile, config)
            if message:
                code = rule_code(message)
                reason = "rule check: " + code
            if not code:
                word = title_keyword(card["title"], keywords)
                if word:
                    code, reason = "title_excluded", "title contains '{}'".format(word)
            if not code and card["job_id"] in memory:
                code, at = memory[card["job_id"]]
                reason = "skipped on {} with the same settings".format(at[:10])
            card["scan"] = {"code": code, "reason": reason}
    finally:
        conn.close()


def ledger_entry(card, query, page, code, reason, close, by, ph):
    return {"v": 1, "at": now_utc(), "round": round_id(), "query": query, "page": page,
            "job_id": card.get("job_id", ""), "url": card.get("url", ""),
            "title": card.get("title", ""), "company": card.get("company", ""),
            "location": card.get("location", ""),
            "verdict": "match" if code == MATCH else "skip", "code": code,
            "reason": reason, "close": close, "by": by, "ph": ph}


def _seen_keys(rnd):
    return {(str(i.get("query")), str(i.get("page")), str(i.get("job_id")),
             i.get("code"), i.get("by"))
            for i in read_ledger() if i.get("round") == rnd}


def cmd_page(args):
    cards = load_cards(args.cards_file)
    mode = scan_mode()
    rnd = round_id()
    store = read_json(pages_path(rnd))
    key = "{}:{}".format(args.query, args.page)
    before = {c.get("job_id"): c for c in store.get(key, []) if c.get("job_id")}
    store[key] = cards
    write_json(pages_path(rnd), store)   # remembered first: `done` needs the titles
    if mode == "off":
        print("SCAN: off — evaluate every card as usual")
        return
    judge(cards)
    if mode == "compare":
        # A page scanned twice keeps its FIRST verdicts: after an apply the same card
        # reads "already applied", which is not what the scan would have skipped.
        for card in cards:
            old = before.get(card["job_id"], {}).get("scan")
            if old:
                card["scan"] = old
        write_json(pages_path(rnd), store)
        print("SCAN: recorded {} cards (compare only) — evaluate every card as "
              "usual".format(len(cards)))
        return
    write_json(pages_path(rnd), store)
    skipped = [c for c in cards if c["scan"]["code"]]
    opened = [c for c in cards if not c["scan"]["code"]]
    ph = profile_hash(profile_lines())
    seen = _seen_keys(rnd)
    append_ledger([
        ledger_entry(c, args.query, args.page, c["scan"]["code"], c["scan"]["reason"],
                     c["scan"]["code"] in CLOSE_BY_DEFAULT, "scan", ph)
        for c in skipped
        if (str(args.query), str(args.page), c["job_id"], c["scan"]["code"], "scan")
        not in seen])
    print("SCAN: {} cards — open these {}:".format(len(cards), len(opened)))
    for card in opened:
        print(" | ".join((card["job_id"] or "(no job id)", card["title"],
                          card["company"], card["location"])))
    counts = {}
    for card in skipped:
        counts[card["scan"]["code"]] = counts.get(card["scan"]["code"], 0) + 1
    why = ", ".join("{} {}".format(code, counts[code]) for code in CODES if code in counts)
    print("SCAN: skipped {}{}".format(len(skipped), " — " + why if why else ""))


# --- done --------------------------------------------------------------------------

def parse_decision(line):
    """(job_id, code, reason, close) from `job_id|code|reason[|close]`, or None."""
    parts = line.strip().split("|", 2)
    if len(parts) < 2:
        return None
    job_id = parts[0].strip()
    code = parts[1].strip().lower()
    if not re.match(r"^[A-Za-z0-9_-]+$", job_id) or not code:
        return None
    if code != MATCH and code not in CODES:
        code = "other"
    reason = parts[2].strip() if len(parts) == 3 else ""
    said = None
    head, sep, tail = reason.rpartition("|")
    flag = (tail if sep else reason).strip().lower()
    if flag in ("close", "true", "false") and (sep or flag == "close"):
        said = flag != "false"
        reason = head.strip()
    close = False if code == MATCH or code in NEVER_CLOSE else (code in CLOSE_BY_DEFAULT if said is None else said)
    return job_id, code, re.sub(r"\s+", " ", reason).strip()[:300], close


def empty_streak(rnd, query, page, matched):
    """Record this page and return how many pages in a row, ending here, had no match.
    A page that was never reported breaks the row."""
    state = read_json(streak_path(rnd))
    pages = state.get(str(query), {})
    if rnd == "manual":
        since = utc_before(hours=MANUAL_STREAK_HOURS)
        pages = {p: v for p, v in pages.items() if v.get("at", "") >= since}
    had = pages.get(str(page), {}).get("matched", False)
    pages[str(page)] = {"matched": matched or had, "at": now_utc()}
    state[str(query)] = pages
    write_json(streak_path(rnd), state)
    count, p = 0, page
    while str(p) in pages and not pages[str(p)]["matched"]:
        count += 1
        p -= 1
    return count


def cmd_done(args):
    raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    lines = [line for line in raw.split("\n")
             if line.strip() and not line.strip().startswith("#")]
    decisions = [d for d in (parse_decision(line) for line in lines) if d]
    bad = len(lines) - len(decisions)
    if lines and not decisions:
        print("NEXT PAGE")
        print("WARNING: no readable decision line (job_id|code|reason) — page not recorded")
        return
    rnd = round_id()
    warning = ""
    try:
        cards = read_json(pages_path(rnd)).get("{}:{}".format(args.query, args.page), [])
        by_id = {c.get("job_id"): c for c in cards if c.get("job_id")}
        try:
            ph = profile_hash(profile_lines())
        except Unavailable:
            ph = ""
        seen = _seen_keys(rnd)
        entries = []
        for job_id, code, reason, close in decisions:
            key = (str(args.query), str(args.page), job_id, code, "worker")
            if key in seen:
                continue
            seen.add(key)
            card = dict(by_id.get(job_id, {}), job_id=job_id)
            entries.append(ledger_entry(card, args.query, args.page, code, reason, close,
                                        "worker", ph))
        append_ledger(entries)
    except Exception as exc:  # noqa: BLE001 - the early stop still works without the ledger
        warning = "WARNING: decisions not recorded ({})".format(_reason(exc))
    empty = empty_streak(rnd, args.query, args.page,
                         any(d[1] == MATCH for d in decisions))
    limit = stop_after()
    if limit and empty >= limit:
        print("STOP QUERY: {} pages in a row without a match".format(empty))
    else:
        print("NEXT PAGE")
    if bad:
        print("WARNING: {} unreadable decision line(s) ignored".format(bad))
    if warning:
        print(warning)


# --- report ------------------------------------------------------------------------

def cmd_report(args):
    folder = os.path.join(decisions_dir(), "pages")
    try:
        names = sorted(n for n in os.listdir(folder) if n.endswith(".json"))
    except OSError:
        names = []
    if args.round:
        names = [n for n in names if n == _safe_name(args.round) + ".json"]
    worker = {}
    for item in read_ledger():
        if item.get("by") == "worker":
            key = (_safe_name(str(item.get("round"))),
                   "{}:{}".format(item.get("query"), item.get("page")),
                   str(item.get("job_id")))
            worker.setdefault(key, []).append(item.get("code"))
    scanned = skips = judged = both_skip = both_open = only_worker = 0
    wrong = []
    for name in names:
        rnd = name[:-len(".json")]
        for page, cards in read_json(os.path.join(folder, name)).items():
            for card in cards:
                scan = card.get("scan")
                if not scan:
                    continue
                scanned += 1
                skips += bool(scan["code"])
                codes = worker.get((rnd, page, card.get("job_id")))
                if not codes:
                    continue
                judged += 1
                matched = any(c == MATCH or c in AFTER_GATE_CODES for c in codes)
                if scan["code"] and matched:
                    wrong.append("  {} | {} | {} | scan: {} | round {}".format(
                        card.get("job_id"), card.get("title"), card.get("company"),
                        scan["code"], rnd))
                elif scan["code"]:
                    both_skip += 1
                elif matched:
                    both_open += 1
                else:
                    only_worker += 1
    print("rounds: {}".format(len(names)))
    print("cards scanned: {} (scan would skip {})".format(scanned, skips))
    print("cards the worker also judged: {}".format(judged))
    print("  both skip: {}".format(both_skip))
    print("  both open: {}".format(both_open))
    print("  scan open, worker skipped: {}".format(only_worker))
    print("scan would have skipped, worker matched: {}".format(len(wrong)))
    for line in wrong:
        print(line)


# --------------------------------------------------------------------------------------

def _reason(exc):
    text = str(exc) if isinstance(exc, Unavailable) else "{}: {}".format(
        type(exc).__name__, exc)
    return re.sub(r"\s+", " ", text).strip()[:160]


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Unavailable("bad arguments: " + message)


def build_parser():
    parser = _Parser(prog="cards.py", description="Card scan and decisions ledger.")
    commands = parser.add_subparsers(dest="cmd", required=True, parser_class=_Parser)
    page = commands.add_parser("page", help="scan the cards of one results page")
    done = commands.add_parser("done", help="record one page's decisions (stdin)")
    for sp in (page, done):
        sp.add_argument("--query", type=int, required=True)
        sp.add_argument("--page", type=int, required=True)
    page.add_argument("--cards-file", required=True)
    report = commands.add_parser("report", help="scan vs worker agreement")
    report.add_argument("--round")
    return parser


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):   # titles with umlauts under a C locale
            stream.reconfigure(encoding="utf-8", errors="replace")
    command = argv[0] if argv else ""
    try:
        args = build_parser().parse_args(argv)
        {"page": cmd_page, "done": cmd_done, "report": cmd_report}[args.cmd](args)
    except Exception as exc:  # noqa: BLE001 - fail soft, always
        if command == "done":
            print("NEXT PAGE")
            print("WARNING: page not recorded ({})".format(_reason(exc)))
        elif command == "report":
            print("REPORT: unavailable ({})".format(_reason(exc)))
        else:
            print("SCAN: unavailable ({}) — evaluate every card as usual".format(
                _reason(exc)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
