#!/usr/bin/env python3
"""browser_selftest.py — BROWSER-001 Part B: deterministic browser + database self-test.

Run by the wrapper BEFORE every apply round (no AI involved). Proves that the two
pinned MCP servers from claude_applicator/.mcp.json can be launched and speak MCP
over stdio, expose the tools the worker needs, and work against the real browser
and database:

  - the Playwright MCP server can read the already-open tab via browser_snapshot
    (the rule this enforces: the application must use the Playwright tool, never
    a script — and if the tool does not work, the round must not start);
  - BROWSER-002 (TL-016): the tab the tool drives must be VISIBLE. After the
    snapshot proves the attach, ONE read-only browser_evaluate reads
    document.visibilityState of that tab; a hidden tab would get no animation
    frames from Chrome, so every browser_click in the round would time out —
    the self-test FAILS with a plain reason and the round does not start.
  - the sqlite MCP server (pydantic-pinned after TL-013, SYSCHECK-001) exposes
    its tools and answers the read-only list_tables against the user's database.

Contract (the wrapper greps the LAST stdout line):
    BROWSER_SELFTEST=ok tools=<n> db_tools=<m> page=<title or url, max 80 chars> -> exit 0
    BROWSER_SELFTEST=fail reason=<one line, max 200 chars>                       -> exit 1
A DATABASE failure says so in the reason: `... reason=database tool: <why>`.
Stdout carries no other lines. The script never raises; any internal error is
reported as a fail line with exit 1.

What it does (read-only against the browser and the database):
    1. resolves both pinned commands from claude_applicator/.mcp.json through
       mcp_probe (mcpServers.playwright / mcpServers.sqlite) so the versions have
       ONE source (today @playwright/mcp@0.0.80, mcp==1.6.0 + pydantic==2.11.9 on Python 3.12).
       ${JOBAPPLY_CDP_PORT:-9222} is substituted with --port, ${JOBAPPLY_DATA:-.}/output
       with a private temp dir, and ${JOBAPPLY_INIT_PAGE:-browser_front_init.js}
       (BROWSER-002) with the absolute init-page script (JOBAPPLY_INIT_PAGE env
       override wins) — a missing script file fails BEFORE the server starts.
       The sqlite --db-path becomes $JOBAPPLY_DATA/applications.db
       (no JOBAPPLY_DATA, or a missing database file: fail — the server would create
       an empty DB of its own, and the probe never lets that happen).
       Test overrides: JOBAPPLY_BROWSER_SELFTEST_CMD (playwright, existing) and
       JOBAPPLY_SYSCHECK_SQLITE_CMD (sqlite, shared with system_check.py) = a JSON
       array argv that replaces the .mcp.json command (substitutions still apply).
    2. speaks newline-delimited JSON-RPC over each child's stdio via mcp_probe:
       initialize (protocolVersion 2024-11-05) -> notifications/initialized ->
       tools/list -> read-only tools/call ONLY. Browser: browser_snapshot {} of the
       tab that is already open, then (BROWSER-002) browser_evaluate of
       document.visibilityState on the same tab — it NEVER navigates, clicks or
       types. Database: list_tables {} — it NEVER writes.
    3. browser pass = all five browser_* tools present (missing ones are named in
       the reason), no JSON-RPC error, not isError, some text content; the page
       title/URL is read from the snapshot text when present (`page=-` when not);
       document.visibilityState of the tool's tab reads `visible` — anything else
       fails (hidden: the plain BROWSER-002 reason; unreadable: fail closed).
       WAKE-001 (2026-12-15): before a hidden tab fails, up to 3 recovery tries
       (browser_recover.py: wake the display, window normal + parked on the
       primary screen, tab activated over CDP), each followed by a fresh
       visibility read through the same tool; recovered -> the ok line carries
       `recovered=<tries>` before `page=`, and the report lists every try.
       Database pass = read_query, write_query, list_tables all present and
       list_tables answered without error.
    4. an overall --timeout (default 120 s: the first npx/uvx run downloads the
       package) bounds EACH server probe; each child is always SIGKILLed as a
       process group on exit and its stderr tail feeds the failure reason
       (--report PATH appends a short markdown section naming BOTH results,
       best effort).

Stdlib only, Python 3.9+, no bash, no shell.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

import mcp_probe
from mcp_probe import (  # noqa: F401  (re-exported for the tests)
    MCPClient,
    content_texts,
    error_text,
    handshake,
    one_line,
    tools_names,
    with_stderr,
)

PROTOCOL_VERSION = mcp_probe.PROTOCOL_VERSION
CLIENT_NAME = "jobapply-selftest"
CLIENT_VERSION = mcp_probe.CLIENT_VERSION
# The tools the worker needs to drive the browser through Playwright, never a script.
REQUIRED_TOOLS = [
    "browser_snapshot",
    "browser_navigate",
    "browser_click",
    "browser_type",
    "browser_tabs",
]
# The sqlite tools the worker reads the applications database through (SYSCHECK-001,
# after TL-013 proved the server can die on an unpinned dependency with no symptom
# a probe would see).
SQLITE_REQUIRED_TOOLS = ["read_query", "write_query", "list_tables"]
SQLITE_ENV_OVERRIDE = "JOBAPPLY_SYSCHECK_SQLITE_CMD"
REASON_MAX = mcp_probe.REASON_MAX
PAGE_MAX = 80
# BROWSER-002: the one plain reason a hidden tab fails with (TL-016: clicks time
# out on a hidden page — no animation frames, the "stable" check never passes).
HIDDEN_REASON = "The browser tab the AI would use is hidden behind another tab or window."
# WAKE-001 (2026-12-15): a hidden tab is no longer the end of the round. Up to
# RECOVER_TRIES times, browser_recover.py wakes the display, sets the window normal,
# parks it on the primary screen and activates the tab; then the visibility is read
# AGAIN through the same Playwright tool. Knobs (tests): JOBAPPLY_BROWSER_RECOVER_TRIES,
# JOBAPPLY_BROWSER_RECOVER_WAIT (seconds after each try), JOBAPPLY_BROWSER_RECOVER_CMD
# (JSON argv replacing `python3 browser_recover.py`; --port/--url are appended).
RECOVER_TRIES = 3
RECOVER_WAIT_S = 5.0
RECOVER_TIMEOUT_S = 40


# Kept as a module alias: the reason helpers historically lived here.
_one_line = one_line


# ---------------------------------------------------------------- command resolution

def resolve_command(mcp_json_path=None):
    """The pinned Playwright command: (argv | None, error | None). Env override
    JOBAPPLY_BROWSER_SELFTEST_CMD wins over .mcp.json. Pure parsing."""
    return mcp_probe.resolve_server_command(
        mcp_json_path, "playwright", "JOBAPPLY_BROWSER_SELFTEST_CMD")


def resolve_sqlite_command(mcp_json_path=None):
    """The pinned sqlite command: (argv | None, error | None). Env override
    JOBAPPLY_SYSCHECK_SQLITE_CMD wins over .mcp.json. Pure parsing."""
    return mcp_probe.resolve_server_command(mcp_json_path, "sqlite", SQLITE_ENV_OVERRIDE)


def substitute_argv(argv, port, output_dir):
    """Substitute the ${...} placeholders the pinned .mcp.json carries (port,
    output dir, and the BROWSER-002 init-page script, resolved absolute)."""
    return mcp_probe.substitute_tokens(argv, port, output_dir)


def playwright_version_token(argv):
    """Best-effort 'name@version' token from the argv, e.g. @playwright/mcp@0.0.80."""
    for arg in argv:
        if "@playwright/mcp@" in arg:
            return arg
    return None


def sqlite_version_token(argv):
    """Best-effort versioned token from the sqlite argv (mcp-server-sqlite via uvx)."""
    for arg in argv:
        if "mcp-server-sqlite" in arg or arg == "uvx":
            return arg
    return argv[0] if argv else None


# ---------------------------------------------------------------- visibility

def parse_visibility(text):
    """document.visibilityState from a browser_evaluate reply: the value inside
    the '### Result' section when present (a quoted JSON string), else the whole
    text. None when the reply names no known state (fail closed upstream)."""
    body = text.split("### Result", 1)[1] if "### Result" in text else text
    body = body.split("###", 1)[0].strip().strip('"').strip("'").strip().lower()
    return body if body in ("visible", "hidden") else None


# ---------------------------------------------------------------- WAKE-001 recovery

def _env_number(name, default, cast):
    try:
        return cast(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def recover_command(port, url):
    """argv of the recovery helper (env override = a JSON array, for the tests)."""
    raw = os.environ.get("JOBAPPLY_BROWSER_RECOVER_CMD")
    if raw:
        try:
            argv = json.loads(raw)
        except ValueError:
            argv = None
        if not (isinstance(argv, list) and argv and all(isinstance(a, str) for a in argv)):
            return None
    else:
        here = os.path.dirname(os.path.abspath(__file__))
        argv = [sys.executable or "python3", os.path.join(here, "browser_recover.py")]
    argv = list(argv) + ["--port", str(port)]
    if url:
        argv += ["--url", url]
    return argv


def run_recover(port, url):
    """One recovery try: the helper's one-line JSON diagnosis as a dict (never raises)."""
    argv = recover_command(port, url)
    if argv is None:
        return {"ok": False, "error": "JOBAPPLY_BROWSER_RECOVER_CMD is not a JSON argv"}
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=RECOVER_TIMEOUT_S)
    except Exception as exc:
        return {"ok": False, "error": "recovery helper: %s" % one_line(exc, 120)}
    lines = [l for l in (proc.stdout or "").splitlines() if l.strip()]
    try:
        diag = json.loads(lines[-1]) if lines else {}
    except ValueError:
        diag = {}
    if not isinstance(diag, dict) or not diag:
        diag = {"ok": False, "error": "recovery helper printed no diagnosis (rc=%s) %s"
                % (proc.returncode, one_line(proc.stderr or "", 100))}
    return diag


