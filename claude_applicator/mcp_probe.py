#!/usr/bin/env python3
"""mcp_probe.py — the shared MCP-over-stdio probe client (SYSCHECK-001 refactor).

browser_selftest.py (BROWSER-001 Part B) and system_check.py (SYSCHECK-001) both
launch an MCP server from claude_applicator/.mcp.json and speak newline-delimited
JSON-RPC over its stdio with the plain stdlib. This module is that shared half:

  - resolve_server_command: the pinned command from .mcp.json (ONE source for the
    server versions), with a JSON-array env override for tests;
  - substitute_tokens / substitute_db_path: the ${...} placeholders Claude Code
    expands for the real rounds, and the --db-path value, applied here so the
    probe and a round launch byte-identical servers;
  - MCPClient: one child, one deadline, newline-delimited JSON-RPC over stdio,
    always killed as a process group on shutdown;
  - handshake / the small result helpers.

The CHECKS stay with the callers: which tools are required, and which tool may
actually be CALLED (the self-test only ever calls browser_snapshot; system_check
only ever calls the read-only list_tables) is each caller's law.

Stdlib only, Python 3.9+, no bash, no shell.
"""
import json
import os
import re
import signal
import subprocess
import threading
import time
from collections import deque
from queue import Empty, Queue

PROTOCOL_VERSION = "2024-11-05"
CLIENT_VERSION = "1.0.0"
MCP_JSON_NAME = ".mcp.json"
REASON_MAX = 200
# The two ${...} placeholders the pinned .mcp.json carries; Claude Code expands
# them for the real rounds, the probes expand them here (same values).
CDP_PORT_TOKEN = "${JOBAPPLY_CDP_PORT:-9222}"
DATA_OUTPUT_TOKEN = "${JOBAPPLY_DATA:-.}/output"
# BROWSER-002 (TL-016): the bring-to-front init-page script. ONE source: the token
# (with the same ${VAR:-default} shape the other two use) lives in .mcp.json; Claude
# Code expands it from the environment itself, worker_lib.sh exports JOBAPPLY_INIT_PAGE
# (absolute) for both worker branches, and the probes substitute it here.
INIT_PAGE_ENV = "JOBAPPLY_INIT_PAGE"
INIT_PAGE_NAME = "browser_front_init.js"
INIT_PAGE_TOKEN = "${%s:-%s}" % (INIT_PAGE_ENV, INIT_PAGE_NAME)
STDERR_TAIL_LINES = 20  # report cap; callers keep more in memory for the reason line


def one_line(text, limit):
    """Collapse to one line, trimmed to <limit> chars."""
    flat = re.sub(r"\s+", " ", str(text or "")).strip()
    return flat[:limit]


# ---------------------------------------------------------------- command resolution

