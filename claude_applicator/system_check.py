#!/usr/bin/env python3
"""system_check.py — SYSCHECK-001: the program checks its own foundations.

Run by the tower (web) at app start — no AI, no network beyond what npx/uvx need
to resolve the pinned MCP servers, and NOTHING is written: the database is opened
READ-ONLY, the Playwright server gets a private temp output dir (removed after),
and the sqlite server is never started against a missing database (it would
create one). Born from TL-013: the sqlite MCP server was dead for weeks (uvx
pulled an unpinned pydantic that broke mcp 1.6.0) and nobody knew — this check
makes that visible in one JSON answer, quickly, on any Mac.

Checks ({"id", "ok", "detail"} in this order):
  database      the applications database: opened read-only
                (sqlite3.connect("file:<path>?mode=ro", uri=True)), PRAGMA
                quick_check, the applications table present, row count.
                Missing file => ok false "no database at <path>"; the file is
                NEVER created.
  browser_tool  the pinned Playwright MCP server from claude_applicator/.mcp.json
                (same resolution as browser_selftest.py, through mcp_probe):
                initialize + tools/list ONLY — no Chrome needed, no snapshot —
                and the five browser_* tools the worker needs present.
  database_tool the pinned sqlite MCP server from .mcp.json (--db-path pointed at
                the same database): initialize + tools/list (read_query,
                write_query, list_tables required) + tools/call list_tables (the
                ONLY database call, read-only).

The browser and database server probes run in PARALLEL threads, each bounded by
the overall --timeout; a timed-out server is killed as a process group and the
timeout is reported in that check's detail.

Contract: prints ONE JSON object on stdout and ALWAYS exits 0 (never raises):
  {"at": "<ISO local>", "ok": <bool>, "checks": [
     {"id": "database",      "ok": true|null, "detail": "..."},
     {"id": "browser_tool",  "ok": true|null, "detail": "..."},
     {"id": "database_tool", "ok": true|null, "detail": "..."}]}
ok null = skipped (no database path: neither JOBAPPLY_DATA nor --db — the
database_tool probe has nothing to point at; the browser server is still
checked). Overall ok = every non-skipped check passed.

CLI: system_check.py [--timeout 60] [--db PATH]
DB path default: $JOBAPPLY_DATA/applications.db.
Test overrides (fake MCP servers in the tests, never real npx/uvx there):
  JOBAPPLY_SYSCHECK_PLAYWRIGHT_CMD / JOBAPPLY_SYSCHECK_SQLITE_CMD = a JSON array
  argv replacing the .mcp.json command (the --db-path substitution still applies
  when the override carries a --db-path token; JOBAPPLY_BROWSER_SELFTEST_CMD
  keeps working for the self-test's playwright server).

Stdlib only, Python 3.9+, no bash, no shell.
"""
import argparse
import datetime
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading

import mcp_probe
from mcp_probe import (
    MCPClient,
    content_texts,
    error_text,
    handshake,
    one_line,
    tools_names,
    with_stderr,
)

CLIENT_NAME = "jobapply-syscheck"
PLAYWRIGHT_ENV_OVERRIDE = "JOBAPPLY_SYSCHECK_PLAYWRIGHT_CMD"
SQLITE_ENV_OVERRIDE = "JOBAPPLY_SYSCHECK_SQLITE_CMD"
# The browser tools the worker needs to drive the user's Chrome (BROWSER-001).
BROWSER_REQUIRED = [
    "browser_navigate",
    "browser_snapshot",
    "browser_click",
    "browser_type",
    "browser_tabs",
]
# The database tools the worker reads the applications database through.
SQLITE_REQUIRED = ["read_query", "write_query", "list_tables"]
DETAIL_MAX = 200
JOIN_GRACE_S = 5  # extra seconds the main thread waits before declaring a check wedged


def resolve_db_path(explicit_db):
    """--db wins; else $JOBAPPLY_DATA/applications.db; else None (= skipped)."""
    if explicit_db:
        return os.path.abspath(explicit_db)
    data_root = (os.environ.get("JOBAPPLY_DATA") or "").strip()
    if not data_root:
        return None
    return os.path.abspath(os.path.join(data_root, "applications.db"))


# ---------------------------------------------------------------- the database check