def describe_recovery(diag):
    """One short report line from a recovery diagnosis."""
    parts = []
    for key in ("visibility_after", "ok", "locked", "displays", "display_woken", "pages"):
        if key in diag:
            parts.append("%s=%s" % (key, diag[key]))
    for key in ("window_before", "window_after"):
        w = diag.get(key)
        if isinstance(w, dict):
            parts.append("%s=%s@%s,%s %sx%s" % (key, w.get("windowState"), w.get("left"),
                                                w.get("top"), w.get("width"), w.get("height")))
    if diag.get("error"):
        parts.append("error=%s" % one_line(diag["error"], 120))
    return " ".join(parts)


def extract_url(snapshot_text):
    """The page URL from the snapshot text, or None."""
    match = re.search(r"Page URL:\s*(\S+)", snapshot_text or "")
    return match.group(1).strip() if match else None


# ---------------------------------------------------------------- snapshot helpers

def extract_page(snapshot_text):
    """Best-effort page title (preferred) or URL from the snapshot text."""
    title = None
    url = None
    match = re.search(r"Page Title:\s*(.+)", snapshot_text)
    if match:
        title = match.group(1).strip()
    match = re.search(r"Page URL:\s*(\S+)", snapshot_text)
    if match:
        url = match.group(1).strip()
    if not (title or url):
        match = re.search(r"\[[^\]]*\]\((https?://[^)\s]+)\)", snapshot_text)
        if match:
            url = match.group(1)
    page = title or url or "-"
    return one_line(page, PAGE_MAX)