def resolve_server_command(mcp_json_path, server, env_var):
    """Return (argv | None, error | None) for one mcpServers.<server> entry.

    The env override (a JSON array argv) wins over .mcp.json — the documented
    test override, e.g. JOBAPPLY_BROWSER_SELFTEST_CMD or JOBAPPLY_SYSCHECK_*_CMD.
    No substitution happens here (pure parsing); see substitute_tokens /
    substitute_db_path. Error strings name the override/env var and the server,
    so a config problem says which of the two sources broke.
    """
    override = (os.environ.get(env_var) or "").strip()
    if override:
        try:
            argv = json.loads(override)
        except ValueError as exc:
            return None, "%s is not valid JSON: %s" % (env_var, exc)
        if (
            not isinstance(argv, list)
            or not argv
            or not all(isinstance(item, str) and item for item in argv)
        ):
            return None, "%s must be a JSON array of strings" % env_var
        return argv, None

    if mcp_json_path is None:
        mcp_json_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), MCP_JSON_NAME)
    if not os.path.isfile(mcp_json_path):
        return None, ".mcp.json not found: %s" % mcp_json_path
    try:
        with open(mcp_json_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        return None, ".mcp.json unreadable/invalid: %s" % exc
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or not isinstance(servers.get(server), dict):
        return None, ".mcp.json has no mcpServers.%s entry" % server
    entry = servers[server]
    command = entry.get("command")
    args = entry.get("args")
    if not isinstance(command, str) or not command:
        return None, ".mcp.json %s entry has no command" % server
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        return None, ".mcp.json %s args must be an array of strings" % server
    return [command] + args, None


def init_page_path(engine_dir=None):
    """The absolute init-page script path (BROWSER-002): the JOBAPPLY_INIT_PAGE env
    override wins, else the script sits next to this module (the engine dir).
    Pure computation — callers decide whether a missing file fails."""
    override = (os.environ.get(INIT_PAGE_ENV) or "").strip()
    if override:
        return override
    if engine_dir is None:
        engine_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(engine_dir, INIT_PAGE_NAME)


def substitute_tokens(argv, port, output_dir, init_page=None):
    """Substitute the ${...} placeholders the pinned .mcp.json carries (the CDP
    port, the output dir, and — BROWSER-002 — the init-page script, resolved
    absolute so no branch depends on its cwd)."""
    if init_page is None:
        init_page = init_page_path()
    out = []
    for arg in argv:
        arg = arg.replace(CDP_PORT_TOKEN, str(port))
        arg = arg.replace(DATA_OUTPUT_TOKEN, output_dir)
        arg = arg.replace(INIT_PAGE_TOKEN, init_page)
        out.append(arg)
    return out


def substitute_db_path(argv, db_path):
    """Point the sqlite server at db_path: the value following --db-path is
    replaced (both spellings: '--db-path X' and '--db-path=X').

    Returns (argv, error). An argv WITHOUT any --db-path token is an error —
    the sqlite MCP would fall back to creating/using a database of its own
    choosing, and the probes must never write. A test override argv that simply
    does not take a --db-path argument should not be forced through here; the
    callers apply this only when the token exists (see wants_db_path).
    """
    for i, arg in enumerate(argv):
        if arg == "--db-path":
            if i + 1 >= len(argv):
                return None, "sqlite entry has --db-path but no value"
            out = list(argv)
            out[i + 1] = db_path
            return out, None
        if arg.startswith("--db-path="):
            out = list(argv)
            out[i] = "--db-path=%s" % db_path
            return out, None
    return None, "sqlite entry has no --db-path argument"


def wants_db_path(argv):
    """True when the argv carries a --db-path token (see substitute_db_path)."""
    return any(a == "--db-path" or a.startswith("--db-path=") for a in argv)


# ---------------------------------------------------------------- the MCP stdio client

class MCPClient:
    """One child, one deadline. Newline-delimited JSON-RPC over stdio."""

    def __init__(self, argv, timeout_s):
        self.argv = argv
        self.timeout_s = timeout_s
        self.proc = None
        self.outq = Queue()
        self.errbuf = deque(maxlen=200)
        self.deadline = None
        self._stdout_th = None
        self._stderr_th = None

    # -- lifecycle ----------------------------------------------------------
    def start(self):
        self.deadline = time.monotonic() + self.timeout_s
        try:
            self.proc = subprocess.Popen(
                self.argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=(os.name == "posix"),  # own process group
            )
        except OSError as exc:
            return "cannot launch %s: %s" % (self.argv[0], exc)
        self._stdout_th = threading.Thread(target=self._pump_stdout, daemon=True)
        self._stderr_th = threading.Thread(target=self._pump_stderr, daemon=True)
        self._stdout_th.start()
        self._stderr_th.start()
        return None

    def _pump_stdout(self):
        try:
            for raw in iter(self.proc.stdout.readline, ""):
                self.outq.put(raw)
        except (OSError, ValueError):
            pass
        finally:
            self.outq.put(None)  # EOF sentinel

    def _pump_stderr(self):
        try:
            for raw in iter(self.proc.stderr.readline, ""):
                self.errbuf.append(raw.rstrip("\r\n"))
        except (OSError, ValueError):
            pass

    def shutdown(self):
        """Always kill the whole process group; safe to call twice."""
        if self.proc is None:
            return
        if self.proc.poll() is None:
            try:
                if os.name == "posix":
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
                else:  # pragma: no cover - non-POSIX fallback
                    self.proc.kill()
            except (ProcessLookupError, OSError, PermissionError):
                try:
                    self.proc.kill()
                except (OSError, PermissionError):
                    pass
        try:
            self.proc.wait(timeout=5)
        except Exception:  # subprocess.TimeoutExpired or worse — never raise
            pass
        for thread in (self._stdout_th, self._stderr_th):
            try:
                if thread is not None:
                    thread.join(timeout=1)
            except RuntimeError:
                pass
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except (OSError, ValueError):
                pass

    def settle_stderr(self, timeout=0.5):
        """If the child already exited, give the stderr pump a moment so the
        tail is complete (deterministic reasons, deterministic tests)."""
        if self.proc is not None and self.proc.poll() is not None and self._stderr_th:
            try:
                self._stderr_th.join(timeout=timeout)
            except RuntimeError:
                pass
        return None

    def stderr_tail(self, limit=STDERR_TAIL_LINES):
        lines = [line for line in self.errbuf if line.strip()]
        return lines[-limit:]

    # -- protocol -----------------------------------------------------------
    def _send(self, obj):
        """Send one JSON-RPC message; returns an error string or None."""
        if self.proc is None or self.proc.stdin is None:
            return "server stdin unavailable"
        try:
            self.proc.stdin.write(json.dumps(obj) + "\n")
            self.proc.stdin.flush()
        except (OSError, ValueError) as exc:
            return "cannot write to server (rc=%s): %s" % (self.proc.poll(), one_line(exc, 100))
        return None

    def _wait_response(self, want_id):
        """Wait for the JSON-RPC response with this id. Returns (msg, error)."""
        while True:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                return None, "timed out after %ds" % int(self.timeout_s)
            try:
                item = self.outq.get(timeout=min(remaining, 0.5))
            except Empty:
                continue
            if item is None:
                self.settle_stderr()
                return None, "server exited early (rc=%s)" % self.proc.poll()
            line = item.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue  # stdout noise is not fatal; responses still parse
            if not isinstance(msg, dict) or msg.get("id") != want_id:
                continue  # skip notifications / other ids
            return msg, None

    def request(self, ident, method, params):
        err = self._send({"jsonrpc": "2.0", "id": ident, "method": method, "params": params})
        if err:
            return None, err
        return self._wait_response(ident)

    def notify(self, method, params=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        return self._send(msg)


# ---------------------------------------------------------------- helpers

def handshake(client, ident, client_name):
    """initialize + notifications/initialized. Returns (msg, error); msg is the
    initialize response (a JSON-RPC error there is the CALLER's problem to read)."""
    msg, err = client.request(
        ident,
        "initialize",
        {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": client_name, "version": CLIENT_VERSION},
        },
    )
    if err:
        return None, err
    err = client.notify("notifications/initialized")
    if err:
        return None, err
    return msg, None


def tools_names(msg):
    """The tool-name list from a tools/list response ([] when malformed)."""
    result = msg.get("result") if isinstance(msg, dict) else None
    tools = result.get("tools") if isinstance(result, dict) else None
    if not isinstance(tools, list):
        return None
    names = []
    for tool in tools:
        if isinstance(tool, dict) and isinstance(tool.get("name"), str):
            names.append(tool["name"])
    return names


def content_texts(result):
    """Concatenated text content of a tools/call result ('' if none)."""
    parts = []
    content = result.get("content") if isinstance(result, dict) else None
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text" and item.get("text"):
                parts.append(str(item["text"]))
    return "\n".join(parts)


def error_text(msg):
    """One-line error text from a JSON-RPC error object or isError result."""
    if not isinstance(msg, dict):
        return "unknown error"
    err = msg.get("error")
    if isinstance(err, dict):
        return one_line(err.get("message") or err.get("code") or "error", REASON_MAX)
    result = msg.get("result")
    if isinstance(result, dict):
        text = content_texts(result)
        return one_line(text or "isError result", REASON_MAX)
    return "unknown error"


def with_stderr(reason, client):
    """Attach the server's last stderr line when it adds information."""
    client.settle_stderr()
    tail = client.stderr_tail(limit=3)
    if not tail:
        return one_line(reason, REASON_MAX)
    combined = "%s; stderr: %s" % (reason, tail[-1])
    return one_line(combined, REASON_MAX)