def check_database(db_path):
    """Read-only look at the applications database: (ok, detail), ok = True|False."""
    if not os.path.exists(db_path):
        return False, "no database at %s" % db_path
    try:
        con = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    except sqlite3.Error as exc:
        return False, "cannot open read-only: %s" % one_line(exc, DETAIL_MAX)
    try:
        try:
            rows = con.execute("PRAGMA quick_check").fetchall()
        except sqlite3.DatabaseError as exc:
            return False, "not a readable SQLite database: %s" % one_line(exc, DETAIL_MAX)
        verdict = rows[0][0] if rows and rows[0] else ""
        if verdict != "ok":
            return False, "quick_check: %s" % one_line(verdict, DETAIL_MAX)
        have = con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='applications'"
        ).fetchone()
        if not have:
            return False, "table applications is missing"
        count = con.execute("SELECT COUNT(*) FROM applications").fetchone()[0]
        return True, "ok — %d application%s" % (count, "" if count == 1 else "s")
    except sqlite3.Error as exc:
        return False, "database error: %s" % one_line(exc, DETAIL_MAX)
    finally:
        try:
            con.close()
        except Exception:
            pass


def count_tables_read_only(db_path):
    """User-table count for the database_tool detail — read straight from the
    file the server reads (mode=ro), NOT from the server's answer text."""
    try:
        con = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    except sqlite3.Error:
        return None
    try:
        row = con.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return None
    finally:
        try:
            con.close()
        except Exception:
            pass


# ---------------------------------------------------------------- the server probes

def _probe_server(argv, holder, timeout_s, required_label, required):
    """Shared MCP probe: handshake, tools/list, required tools. Returns
    (ok, detail, names, client) — ok False on any problem (the caller owns the
    client kill via holder; see check_*)."""
    client = MCPClient(argv, timeout_s)
    holder["client"] = client
    try:
        err = client.start()
        if err:
            return False, err, [], client
        msg, err = handshake(client, 1, CLIENT_NAME)
        if err:
            return False, with_stderr(err, client), [], client
        if isinstance(msg.get("error"), dict):
            return False, with_stderr("initialize error: %s" % error_text(msg), client), [], client

        msg, err = client.request(2, "tools/list", {})
        if err:
            return False, with_stderr(err, client), [], client
        if isinstance(msg.get("error"), dict):
            return False, with_stderr("tools/list error: %s" % error_text(msg), client), [], client
        names = tools_names(msg)
        if names is None:
            return False, with_stderr("tools/list returned no tools array", client), [], client
        missing = [name for name in required if name not in names]
        if missing:
            return (False,
                    with_stderr("missing %s tools: %s" % (required_label, ", ".join(missing)),
                                client),
                    names, client)
        return True, "", names, client
    except Exception as exc:  # the thread wrapper also guards this; belt and braces
        return False, "internal error: %s" % one_line(exc, DETAIL_MAX), [], client


def check_browser_tool(holder, timeout_s, port):
    """The pinned Playwright MCP: initialize + tools/list ONLY (no Chrome needed,
    no snapshot). Returns (ok, detail)."""
    argv, err = mcp_probe.resolve_server_command(None, "playwright", PLAYWRIGHT_ENV_OVERRIDE)
    if err:
        return False, "config: %s" % err
    # A private output dir: the real server would otherwise point --output-dir at
    # $JOBAPPLY_DATA/output — and this check must never write into the user's data.
    output_dir = tempfile.mkdtemp(prefix="jobapply-syscheck-out.")
    try:
        argv = mcp_probe.substitute_tokens(argv, port, output_dir)
        ok, detail, names, _client = _probe_server(
            argv, holder, timeout_s, "browser", BROWSER_REQUIRED)
        if not ok:
            return False, detail
        return True, "ok — %d tools" % len(names)
    finally:
        client = holder.get("client")
        if client is not None:
            client.shutdown()  # process-group kill, always, on every path
        shutil.rmtree(output_dir, ignore_errors=True)


def check_database_tool(holder, timeout_s, db_path):
    """The pinned sqlite MCP against the same database: tools/list + the
    read-only list_tables. Returns (ok, detail)."""
    if not os.path.isfile(db_path):
        # Never start the server against a missing file: mcp-server-sqlite would
        # CREATE an empty database there, and this check never writes.
        return False, "no database at %s" % db_path
    argv, err = mcp_probe.resolve_server_command(None, "sqlite", SQLITE_ENV_OVERRIDE)
    if err:
        return False, "config: %s" % err
    if mcp_probe.wants_db_path(argv):
        argv, err = mcp_probe.substitute_db_path(argv, db_path)
        if err:
            return False, "config: %s" % err
    ok, detail, names, client = _probe_server(
        argv, holder, timeout_s, "database", SQLITE_REQUIRED)
    try:
        if not ok:
            return False, detail
        # list_tables {} — the ONLY database call, read-only (never write_query,
        # never create_table).
        msg, err = client.request(3, "tools/call", {"name": "list_tables", "arguments": {}})
        if err:
            return False, with_stderr(err, client)
        if isinstance(msg.get("error"), dict):
            return False, with_stderr("list_tables error: %s" % error_text(msg), client)
        result = msg.get("result")
        if not isinstance(result, dict):
            return False, with_stderr("list_tables returned no result", client)
        if result.get("isError"):
            return False, with_stderr("list_tables isError: %s" % error_text(msg), client)
        if not content_texts(result).strip():
            return False, with_stderr("list_tables returned no text content", client)
    finally:
        if client is not None:
            client.shutdown()
    tables = count_tables_read_only(db_path)
    if tables is None:
        return True, "ok — %d tools" % len(names)
    return True, "ok — %d tools, %d table%s" % (len(names), tables,
                                                 "" if tables == 1 else "s")