# ---------------------------------------------------------------- report

def write_report(path, ok, tools_count, missing, reason, page, stderr_lines,
                 version_tok, db_tools=None, db_reason=None,
                 visibility=None, init_page=None, recovery=None):
    """Append one markdown section naming BOTH probes; best effort (errors ignored)."""
    try:
        lines = ["## Browser self-test %s" % time.strftime("%H:%M:%S")]
        if version_tok:
            lines.append("- mcp: `%s`" % version_tok)
        if init_page:
            lines.append("- init-page: %s" % init_page)
        lines.append("- result: %s" % ("ok" if ok else "fail"))
        lines.append(
            "- tools: %d%s" % (tools_count, (" (missing: %s)" % ", ".join(missing)) if missing else "")
        )
        if db_tools is not None:
            lines.append("- db tools: %d" % db_tools)
        if db_reason:
            lines.append("- db reason: %s" % db_reason)
        if visibility:
            lines.append("- tab visibility: %s" % visibility)
        for n, diag in enumerate(recovery or [], 1):
            lines.append("- recovery try %d (WAKE-001): %s" % (n, describe_recovery(diag)))
        if ok:
            lines.append("- page: %s" % page)
        else:
            lines.append("- reason: %s" % reason)
        tail = [l for l in stderr_lines if l.strip()][-mcp_probe.STDERR_TAIL_LINES:]
        lines.append("- stderr tail:")
        if tail:
            lines.extend("    %s" % l for l in tail)
        else:
            lines.append("    (empty)")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n\n")
    except OSError:
        pass  # the stdout contract must stand even when the report cannot be written


# ---------------------------------------------------------------- the browser run

def run_selftest(port, timeout_s, mcp_json_path=None):
    """The browser half. Returns (ok, reason, info) with
    info = {"tools", "missing", "page", "stderr", "version", "visibility", "init_page"}."""
    info = {"tools": 0, "missing": [], "page": "-", "stderr": [], "version": None,
            "visibility": None, "init_page": None, "recovery": []}
    argv, err = resolve_command(mcp_json_path)
    if err:
        return False, "config: %s" % err, info
    info["version"] = playwright_version_token(argv)

    # BROWSER-002: the init-page script must exist BEFORE the server starts —
    # the token is substituted with this absolute path (env override wins), and
    # a missing file would make every page attach fail inside the server.
    init_page = mcp_probe.init_page_path()
    if not os.path.isfile(init_page):
        return False, "no init-page script at %s" % init_page, info
    info["init_page"] = init_page

    output_dir = tempfile.mkdtemp(prefix="jobapply-selftest-out.")
    client = None
    try:
        argv = substitute_argv(argv, port, output_dir)
        client = MCPClient(argv, timeout_s)
        err = client.start()
        if err:
            return False, err, info

        # 1) initialize handshake
        msg, err = handshake(client, 1, CLIENT_NAME)
        if err:
            return False, with_stderr(err, client), info
        if isinstance(msg.get("error"), dict):
            return False, with_stderr("initialize error: %s" % error_text(msg), client), info

        # 2) tools/list — the worker needs all five browser tools
        msg, err = client.request(2, "tools/list", {})
        if err:
            return False, with_stderr(err, client), info
        if isinstance(msg.get("error"), dict):
            return False, with_stderr("tools/list error: %s" % error_text(msg), client), info
        names = tools_names(msg)
        if names is None:
            return False, with_stderr("tools/list returned no tools array", client), info
        info["tools"] = len(names)
        info["missing"] = [name for name in REQUIRED_TOOLS if name not in names]
        if info["missing"]:
            return (
                False,
                with_stderr("missing tools: %s" % ", ".join(info["missing"]), client),
                info,
            )

        # 3) tools/call browser_snapshot {} — the ONLY browser call: read the
        #    tab that is already open. NEVER navigate, click or type here.
        msg, err = client.request(3, "tools/call", {"name": "browser_snapshot", "arguments": {}})
        if err:
            return False, with_stderr(err, client), info
        if isinstance(msg.get("error"), dict):
            return False, with_stderr("browser_snapshot error: %s" % error_text(msg), client), info
        result = msg.get("result")
        if not isinstance(result, dict):
            return False, with_stderr("browser_snapshot returned no result", client), info
        if result.get("isError"):
            return False, with_stderr("browser_snapshot isError: %s" % error_text(msg), client), info
        text = content_texts(result)
        if not text.strip():
            return False, with_stderr("browser_snapshot returned no text content", client), info
        info["page"] = extract_page(text)
        page_url = extract_url(text)

        # 4) BROWSER-002 (TL-016): the tab the tool drives must be VISIBLE — a
        #    hidden page gets no animation frames from Chrome, so every
        #    browser_click in the round would time out. ONE read-only
        #    browser_evaluate of document.visibilityState on the SAME tab.
        def read_visibility(req_id):
            msg, err = client.request(
                req_id, "tools/call",
                {"name": "browser_evaluate",
                 "arguments": {"function": "() => document.visibilityState"}})
            if err:
                return None, with_stderr(err, client)
            if isinstance(msg.get("error"), dict):
                return None, with_stderr("browser_evaluate error: %s" % error_text(msg), client)
            result = msg.get("result")
            if not isinstance(result, dict):
                return None, with_stderr("browser_evaluate returned no result", client)
            if result.get("isError"):
                return None, with_stderr("browser_evaluate isError: %s" % error_text(msg), client)
            text = content_texts(result)
            visibility = parse_visibility(text)
            if visibility is None:
                return None, with_stderr(
                    "browser_evaluate: tab visibility unreadable (%s)" % one_line(text, 80), client)
            return visibility, None

        visibility, err = read_visibility(4)
        if err:
            return False, err, info
        info["visibility"] = visibility
        if visibility == "hidden":
            # WAKE-001: try to bring the tab back before giving up on the round.
            tries = _env_number("JOBAPPLY_BROWSER_RECOVER_TRIES", RECOVER_TRIES, int)
            wait_s = _env_number("JOBAPPLY_BROWSER_RECOVER_WAIT", RECOVER_WAIT_S, float)
            for n in range(1, max(0, tries) + 1):
                diag = run_recover(port, page_url)
                if wait_s > 0:
                    time.sleep(wait_s)
                again, err = read_visibility(10 + n)
                diag["visibility_after"] = again if again else "unreadable"
                info["recovery"].append(diag)
                if again == "visible":
                    info["visibility"] = "visible (was hidden; recovered on try %d)" % n
                    break
            else:
                return False, HIDDEN_REASON, info

        info["stderr"] = client.stderr_tail()
        return True, "", info
    finally:
        if client is not None:
            client.shutdown()
            info["stderr"] = client.stderr_tail()
        shutil.rmtree(output_dir, ignore_errors=True)