# ---------------------------------------------------------------- the runner

def _run_check(name, fn, timeout_s, checks):
    """Run one check in a daemon thread with an overall timeout. The check
    registers its MCPClient on `holder` so the main thread can kill the child's
    process group even if the thread wedges outside the client's deadline."""
    holder = {}
    result = {}

    def run():
        try:
            ok, detail = fn(holder)
        except Exception as exc:  # never raise, whatever the check hits
            ok, detail = False, "internal error: %s" % one_line(exc, DETAIL_MAX)
        result["ok"] = ok
        result["detail"] = detail

    thread = threading.Thread(target=run, name="syscheck-%s" % name, daemon=True)
    thread.start()
    thread.join(timeout_s + JOIN_GRACE_S)
    if thread.is_alive():
        client = holder.get("client")
        if client is not None:
            client.shutdown()  # kill the process group no matter what
        result["ok"] = False
        result["detail"] = "timed out after %ds" % timeout_s
    checks.append({
        "id": name,
        "ok": result.get("ok"),
        "detail": one_line(result.get("detail", "internal error"), DETAIL_MAX),
    })


def _emit(payload):
    # ensure_ascii=False: the details are meant to be read ("ok — 302 applications");
    # stdout is UTF-8 everywhere this product runs, and even a UnicodeEncodeError
    # below is caught by the caller's fallback (the ASCII JSON contract stands).
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="system_check.py",
        description="SYSCHECK-001: one read-only JSON health answer for the app start.",
    )
    parser.add_argument("--timeout", type=int, default=60,
                        help="overall budget per server check in seconds (default 60)")
    parser.add_argument("--db", default=None,
                        help="path to applications.db (default $JOBAPPLY_DATA/applications.db)")
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        # the contract stands even for bad arguments: one JSON object, exit 0
        _emit({
            "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            "ok": False,
            "checks": [
                {"id": "database", "ok": None, "detail": "not run: bad arguments (see --help)"},
                {"id": "browser_tool", "ok": None, "detail": "not run: bad arguments (see --help)"},
                {"id": "database_tool", "ok": None, "detail": "not run: bad arguments (see --help)"},
            ],
        })
        return 0

    timeout_s = max(1, int(args.timeout))
    db_path = resolve_db_path(args.db)
    port = (os.environ.get("JOBAPPLY_CDP_PORT") or "").strip() or "9222"

    checks = []

    # 1) database — synchronous, fast, a local file read; nothing to time out.
    if db_path is None:
        checks.append({"id": "database", "ok": None,
                       "detail": "skipped — no JOBAPPLY_DATA and no --db"})
    else:
        try:
            ok, detail = check_database(db_path)
        except Exception as exc:  # the check itself must never crash the answer
            ok, detail = False, "internal error: %s" % one_line(exc, DETAIL_MAX)
        checks.append({"id": "database", "ok": ok, "detail": one_line(detail, DETAIL_MAX)})

    # 2) + 3) the two server probes in parallel threads, each under the overall timeout.
    if db_path is None:
        checks.append({"id": "database_tool", "ok": None,
                       "detail": "skipped — no JOBAPPLY_DATA and no --db"})
    _run_check("browser_tool",
               lambda holder: check_browser_tool(holder, timeout_s, port),
               timeout_s, checks)
    if db_path is not None:
        _run_check("database_tool",
                   lambda holder: check_database_tool(holder, timeout_s, db_path),
                   timeout_s, checks)

    # keep the contract order: database, browser_tool, database_tool
    by_id = {c["id"]: c for c in checks}
    ordered = [by_id[i] for i in ("database", "browser_tool", "database_tool") if i in by_id]
    real = [c for c in ordered if c["ok"] is not None]
    payload = {
        "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "ok": bool(real) and all(c["ok"] for c in real),
        "checks": ordered,
    }
    try:
        _emit(payload)
    except Exception:  # even the print must never take the process down non-zero
        try:
            sys.stdout.write(json.dumps({"at": "", "ok": False, "checks": []}) + "\n")
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