# ---------------------------------------------------------------- the database run

def db_path_from_env():
    """$JOBAPPLY_DATA/applications.db — None when no data root is set."""
    data_root = os.environ.get("JOBAPPLY_DATA") or ""
    if not data_root.strip():
        return None
    return os.path.join(data_root, "applications.db")


def run_db_check(db_path, timeout_s, mcp_json_path=None):
    """The sqlite half (SYSCHECK-001): tools/list + the read-only list_tables
    against the user's database. Returns (ok, reason, db_tools).
    The server is NEVER started against a missing database file (it would create
    one), and it is NEVER asked to write."""
    info_tools = 0
    if not db_path:
        return False, "no JOBAPPLY_DATA — no database path to check", info_tools
    if not os.path.isfile(db_path):
        return False, "no database at %s" % db_path, info_tools
    argv, err = resolve_sqlite_command(mcp_json_path)
    if err:
        return False, "config: %s" % err, info_tools
    if mcp_probe.wants_db_path(argv):
        argv, err = mcp_probe.substitute_db_path(argv, db_path)
        if err:
            return False, "config: %s" % err, info_tools

    client = None
    try:
        client = MCPClient(argv, timeout_s)
        err = client.start()
        if err:
            return False, err, info_tools

        msg, err = handshake(client, 1, CLIENT_NAME)
        if err:
            return False, with_stderr(err, client), info_tools
        if isinstance(msg.get("error"), dict):
            return False, with_stderr("initialize error: %s" % error_text(msg), client), info_tools

        msg, err = client.request(2, "tools/list", {})
        if err:
            return False, with_stderr(err, client), info_tools
        if isinstance(msg.get("error"), dict):
            return False, with_stderr("tools/list error: %s" % error_text(msg), client), info_tools
        names = tools_names(msg)
        if names is None:
            return False, with_stderr("tools/list returned no tools array", client), info_tools
        info_tools = len(names)
        missing = [name for name in SQLITE_REQUIRED_TOOLS if name not in names]
        if missing:
            return (
                False,
                with_stderr("missing tools: %s" % ", ".join(missing), client),
                info_tools,
            )

        # tools/call list_tables {} — the ONLY database call: read-only, never a
        # write_query, never a create_table.
        msg, err = client.request(3, "tools/call", {"name": "list_tables", "arguments": {}})
        if err:
            return False, with_stderr(err, client), info_tools
        if isinstance(msg.get("error"), dict):
            return False, with_stderr("list_tables error: %s" % error_text(msg), client), info_tools
        result = msg.get("result")
        if not isinstance(result, dict):
            return False, with_stderr("list_tables returned no result", client), info_tools
        if result.get("isError"):
            return False, with_stderr("list_tables isError: %s" % error_text(msg), client), info_tools
        if not content_texts(result).strip():
            return False, with_stderr("list_tables returned no text content", client), info_tools
        return True, "", info_tools
    finally:
        if client is not None:
            client.shutdown()


# ---------------------------------------------------------------- the run

def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="browser_selftest.py",
        description="Deterministic Playwright + sqlite MCP self-test (BROWSER-001 Part B).",
    )
    parser.add_argument("--port", type=int, required=True,
                        help="CDP port of the already-running JobApply Chrome")
    parser.add_argument("--timeout", type=int, default=120,
                        help="per-server budget in seconds (first npx/uvx run downloads; default 120)")
    parser.add_argument("--report", default=None,
                        help="markdown file to append the result section to (created if missing)")
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        print("BROWSER_SELFTEST=fail reason=bad arguments (see --help)")
        return 1

    info = {"tools": 0, "missing": [], "page": "-", "stderr": [], "version": None,
            "visibility": None, "init_page": None, "recovery": []}
    db_tools = None
    db_reason = None
    try:
        ok, reason, info = run_selftest(args.port, args.timeout)
        if ok:
            # The database half runs only after the browser proved itself — the
            # reason line names which probe failed.
            db_ok, db_reason, db_tools = run_db_check(db_path_from_env(), args.timeout)
            if not db_ok:
                ok = False
                reason = "database tool: %s" % one_line(db_reason, REASON_MAX - 15)
    except Exception as exc:  # never raise, never crash the wrapper
        ok = False
        reason = "internal error: %s" % one_line(exc, 120)
        info = {"tools": 0, "missing": [], "page": "-", "stderr": [], "version": None,
                "visibility": None, "init_page": None, "recovery": []}
        db_tools = None
        db_reason = None

    if args.report:
        write_report(args.report, ok, info["tools"], info["missing"], reason,
                     info["page"], info["stderr"], info["version"],
                     db_tools=db_tools, db_reason=db_reason,
                     visibility=info.get("visibility"), init_page=info.get("init_page"),
                     recovery=info.get("recovery"))

    if ok:
        # WAKE-001: a recovered tab says so on the ok line (the wrappers echo it into
        # the round log); the field sits before page= because page= may hold spaces.
        recovered = len(info.get("recovery") or [])
        print("BROWSER_SELFTEST=ok tools=%d db_tools=%d %spage=%s"
              % (info["tools"], db_tools or 0,
                 ("recovered=%d " % recovered) if recovered else "", info["page"]))
        return 0
    print("BROWSER_SELFTEST=fail reason=%s" % one_line(reason, REASON_MAX))
    return 1


if __name__ == "__main__":
    sys.exit(main())
