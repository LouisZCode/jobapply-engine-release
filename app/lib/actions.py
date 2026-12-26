"""app/lib/actions.py — every subprocess/system call the app makes, in one place.

APP_TEST=1 guards the calls that reach OUTSIDE this repo's own files: opening a real
Chrome window, spending a real `claude -p` call against the user's account, opening a
Terminal window via AppleScript, and installing a launchd job into
~/Library/LaunchAgents. Under APP_TEST those are skipped and a clearly-labeled stub
result is returned instead, logged via print() so a test run's console shows exactly
what WOULD have run. Everything else here (rendering templates, initializing the DB,
editing run_config.txt, rendering — but not installing — the launchd plists) is local,
idempotent, and safe to actually run during tests.
"""
import base64
import json
import os
import plistlib
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

from . import paths, state  # noqa: E402  (state: M3 schedule-toggle persistence; actions must stay import-cycle-free — state imports paths/profile_io/activity only)

from . import paths, state

# The pipeline's dedicated Chrome-Agent profile runs its DevTools port on the port
# CONFIGURED for it — see claude_applicator/launch_chrome.sh, which this module shells
# out to. MULTI-001: per-user overrides — the launcher env-passes both values to
# launch_chrome.sh; unset env = byte-identical legacy behavior (9222, shared profile).
# BRAIN-003 Stage 3b: when that port is taken, the launcher walks UP to a free one and
# reports it (LAST stdout line `CDP_PORT=<n>`, plus the file paths.CDP_PORT_FILE —
# PORT-001). This constant stays the CONFIGURED port (it is what the launcher is
# given); the CDP helpers below build their URL per call from state.cdp_port()
# (reported port, else this configured one) instead of baking one URL at import.
CDP_PORT = int(os.environ.get("JOBAPPLY_CDP_PORT", "9222"))

# MULTI-001: desired Chrome user-data-dir for the honest-browser launcher (real Chrome
# via open -na — never Playwright-spawned). Default unchanged: the shared Chrome-Agent
# profile. Passed to launch_chrome.sh as env (see launch_linkedin_chrome below).
CHROME_PROFILE = os.environ.get("JOBAPPLY_CHROME_PROFILE") or os.path.join(
    os.path.expanduser("~"), "Library", "Application Support", "Google", "Chrome-Agent",
)


def test_mode():
    return os.environ.get("APP_TEST") == "1"


def _stub(label, would_run):
    print("[APP_TEST] skipped: {} — would run: {}".format(label, would_run))
    return {
        "ok": True,
        "stub": True,
        "returncode": None,
        "stdout": "",
        "stderr": "",
        "message": "APP_TEST=1 — skipped ({}). Would run: {}".format(label, would_run),
    }


def _run(cmd, cwd=None, timeout=30, input_text=None, env=None):
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd or paths.REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=timeout,
            input=input_text,
            env={**os.environ, **env} if env else None,
        )
        return {
            "ok": proc.returncode == 0,
            "stub": False,
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "message": "",
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "stub": False,
            "returncode": None,
            "stdout": exc.stdout or "",
            "stderr": (exc.stderr or "") + "\nTIMED OUT after {}s".format(timeout),
            "message": "timed out",
        }
    except FileNotFoundError as exc:
        return {
            "ok": False,
            "stub": False,
            "returncode": None,
            "stdout": "",
            "stderr": str(exc),
            "message": "command not found",
        }


# ------------------------------------------------------------------------------
# Profile / DB (never gated — local, idempotent, no external side effects)
# ------------------------------------------------------------------------------

def render_profile():
    return _run(["python3", paths.RENDER_TEMPLATES_PY], timeout=30)


def init_db():
    return _run(["bash", paths.SETUP_SH, "--init"], timeout=30)


# ------------------------------------------------------------------------------
# Connections (gated)
# ------------------------------------------------------------------------------

def _cdp_list_tabs(timeout=2, port=None):
    # BRAIN-003 Stage 3b: the URL is built per call — the launcher's reported port
    # when there is one, else the configured one (state.cdp_port()).
    with urllib.request.urlopen(
        "http://127.0.0.1:{}/json".format(port or state.cdp_port()), timeout=timeout
    ) as resp:
        return json.load(resp)


def _cdp_open_blank_tab(timeout=3, port=None):
    # No url param: this Chrome build ignores it (the tab always opens on about:blank);
    # navigation happens separately over the DevTools WebSocket (_ws_navigate).
    # Modern Chrome's /json/new only accepts PUT (GET is rejected). The new tab lands
    # on about:blank — but crucially this materializes a WINDOW even when Chrome is
    # running windowless (--no-startup-window background respawn).
    req = urllib.request.Request(
        "http://127.0.0.1:{}/json/new".format(port or state.cdp_port()), method="PUT"
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def _cdp_activate_tab(target_id, timeout=2, port=None):
    urllib.request.urlopen(
        "http://127.0.0.1:{}/json/activate/{}".format(port or state.cdp_port(), target_id),
        timeout=timeout,
    )


def _ws_navigate(ws_url, url, timeout=5):
    """Sends a single Page.navigate over the tab's DevTools WebSocket, stdlib-only.
    Needed because this Chrome build ignores the url param on /json/new (the created
    tab always lands on about:blank) — the WS command is the only reliable way to
    navigate an existing tab without a real CDP client library."""
    m = re.match(r"ws://([\d.]+):(\d+)(/.*)", ws_url or "")
    if not m:
        raise OSError("unexpected webSocketDebuggerUrl: {!r}".format(ws_url))
    host, port, path = m.group(1), int(m.group(2)), m.group(3)
    key = base64.b64encode(os.urandom(16)).decode()
    handshake = (
        "GET {} HTTP/1.1\r\nHost: {}:{}\r\nUpgrade: websocket\r\n"
        "Connection: Upgrade\r\nSec-WebSocket-Key: {}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    ).format(path, host, port, key)
    with socket.create_connection((host, port), timeout=timeout) as s:
        s.settimeout(timeout)
        s.sendall(handshake.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                raise OSError("ws handshake failed (connection closed)")
            buf += chunk
        if b" 101 " not in buf.split(b"\r\n", 1)[0]:
            raise OSError("ws upgrade refused")
        payload = json.dumps({"id": 1, "method": "Page.navigate", "params": {"url": url}}).encode()
        header = b"\x81"  # FIN + text frame
        n = len(payload)
        if n < 126:
            header += bytes([0x80 | n])  # client frames must be masked
        elif n < 65536:
            header += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            header += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        s.sendall(header + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))
        try:
            s.recv(4096)  # wait for the command's ack so the navigation is in flight
        except socket.timeout:
            pass


def _activate_chrome_app():
    try:
        subprocess.run(
            ["osascript", "-e", 'tell application "Google Chrome" to activate'],
            capture_output=True, timeout=5,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass  # best-effort — bringing Chrome forward isn't essential


def _linkedin_result(ok, message, script_result=None):
    script_result = script_result or {}
    return {
        "ok": ok,
        "stub": False,
        "returncode": script_result.get("returncode"),
        "stdout": script_result.get("stdout", ""),
        "stderr": script_result.get("stderr", ""),
        "message": message,
    }


def _wait_linkedin_state(wait_s=8, port=None):
    """Polls briefly after opening LinkedIn, against `port` (BRAIN-003 Stage 3b) or
    the effective port. Returns "logged_in" (a /feed tab was seen —
    state.linkedin_login_status has already PERSISTED the green check at that moment, so
    the user can close the window right away without losing it; this was a real bug:
    verification used to depend on the page poll finding the tab still open later),
    "open_not_signed_in" (a linkedin.com tab is showing, but it's the login page — the
    normal fresh-user case), or "no_tab"."""
    last = "no_tab"
    for _ in range(wait_s):
        if state.linkedin_login_status(timeout=1.0, port=port) == "logged_in":
            return "logged_in"
        try:
            if any(
                t.get("type") == "page" and "linkedin.com" in (t.get("url") or "")
                for t in _cdp_list_tabs(port=port)
            ):
                last = "open_not_signed_in"
        except (urllib.error.URLError, OSError, ValueError):
            pass
        time.sleep(1)
    return last


_LINKEDIN_STATE_RESULTS = {
    "logged_in": (True, "LinkedIn is open and you're already signed in — connected. "
                        "You can close that window."),
    "open_not_signed_in": (True, "LinkedIn is open in the app's Chrome window — sign in "
                                 "there; this page will turn green by itself."),
    "no_tab": (False, "Chrome is running but LinkedIn didn't load — in the Chrome "
                      "window, go to linkedin.com and sign in. This page still turns "
                      "green by itself."),
}


def _reported_port(stdout):
    """BRAIN-003 Stage 3b (PORT-001): the port the Chrome launcher reports — its LAST
    stdout line of exactly `CDP_PORT=<digits>` (lines are stripped; anything else on
    the line disqualifies it). None when no such line: the launcher is then too old to
    report, and the caller falls back to the cdp_port file / the configured port."""
    port = None
    for line in (stdout or "").splitlines():
        m = re.fullmatch(r"CDP_PORT=(\d+)", line.strip())
        if m:
            port = int(m.group(1))
    return port


def launch_linkedin_chrome():
    """Gets a VISIBLE LinkedIn tab in front of the user, whatever state Chrome-Agent is
    in — including the windowless leftover Chrome's own background mode respawns with
    --no-startup-window (it holds the CDP port with zero tabs, so launch_chrome.sh
    reports "reusing" and nothing appears; killing it is pointless, it comes back).
    Cases, checked over CDP first:
      - a linkedin.com tab already exists -> activate it
      - port up (with or without other tabs) -> open a tab via /json/new (materializes
        a window even on the windowless instance) and Page.navigate it over the
        DevTools WebSocket (see _ws_navigate); other tabs are never touched, so a
        mid-flight apply run can't be disturbed
      - port unreachable -> cold launch via launch_chrome.sh (opens the feed URL);
        the launcher's reported port (PORT-001) is polled and returned as cdp_port"""
    if test_mode():
        return _stub(
            "LinkedIn Chrome launcher",
            "bash {} ; ensure a visible LinkedIn tab over CDP :{}".format(paths.LAUNCH_CHROME_SH, CDP_PORT),
        )

    try:
        tabs = _cdp_list_tabs()
    except (urllib.error.URLError, OSError, ValueError):
        tabs = None

    if tabs is None:
        script_result = _run(
            ["bash", paths.LAUNCH_CHROME_SH], timeout=30,
            # MULTI-001: env overlay — launcher script reads JOBAPPLY_CHROME_PROFILE /
            # JOBAPPLY_CDP_PORT; the launch mechanism itself (open -na real Chrome) is
            # untouched. The value stays the CONFIGURED port: the launcher walks up
            # from there when it's taken (BRAIN-003 Stage 3b / PORT-001).
            env={"JOBAPPLY_CHROME_PROFILE": CHROME_PROFILE, "JOBAPPLY_CDP_PORT": str(CDP_PORT)},
        )
        # BRAIN-003 Stage 3b: poll the port Chrome-Agent ACTUALLY runs on — the
        # launcher's stdout report, else the cdp_port file it just wrote, else the
        # configured port (launcher too old to report).
        port = (_reported_port(script_result.get("stdout") or "")
                or state.reported_cdp_port() or CDP_PORT)
        outcome = _wait_linkedin_state(port=port)
        _activate_chrome_app()
        ok, message = _LINKEDIN_STATE_RESULTS[outcome]
        if outcome == "no_tab":
            message = ("Chrome launched but LinkedIn didn't open — in the Chrome "
                       "window, go to linkedin.com and sign in. This page still turns "
                       "green by itself.")
        result = _linkedin_result(ok, message, script_result)
        result["cdp_port"] = port
        return result

    li = next(
        (t for t in tabs if t.get("type") == "page" and "linkedin.com" in (t.get("url") or "")),
        None,
    )
    if li is not None:
        try:
            _cdp_activate_tab(li["id"])
        except (urllib.error.URLError, OSError, KeyError):
            pass
        outcome = _wait_linkedin_state(wait_s=3)
        _activate_chrome_app()
        ok, message = _LINKEDIN_STATE_RESULTS[outcome]
        if outcome == "open_not_signed_in":
            message = ("Brought the existing LinkedIn tab to the front — sign in "
                       "there; this page will turn green by itself.")
        return _linkedin_result(ok, message)

    try:
        tab = _cdp_open_blank_tab()
        _ws_navigate(tab.get("webSocketDebuggerUrl"), "https://www.linkedin.com/feed/")
        if tab.get("id"):
            _cdp_activate_tab(tab["id"])
    except (urllib.error.URLError, OSError, ValueError):
        _activate_chrome_app()
        return _linkedin_result(
            False, "Chrome is running but LinkedIn couldn't be opened automatically — "
                   "in the Chrome window, go to linkedin.com and sign in. This page "
                   "still turns green by itself.",
        )

    outcome = _wait_linkedin_state()
    _activate_chrome_app()
    ok, message = _LINKEDIN_STATE_RESULTS[outcome]
    return _linkedin_result(ok, message)


def probe_claude():
    if test_mode():
        return _stub("claude CLI probe", 'claude -p "reply with exactly: ok"')
    from . import llm
    return _run(["claude", "-p", "--model", llm.APPLICATION_MODELS["claude"],
                 "reply with exactly: ok"], timeout=60)


# BRAIN-003: this Mac ships neither `timeout` nor `gtimeout`, so worker_lib.sh cannot
# cap its own probe — the app-side cap below is the ONLY one, and on expiry it must
# take the WHOLE process group (the child leads its own session, so pi's MCP children
# die with it — a bare kill would leave them running).
PROBE_TIMEOUT_S = 120


def _kill_proc_group(proc, grace_s=5.0):
    """Ends a timed-out probe and its whole process group: SIGTERM first, a
    grace-period wait, then SIGKILL. The child was spawned with start_new_session=True,
    so the group id IS its pid. Best effort — a group that is already gone is fine."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            proc.wait()
        except (ProcessLookupError, OSError):
            pass
    # Best-effort drain + close so a timed-out probe leaves no pipe open.
    try:
        proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    if proc.stdout is not None:
        proc.stdout.close()
    if proc.stderr is not None:
        proc.stderr.close()


def _worker_lib_probe(subcmd, tag, worker, model, timeout, stub_label, stub_line):
    """The shared core of the two worker_lib.sh real-call probes (BRAIN-003's `probe`
    and SYSCHECK-001's `probe-tools`): ONE call, the run's own path, a 120 s
    process-group cap (this Mac has no `timeout` — the app-side cap below is the only
    one) and a private TMPDIR this function deletes (a killed bash cannot clean its own
    mktemp files). Returns {ok, rc, line}: ok iff the probe exited 0; line is the one
    `<tag> …` stdout report (or a FAILED line assembled here on a timeout, a crash or a
    missing script). Never returns stdout, stderr or the environment — only that one
    line, with every stored key value scrubbed to <key> and cut to 300 chars (defense
    in depth: worker_lib.sh scrubs its own lines too)."""
    if test_mode():
        return dict(
            _stub(stub_label, "bash worker_lib.sh {} <worker> <model>".format(subcmd)),
            rc=0,
            line=stub_line.format(worker, model),
        )

    # The same PATH app/run_app.sh gives the server (pi and claude install into
    # ~/.local/bin, neither of which a bare env inherits reliably), plus the knobs file
    # this app writes — the probe reads the saved WORKER/WORKER_MODEL from it.
    env = dict(os.environ)
    # Join only non-empty parts: an unset PATH must not yield a trailing ":"
    # (an empty PATH element means the current directory).
    env["PATH"] = ":".join(part for part in (
        os.path.join(os.path.expanduser("~"), ".local", "bin"),
        "/opt/homebrew/bin", "/usr/local/bin", env.get("PATH", ""),
    ) if part)
    env["WORKER_LIB_CONFIG"] = paths.RUN_CONFIG
    # BRAIN-003: a killed bash cannot clean its own mktemp files — give them a workdir this function deletes.
    workdir = tempfile.mkdtemp(prefix="jobapply-probe-run.")
    env["TMPDIR"] = workdir
    try:
        try:
            proc = subprocess.Popen(
                ["bash", paths.WORKER_LIB_SH, subcmd, worker, model],
                cwd=paths.REPO_ROOT,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, errors="replace", env=env, start_new_session=True,
            )
        except OSError as exc:
            return {"ok": False, "rc": None,
                    "line": "{} FAILED ({}/{}): could not start the probe — {}".format(
                        tag, worker, model, exc)}
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_proc_group(proc)
            return {"ok": False, "rc": None,
                    "line": "{} FAILED ({}/{}): timed out after {}s".format(
                        tag, worker, model, timeout)}
        rc = proc.returncode

        line = None
        for raw in (out or "").splitlines():
            stripped = raw.strip()
            if stripped.startswith(tag + " "):
                line = stripped
        if line is None:
            # No <tag> line (rc 64, a crash, a missing script): the failure reason is the
            # last stderr line that is neither empty nor the keys-loaded notice.
            reason = ""
            for raw in (err or "").splitlines():
                stripped = raw.strip()
                if stripped and not stripped.startswith("[worker_lib] keys loaded"):
                    reason = stripped
            line = "{} FAILED ({}/{}): {}".format(
                tag, worker, model, reason[:200] if reason else "exit code {}".format(rc))

        # Defense in depth: the stored key VALUES never come back, even if the library's
        # own scrub ever regresses (keys imported here to keep the module import-cycle-free).
        from . import keys
        for pid in keys.PROVIDERS:
            value = keys.get_key(pid)
            if value:
                line = line.replace(value, "<key>")
        return {"ok": rc == 0, "rc": rc, "line": line[:300]}
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def probe_intelligence(worker, model, timeout=PROBE_TIMEOUT_S):
    """BRAIN-003: ONE real call through the run's own path —
    `bash worker_lib.sh probe <worker> <model>` — the same probe the routine runs
    before every round. Returns {ok, rc, line}; see _worker_lib_probe for the exact
    contract and the APP_TEST stub."""
    return _worker_lib_probe(
        "probe", "[probe]", worker, model, timeout,
        "intelligence probe",
        "[probe] {}/{} answered: ok — APP_TEST stub (nothing was called)",
    )


def probe_tools(worker, model, timeout=PROBE_TIMEOUT_S):
    """SYSCHECK-001 (owner decision 2026-12-03): whether the chosen brain SEES the MCP
    tools a round needs — `bash worker_lib.sh probe-tools <worker> <model>`, ONE real
    call, run ONLY right after a connection's key test answered (never speculatively,
    never on app open). Same 120 s process-group cap / private TMPDIR as
    probe_intelligence; JOBAPPLY_DATA and JOBAPPLY_CDP_PORT are exported like a round.
    Returns {ok, rc, line}: rc 0 "[probe-tools] <worker>/<model> sees the tools: ok
    (browser <n>, database <m>)", rc 1/65 a FAILED line naming the missing tools or the
    harness failure, rc 64 refused — the app-side wording matches on every path."""
    return _worker_lib_probe(
        "probe-tools", "[probe-tools]", worker, model, timeout,
        "tools probe",
        "[probe-tools] {}/{} sees the tools: ok (browser 5, database 6) — APP_TEST stub (nothing was called)",
    )


# SYSCHECK-001: the engine's own answer is bounded by its --timeout (3–15 s once
# npx/uvx have their caches; the FIRST run on a new Mac can download and take longer,
# hence 90 — the contract's recommendation); this hard cap kills the whole group if
# the script itself ever hangs past it.
SYSCHECK_TIMEOUT_S = 90


def system_check(timeout=SYSCHECK_TIMEOUT_S):
    """SYSCHECK-001: run the engine's own health answer —
    `python3 claude_applicator/system_check.py --timeout <n>` with JOBAPPLY_DATA in the
    environment. The script ALWAYS exits 0 and prints ONE JSON object on stdout:
    {"at": <ISO local>, "ok": bool, "checks": [{id, ok, detail} …]} — judge only that
    line (read-only: the database is opened mode=ro, the MCP servers get a private
    temp dir). Returns that payload plus "rc" (and "stub": True for the APP_TEST
    stub); when no JSON line comes back at all, a contract-shaped FAILURE with an
    "error" reason instead. Never raises, never blocks a request (the caller runs it
    in a background thread).

    APP_TEST: a labeled stub — UNLESS both JOBAPPLY_SYSCHECK_*_CMD overrides are set
    (they point the two server probes at fake MCP servers, exactly how the engine-side
    tests run it), in which case the real script runs with no network beyond what the
    fakes need."""
    if test_mode() and not (
        os.environ.get("JOBAPPLY_SYSCHECK_PLAYWRIGHT_CMD")
        and os.environ.get("JOBAPPLY_SYSCHECK_SQLITE_CMD")
    ):
        import datetime
        print("[APP_TEST] skipped: system check — would run: python3 system_check.py --timeout {}".format(timeout))
        checks = [
            {"id": cid, "ok": True, "detail": "ok — APP_TEST stub (nothing was run)"}
            for cid in ("database", "browser_tool", "database_tool")
        ]
        return {
            "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            "ok": True,
            "checks": checks,
            "stub": True,
            "rc": None,
        }

    import datetime
    env = dict(os.environ)
    env["PATH"] = ":".join(part for part in (
        os.path.join(os.path.expanduser("~"), ".local", "bin"),
        "/opt/homebrew/bin", "/usr/local/bin", env.get("PATH", ""),
    ) if part)
    cmd = [sys.executable, os.path.join(paths.ENGINE_DIR, "system_check.py"),
           "--timeout", str(timeout)]
    hard_cap = timeout + 30  # the script bounds its own checks; this bounds the script
    rc = None
    out = err = ""
    proc = None
    try:
        proc = subprocess.Popen(
            cmd, cwd=paths.REPO_ROOT,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, errors="replace", env=env, start_new_session=True,
        )
        try:
            out, err = proc.communicate(timeout=hard_cap)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            _kill_proc_group(proc)
            rc = None
            err = "system_check.py did not finish within {}s".format(hard_cap)
    except OSError as exc:
        err = "could not start system_check.py — {}".format(exc)
    finally:
        if proc is not None and proc.stdout is not None:
            proc.stdout.close()
        if proc is not None and proc.stderr is not None:
            proc.stderr.close()

    # The contract: judge only the ONE stdout JSON line (exit code is always 0).
    payload = None
    for raw in reversed((out or "").splitlines()):
        stripped = raw.strip()
        if stripped.startswith("{"):
            try:
                candidate = json.loads(stripped)
            except ValueError:
                continue
            if isinstance(candidate, dict) and "at" in candidate and "checks" in candidate:
                payload = candidate
                break
    if payload is not None:
        payload["rc"] = rc
        return payload

    reason = ""
    for raw in (err or "").splitlines():
        stripped = raw.strip()
        if stripped:
            reason = stripped
    return {
        "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "ok": False,
        "checks": [],
        "rc": rc,
        "error": (reason or "system_check.py printed no result")[:200],
    }


def open_terminal_for_claude_login():
    if test_mode():
        return _stub(
            "open Terminal for claude login",
            'osascript -e \'tell application "Terminal" to do script "claude"\'',
        )
    script = 'tell application "Terminal" to do script "claude"'
    return _run(["osascript", "-e", script], timeout=15)


# ------------------------------------------------------------------------------
# Schedule (rendering is safe/local; install is gated)
# ------------------------------------------------------------------------------

def render_schedule(hh_mm):
    return _run(["bash", paths.SETUP_SH, "--schedule", hh_mm], timeout=30)


def label_prefix():
    import getpass

    return "com.{}".format(getpass.getuser())


def install_schedule():
    """Copies the two generated plists into ~/Library/LaunchAgents and loads them
    with `launchctl bootstrap gui/$UID <plist>`, boot-out-ing first if already loaded
    (idempotent re-install). Gated behind APP_TEST.
    MULTI-002b: with JOBAPPLY_USER set, the generated files carry the user suffix
    (setup.sh --schedule rendered them per-user — labels AND EnvironmentVariables
    block), so this installs this user's schedule and never touches another's."""
    prefix = label_prefix()
    user = os.environ.get("JOBAPPLY_USER") or None
    suffix = "-{}".format(user) if user else ""
    plists = [
        ("{}.jobhealth{}.plist".format(prefix, suffix),
         os.path.join(paths.GENERATED_DIR, "{}.jobhealth{}.plist".format(prefix, suffix))),
        ("{}.jobapply{}.plist".format(prefix, suffix),
         os.path.join(paths.GENERATED_DIR, "{}.jobapply{}.plist".format(prefix, suffix))),
    ]
    if test_mode():
        would = "; ".join(
            "cp {} ~/Library/LaunchAgents/{} && launchctl bootout gui/$UID/... ; "
            "launchctl bootstrap gui/$UID ~/Library/LaunchAgents/{}".format(src, name, name)
            for name, src in plists
        )
        return _stub("install launch agents", would)

    uid = str(os.getuid())
    steps = []
    ok = True
    for name, src in plists:
        if not os.path.isfile(src):
            steps.append("SKIP {} — not found (run render first)".format(src))
            ok = False
            continue
        dest = os.path.join(paths.LAUNCH_AGENTS_DIR, name)
        # Same-label collision guard: launchd labels derive from the macOS username, so
        # a SECOND copy of this pipeline on the same account (e.g. a dev checkout and a
        # /Users/Shared install) would silently OVERWRITE the other copy's schedule.
        # If the installed plist points at a different directory than this install,
        # refuse — replacing it must be a deliberate manual act, not a button click.
        if os.path.isfile(dest):
            with open(dest, encoding="utf-8", errors="replace") as prev:
                installed = prev.read()
            if paths.REPO_ROOT not in installed:
                steps.append(
                    "REFUSED {} — a schedule with this name already exists on this Mac "
                    "account and belongs to a different copy of the pipeline (not {}). "
                    "Not touching it. If you really mean to replace it, remove it "
                    "yourself first: launchctl bootout gui/{}/{} && rm {}".format(
                        name, paths.REPO_ROOT, uid, name.replace(".plist", ""), dest
                    )
                )
                ok = False
                continue
        os.makedirs(paths.LAUNCH_AGENTS_DIR, exist_ok=True)
        cp = _run(["cp", src, dest])
        steps.append("cp {} -> {} : {}".format(src, dest, "ok" if cp["ok"] else cp["stderr"]))
        ok = ok and cp["ok"]

        # bootout first (ignore failure — fine if it wasn't loaded), then bootstrap.
        bootout = _run(["launchctl", "bootout", "gui/{}/{}".format(uid, name.replace(".plist", ""))])
        steps.append("launchctl bootout ... : rc={}".format(bootout["returncode"]))

        bootstrap = _run(["launchctl", "bootstrap", "gui/{}".format(uid), dest])
        for _ in range(2):              # the bootout above may still be finishing
            if bootstrap["ok"]:
                break
            time.sleep(1)
            bootstrap = _run(["launchctl", "bootstrap", "gui/{}".format(uid), dest])
        steps.append(
            "launchctl bootstrap gui/{} {} : {}".format(
                uid, dest, "ok" if bootstrap["ok"] else bootstrap["stderr"]
            )
        )
        ok = ok and bootstrap["ok"]

    return {
        "ok": ok,
        "stub": False,
        "returncode": 0 if ok else 1,
        "stdout": "\n".join(steps),
        "stderr": "" if ok else "one or more install steps failed — see output above",
        "message": "",
    }


def installed_run_time():
    """"HH:MM" from this user's installed plist, "" when there is none or it is unreadable."""
    path = os.path.join(paths.LAUNCH_AGENTS_DIR, _launchd_label("jobapply") + ".plist")
    try:
        with open(path, "rb") as fh:
            # the template's comments contain `--`: fine for macOS, not for strict XML
            raw = re.sub(rb"<!--.*?-->", b"", fh.read(), flags=re.S)
        at = plistlib.loads(raw)["StartCalendarInterval"]
        return "{:02d}:{:02d}".format(int(at["Hour"]), int(at["Minute"]))
    except Exception:  # noqa: BLE001 — any damage means "we do not know"
        return ""


def schedule_verdict(hh_mm):
    """SCHED-001: is the daily run really set for `hh_mm`? A file on disk is not proof, so
    macOS is asked: both agents loaded, and the loaded time is this one. Read-only.
    {ok, reason}: reason is "", "not_installed", "not_loaded" or "wrong_time"."""
    if test_mode():
        return {"ok": True, "reason": ""}
    loaded_time = ""
    for agent in ("jobhealth", "jobapply"):
        if not _agent_installed(agent):
            return {"ok": False, "reason": "not_installed"}
        res = _run(["launchctl", "print", "gui/{}/{}".format(os.getuid(), _launchd_label(agent))],
                   timeout=10)
        if not res["ok"]:
            return {"ok": False, "reason": "not_loaded"}
        if agent == "jobapply":
            hour = re.search(r'"Hour" => (\d+)', res["stdout"] or "")
            minute = re.search(r'"Minute" => (\d+)', res["stdout"] or "")
            if hour and minute:
                loaded_time = "{:02d}:{:02d}".format(int(hour.group(1)), int(minute.group(1)))
    if installed_run_time() != hh_mm or (loaded_time and loaded_time != hh_mm):
        return {"ok": False, "reason": "wrong_time"}
    return {"ok": True, "reason": ""}


def apply_schedule(hh_mm, previous=""):
    """Render, install and check the daily run for `hh_mm`. When any step fails, the
    `previous` time (when there was one) is put back and checked too.
    {ok, restored, details}: restored is only True when the old time is proven active."""
    log = []

    def attempt(when):
        res = render_schedule(when)
        log.append((res.get("stderr") or res.get("message") or "").strip())
        if not res.get("ok"):
            return False                 # never install files from a failed render
        res = install_schedule()
        log.append((res.get("stdout") or res.get("message") or "").strip())
        verdict = schedule_verdict(when)
        if not verdict["ok"]:
            log.append("check for {}: {}".format(when, verdict["reason"]))
        return bool(res.get("ok")) and verdict["ok"]

    if attempt(hh_mm):
        return {"ok": True, "restored": False, "details": ""}
    restored = False
    if previous:
        untouched = not test_mode() and schedule_verdict(previous)["ok"]
        restored = untouched or attempt(previous)
    return {"ok": False, "restored": restored, "details": "\n".join(x for x in log if x)}


def wake_mismatch(status, hh_mm):
    """True when the Mac's daily wake-up is on but does not fit a run at `hh_mm`: it should be
    at most 5 minutes before it, or in the same minute. An unreadable time is no mismatch."""
    m = re.match(r"^(\d{1,2}):(\d{2})(?::\d{2})?\s*([AP]M)?$", (status or {}).get("time") or "", re.I)
    if not (status or {}).get("on") or not m or not re.match(r"^\d{2}:\d{2}$", hh_mm or ""):
        return False
    hour = int(m.group(1))
    if m.group(3):
        hour = hour % 12 + (12 if m.group(3).upper() == "PM" else 0)
    run = int(hh_mm[:2]) * 60 + int(hh_mm[3:])
    return (run - hour * 60 - int(m.group(2))) % 1440 > 5


def prewake_time(hh_mm):
    """Mirrors setup.sh cmd_schedule's pre-wake math: one minute before the given HH:MM
    run time, expressed as the "HH:MM:30" pmset wants. Returns None on invalid input."""
    m = re.match(r"^([01]\d|2[0-3]):([0-5]\d)$", hh_mm or "")
    if not m:
        return None
    run_h, run_m = int(m.group(1)), int(m.group(2))
    pw_h, pw_m = run_h, run_m - 1
    if pw_m < 0:
        pw_m = 59
        pw_h = (run_h - 1 + 24) % 24
    return "{:02d}:{:02d}:30".format(pw_h, pw_m)


def pmset_command(hh_mm):
    """Purely informational — the plain sudo command line, kept around for anything
    that still wants the raw string (the Home page's keep-awake toggle below runs the
    equivalent through osascript instead, so this app never needs the user's sudo
    password directly)."""
    pw = prewake_time(hh_mm)
    if pw is None:
        return None
    return "sudo pmset repeat wakeorpoweron MTWRFSU {}".format(pw)


def keep_awake_status():
    """Read-only check of the current pmset wake schedule (`pmset -g sched` needs no
    sudo). A repeat line for the "wakeorpoweron" event type means the daily pre-wake
    this app's Home-page toggle installs is active; its time is pulled out so the
    toggle always reflects reality (e.g. someone could have changed it by hand in
    Terminal), not just whatever this app last did.

    macOS actually PRINTS that event type as "wakepoweron" (no "or") in `-g sched`
    output, and shows the time 12-hour with no seconds ("5:00AM") even though it was
    set with seconds in 24-hour form — matched here against real output on a live
    Mac, not just the set command's own syntax."""
    if test_mode():
        if os.environ.get("APP_TEST_PMSET") == "on":
            return {"on": True, "time": "05:00:30", "error": ""}
        return {"on": False, "time": "", "error": ""}

    result = _run(["pmset", "-g", "sched"], timeout=10)
    if not result["ok"]:
        return {"on": False, "time": "", "error": (result["stderr"] or result["message"] or "").strip()}

    for line in result["stdout"].splitlines():
        if re.search(r"wake\w*poweron", line):
            m = re.search(r"\d{1,2}:\d{2}(?::\d{2})?\s*(?:[AP]M)?", line, re.IGNORECASE)
            return {"on": True, "time": m.group(0) if m else "", "error": ""}
    return {"on": False, "time": "", "error": ""}


def set_keep_awake(turn_on, hh_mm):
    """Flips the daily pre-wake on or off. Runs pmset directly as root via osascript's
    "with administrator privileges" clause — that makes macOS itself pop the password
    dialog, so this app's own process never sees or handles the password. Gated behind
    test_mode() like every other real system-changing call in this module; the 180s
    timeout is generous because osascript blocks on the user actually typing (or
    canceling) that dialog."""
    pw = prewake_time(hh_mm)
    if turn_on:
        cmd = "/usr/bin/pmset repeat wakeorpoweron MTWRFSU {}".format(pw or "??:??:30")
    else:
        cmd = "/usr/bin/pmset repeat cancel"

    if test_mode():
        return _stub("keep-awake toggle ({})".format("on" if turn_on else "off"), cmd)

    if turn_on and pw is None:
        return {
            "ok": False,
            "stub": False,
            "returncode": None,
            "stdout": "",
            "stderr": "",
            "message": "invalid run time",
        }

    script = 'do shell script "{}" with administrator privileges'.format(cmd)
    result = _run(["osascript", "-e", script], timeout=180)
    stderr_lower = (result["stderr"] or "").lower()
    if not result["ok"] and ("canceled" in stderr_lower or "cancelled" in stderr_lower):
        result = dict(result, message="You canceled the password dialog — nothing was changed.")
    return result


def set_run_config_keys(mapping):
    """Rewrites the value of each `KEY:` line in run_config.txt that exists — keeping
    the rest of the line byte-for-byte (inline comments, spacing, ordering) — and
    appends the keys that do not exist at the end, one per line, `KEY: value`.
    Returns True iff every key was already present in the file. Same file, same
    permissions; written atomically (temp file + replace) so a run that reads the
    config fresh mid-write never sees half of it. BRAIN-001b generalized this from
    update_run_config (MODE/MAX_APPLIES_PER_RUN) to any keys (WORKER/WORKER_MODEL)."""
    lines = []
    if os.path.isfile(paths.RUN_CONFIG):
        with open(paths.RUN_CONFIG, encoding="utf-8") as fh:
            lines = fh.readlines()

    def replace_key(lines, key, value):
        # Captures (key + colon + leading whitespace), (old value token), (everything
        # else on the line verbatim — inline-comment spacing, comment text, and the
        # trailing newline itself). DOTALL + no `$` anchor so group(3) keeps the
        # newline (a bare `(.*)$` would exclude it, silently eating the line break).
        # Only the value token is swapped, so alignment/comments are preserved exactly.
        pattern = re.compile(r"^({}:\s*)(\S+)(.*)".format(re.escape(key)), re.DOTALL)
        found = False
        out = []
        for line in lines:
            m = pattern.match(line)
            if m:
                out.append("{}{}{}".format(m.group(1), value, m.group(3)))
                found = True
            else:
                out.append(line)
        return out, found

    found = {}
    for key, value in mapping.items():
        lines, was_found = replace_key(lines, key, value)
        found[key] = was_found

    missing = ["{}: {}\n".format(key, value) for key, value in mapping.items() if not found[key]]
    if missing:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.extend(missing)

    os.makedirs(os.path.dirname(paths.RUN_CONFIG) or ".", exist_ok=True)
    tmp = paths.RUN_CONFIG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.writelines(lines)
    # Same file, same permissions — a brand-new file gets the repo's usual 0644.
    mode = 0o644
    if os.path.isfile(paths.RUN_CONFIG):
        mode = os.stat(paths.RUN_CONFIG).st_mode & 0o777
    os.chmod(tmp, mode)
    os.replace(tmp, paths.RUN_CONFIG)  # atomic — a reader never sees half a file

    return all(found.values())


def run_config_has(mapping):
    """True when run_config.txt really holds these values now (read back from disk)."""
    try:
        with open(paths.RUN_CONFIG, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return False
    return all(re.findall(r"^{}:\s*(\S+)".format(re.escape(k)), text, re.M)[:1] == [str(v)]
               for k, v in mapping.items())


def run_config_mode():
    """MODE as the run itself reads it, or ''."""
    try:
        with open(paths.RUN_CONFIG, encoding="utf-8") as fh:
            found = re.findall(r"^MODE:[ \t]*([^#\s]*)", fh.read(), re.M)
    except (OSError, UnicodeError):
        return ""
    return found[0] if len(found) == 1 else ""


def update_run_config(mode, max_applies):
    """Rewrites ONLY the MODE and MAX_APPLIES_PER_RUN keys in run_config.txt, preserving
    every other line byte-for-byte (comments, other knobs, ordering)."""
    return set_run_config_keys({"MODE": mode, "MAX_APPLIES_PER_RUN": max_applies})


# ------------------------------------------------------------------------------
# M3: schedule state + toggle + health heartbeat (read-only). Same launchd
# verbs install_schedule() already uses; the health snapshot parses the SAME
# health_status.json check_health.sh reads — but read-only and NEVER notifying
# (a UI heartbeat must not double-fire the 09:00 watchdog's notifications).
# ------------------------------------------------------------------------------

def _launchd_label(agent):
    """MULTI-002b: the launchd label for the ACTIVE user when JOBAPPLY_USER is set
    (<prefix>.<agent>-<user>), today's unsuffixed label otherwise. Per-user labels keep
    every install/toggle/remove below on THIS user's schedule and never touch another
    user's or the old single-user label."""
    user = os.environ.get("JOBAPPLY_USER") or None
    label = "{}.{}".format(label_prefix(), agent)
    return "{}-{}".format(label, user) if user else label


def _agent_installed(agent):
    """True only when the installed plist belongs to THIS checkout. The label
    derives from the macOS username, so two copies of the pipeline on one account
    (e.g. the production repo + this product install) collide on the same name —
    same guard as install_schedule: a foreign plist counts as NOT installed here,
    so no button in this app can ever load/unload the other copy's schedule."""
    dest = os.path.join(paths.LAUNCH_AGENTS_DIR, _launchd_label(agent) + ".plist")
    if not os.path.isfile(dest):
        return False
    try:
        with open(dest, encoding="utf-8", errors="replace") as fh:
            return paths.REPO_ROOT in fh.read()
    except OSError:
        return False


def _agent_loaded(agent):
    """launchctl print succeeds (rc 0) exactly when the label is loaded in the
    user's gui domain. Cheap, no side effects, safe on every view."""
    if test_mode():
        # Stub the same way install does: pretend the state the UI last wrote.
        st = state.load_state()
        return bool(st.get("schedule_loaded_" + agent, _agent_installed(agent)))
    uid = str(os.getuid())
    res = _run(["launchctl", "print", "gui/{}/{}".format(uid, _launchd_label(agent))], timeout=10)
    return bool(res["ok"])


def schedule_agent_state():
    """The Schedule/Home UI's one-stop status: install + load state of the daily
    apply agent and the health watchdog."""
    return {
        "apply": {"installed": _agent_installed("jobapply"), "loaded": _agent_loaded("jobapply")},
        "health": {"installed": _agent_installed("jobhealth"), "loaded": _agent_loaded("jobhealth")},
    }


def mail_steps_on():
    """MAILRUN-001: True only when run_config.txt has `MAIL_STEPS: on` (any case). A
    missing file, a missing line or any other value is off — the same rule
    run_scheduled.sh and check_health.sh apply (they read the first MAIL_STEPS line)."""
    try:
        with open(paths.RUN_CONFIG, encoding="utf-8") as fh:
            for line in fh:
                m = re.match(r"^MAIL_STEPS:\s*(\S*)", line)
                if m:
                    return m.group(1).lower() == "on"
    except OSError:
        pass
    return False


def health_snapshot():
    """Read-only view of output/health_status.json in check_health.sh's own
    terms (apply OK today? sweep stale >26h? last rc?), minus the notifications.
    Returns a plain dict for the Schedule + Home templates; never raises.
    MULTI-002b: the engine's run scripts write it under the per-user data root's
    output/ (JOBHEALTH_STATUS_PATH in run_scheduled.sh and friends); unset = the
    engine directory (today's path)."""
    import datetime
    import json as _json

    root = paths.DATA_ROOT or paths.ENGINE_DIR
    path = os.environ.get(
        "APP_TEST_HEALTH_STATUS",
        os.path.join(root, "output", "health_status.json"),
    )
    try:
        with open(path, encoding="utf-8") as fh:
            data = _json.load(fh)
    except (OSError, ValueError):
        data = {}

    def entry(job):
        return data.get(job) or {}

    apply_e, sweep_e = entry("apply"), entry("sweep")
    now = datetime.datetime.now()
    today = datetime.date.today().isoformat()

    def age_hh(iso):
        try:
            return round((now - datetime.datetime.fromisoformat(iso)).total_seconds() / 3600.0, 1)
        except (TypeError, ValueError):
            return None

    apply_ok_day = (apply_e.get("last_ok_end") or "")[:10]
    sweep_age = age_hh(sweep_e.get("last_ok_end"))
    mail_on = mail_steps_on()   # MAILRUN-001: off = no mail check is expected, so none is "stale"
    return {
        "exists": bool(data),
        "mail_steps": mail_on,
        "apply": {
            "ok_today": apply_ok_day == today,
            "last_ok_end": apply_e.get("last_ok_end") or "",
            "last_rc": apply_e.get("last_rc"),
            "note": apply_e.get("note") or "",
            "last_start": apply_e.get("last_start") or "",
        },
        "sweep": {
            "last_ok_end": sweep_e.get("last_ok_end") or "",
            "stale": mail_on and (sweep_age is None or sweep_age > 26),
            "age_hours": sweep_age,
        },
    }


# ------------------------------------------------------------------------------
# PAGES-001 step 2 (owner plan, 2026-12-10): the rebuilt Schedule page's checks and
# tests — the Gmail reader status + ONE read-only Gmail test call (5.2, MAIL-001),
# the writer test (5.3, WRITER-001 d / ONEAI-001), and the real "off" switch behind
# the status card (5.1). The reader check mirrors the round's own guard
# (run_scheduled.sh's MAIL_READY); both tests are ONE bounded call each and report
# only ok / a short reason — never tokens, addresses or subjects.
# ------------------------------------------------------------------------------

GMAIL_TEST_TIMEOUT_S = 30   # the cap for the one read-only Gmail call
WRITER_TEST_TIMEOUT_S = 300  # write.sh bounds its own model call at 180 s + the polish pass

WRITER_TEST_QUESTION = "Introduce yourself in two or three sentences for a job application."
WRITER_TEST_JD = (
    "About the role\n"
    "We are looking for a project coordinator to keep small teams on schedule. "
    "The work means tracking tasks, writing short updates, and preparing simple "
    "reports. Two to four years of experience with project work is helpful, and "
    "clear written English matters more than any specific tool."
)


def _reader_dir():
    """The inbox reader the ROUND reads: the checkout's claude_applicator/inbox_reader
    (run_scheduled.sh's "$DIR/inbox_reader"). Per-user tokens reach it through the
    bind_user symlinks; the venv is per-checkout, not per-user (MAIL-001: it is
    missing in this repo until setup creates it)."""
    return os.path.join(paths.ENGINE_DIR, "inbox_reader")


def gmail_reader_status():
    """'Email reader ready' (Schedule 5.2): the same test the round's mail steps use
    before sweeping (run_scheduled.sh's MAIL_READY guard) — the reader's own python
    venv exists and runs AND the modify token is in place — plus the import its
    first real call needs (googleapiclient). Read-only, local, no browser, no
    network. Returns {ready, reason}: reason "" when ready, else a short tag
    (missing_env / missing_token / broken_import) the page turns into one red line."""
    inbox = _reader_dir()
    venv_py = os.path.join(inbox, ".venv", "bin", "python")
    if not (os.path.isfile(venv_py) and os.access(venv_py, os.X_OK)):
        return {"ready": False, "reason": "missing_env"}
    if not os.path.isfile(os.path.join(inbox, "token_modify.json")):
        return {"ready": False, "reason": "missing_token"}
    res = _run([venv_py, "-c", "import googleapiclient.discovery"], timeout=30)
    if not res["ok"]:
        return {"ready": False, "reason": "broken_import"}
    return {"ready": True, "reason": ""}


READER_INSTALL_TIMEOUT_S = 180  # install_reader.sh: ~5 s fresh, more on a slow pipe


def install_mail_reader():
    """Install the email reader's Python environment (Schedule's Gmail setup, MAIL-001):
    `bash claude_applicator/inbox_reader/install_reader.sh`. The script is idempotent
    (an existing env that imports the Gmail client is left alone, ~0 s), creates
    inbox_reader/.venv from the pinned requirements.txt and prints progress on stderr
    with ONE last stdout line: "[reader] ready (<python version>)" rc 0, or
    "[reader] FAILED: <short reason>" rc 1. Returns {ok, line} — line is that ONE
    stdout line (a short failure reason when it failed). APP_TEST: a labeled stub,
    nothing is installed."""
    if test_mode():
        result = _stub("email reader install",
                       "bash claude_applicator/inbox_reader/install_reader.sh")
        result["line"] = "[reader] ready (APP_TEST stub)"
        return result
    res = _run(["bash", os.path.join(paths.ENGINE_DIR, "inbox_reader", "install_reader.sh")],
               timeout=READER_INSTALL_TIMEOUT_S)
    line = ""
    for raw in reversed((res["stdout"] or "").splitlines()):
        stripped = raw.strip()
        if stripped:
            line = stripped
            break
    ok = bool(res["ok"]) and line.startswith("[reader] ready")
    if not line:
        line = "the installer gave no answer (exit code {})".format(res["returncode"])
    return {"ok": ok, "line": line.replace("[reader] FAILED: ", "")[:200]}


def gmail_test():
    """ONE read-only Gmail call through the reader's own python (Schedule 5.2): build
    the service from the cached read-only token (gmail_auth.get_service —
    allow_consent=False, it NEVER opens a browser), list the labels AND read the
    connected account's own address with the same process's ONE
    users().getProfile(userId="me") call — so the page can show WHICH Gmail is
    connected and compare it with the profile's identity.email_external (owner,
    step-2 second follow-up: "how did it know it was my Gmail?"). Returns
    {ok, reason, address} — address "" when unknown. The address exists only in this
    dict and app_state (it is shown only on the user's own page) — never in activity
    or stdout logs; no tokens, no subjects. APP_TEST: a labeled stub, no call."""
    if test_mode():
        result = _stub("gmail read-only test", "inbox_reader/.venv/bin/python -c '<list the labels>'")
        result["reason"] = ""
        result["address"] = ""
        return result
    inbox = _reader_dir()
    venv_py = os.path.join(inbox, ".venv", "bin", "python")
    reader = gmail_reader_status()
    if not reader["ready"]:
        reasons = {
            "missing_env": "the reader is not installed on this Mac",
            "missing_token": "the reader has no Gmail token — reconnect Gmail",
            "broken_import": "the reader's Python packages are missing",
        }
        return {"ok": False, "stub": False,
                "reason": reasons.get(reader["reason"], reader["reason"])}
    script = (
        "import sys; sys.path.insert(0, {!r}); "
        "from gmail_auth import get_service, SCOPES_READONLY; "
        "svc = get_service(scopes=SCOPES_READONLY); "
        "svc.users().labels().list(userId='me').execute(); "
        "profile = svc.users().getProfile(userId='me').execute(); "
        "print('GMAIL_TEST_OK ' + str(profile.get('emailAddress', '')))"
    ).format(inbox)
    res = _run([venv_py, "-c", script], timeout=GMAIL_TEST_TIMEOUT_S)
    if res["ok"]:
        address = ""
        for raw in (res["stdout"] or "").splitlines():
            stripped = raw.strip()
            if stripped.startswith("GMAIL_TEST_OK"):
                address = stripped[len("GMAIL_TEST_OK"):].strip()
                break
        return {"ok": True, "stub": False, "reason": "", "address": address[:200]}
    reason = ""
    for raw in (res["stderr"] or "").splitlines():
        stripped = raw.strip()
        if stripped:
            reason = stripped
    return {"ok": False, "stub": False, "address": "",
            "reason": (reason or "exit code {}".format(res["returncode"]))[:140]}


def writer_test():
    """ONE real writer call (Schedule 5.3 / WRITER-001 d): write.sh answers one short
    generic question, grounded in the user's own QA bank, so the page can prove the
    writer works before a round needs it. Same call shape as a round's: a temp job
    description file, the user's data root, the SAVED worker/model (write.sh reads
    run_config.txt fresh through worker_lib's text_worker). stdout is ONE JSON
    envelope {status: answered|skip|error, answer?, reason?, model?} (exit 0/2/1);
    this returns {ok, status, answer, reason, model}. APP_TEST: a labeled stub, no
    call."""
    if test_mode():
        result = _stub(
            "writer test",
            "bash claude_applicator/writer/write.sh --type question --question '...' "
            "--jd-file <temp> --company 'Writer test' --title <profile title>",
        )
        result.update({"status": "answered",
                       "answer": "The writer answered here — APP_TEST stub (nothing was called).",
                       "reason": "", "model": "stub/zai/glm-5.3-flash"})
        return result
    if not paths.DATA_ROOT:
        return {"ok": False, "status": "error", "answer": "", "reason": "no user is logged in",
                "model": ""}
    from . import profile_io  # lazy — actions must stay import-cycle-free
    profile = profile_io.load_profile() or {}
    titles = ((profile.get("job_search") or {}).get("titles")) or []
    title = next((str(t).strip() for t in titles if str(t).strip()), "") or "General application"
    fd, jd_path = tempfile.mkstemp(prefix="jobapply-writer-test-jd.", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(WRITER_TEST_JD)
        # The same PATH app/run_app.sh gives the server (pi and claude install into
        # ~/.local/bin, which a bare env does not inherit reliably).
        env = dict(os.environ)
        env["PATH"] = ":".join(part for part in (
            os.path.join(os.path.expanduser("~"), ".local", "bin"),
            "/opt/homebrew/bin", "/usr/local/bin", env.get("PATH", ""),
        ) if part)
        res = _run(
            ["bash", os.path.join(paths.ENGINE_DIR, "writer", "write.sh"),
             "--type", "question", "--question", WRITER_TEST_QUESTION,
             "--jd-file", jd_path, "--company", "Writer test", "--title", title],
            timeout=WRITER_TEST_TIMEOUT_S, env=env,
        )
    finally:
        try:
            os.unlink(jd_path)
        except OSError:
            pass
    envelope = None
    for raw in reversed((res["stdout"] or "").splitlines()):
        stripped = raw.strip()
        if stripped.startswith("{"):
            try:
                candidate = json.loads(stripped)
            except ValueError:
                continue
            if isinstance(candidate, dict) and "status" in candidate:
                envelope = candidate
                break
    if envelope is None:
        reason = ""
        for raw in (res["stderr"] or "").splitlines():
            stripped = raw.strip()
            if stripped:
                reason = stripped
        return {"ok": False, "status": "error", "answer": "", "model": "",
                "reason": (reason or "write.sh printed no result (exit code {})".format(
                    res["returncode"]))[:200]}
    status = str(envelope.get("status") or "error")
    return {
        "ok": status == "answered",
        "status": status,
        "answer": str(envelope.get("answer") or ""),
        "reason": str(envelope.get("reason") or "")[:300],
        "model": str(envelope.get("model") or ""),
    }


def _plist_belongs_to_this_user(dest):
    """True when the plist at `dest` is this user's schedule file: it names this
    checkout's repo root, OR (per-user plists) its environment block carries this
    user's name and this user's data root. A schedule rendered by another checkout
    (the dev repo) for the SAME user and data root is still this user's — it fires
    against this user's data — so "Turn off" must be able to remove it. A plist of
    another data root stays foreign and is never touched."""
    try:
        with open(dest, "rb") as fh:
            raw = fh.read()
    except OSError:
        return False
    if paths.REPO_ROOT.encode("utf-8") in raw:
        return True
    user = os.environ.get("JOBAPPLY_USER") or None
    if not user or not paths.DATA_ROOT:
        return False
    try:
        import plistlib
        env = (plistlib.loads(raw).get("EnvironmentVariables") or {})
    except Exception:
        return False
    return (env.get("JOBAPPLY_USER") == user
            and os.path.realpath(str(env.get("JOBAPPLY_DATA") or "/nonexistent"))
            == os.path.realpath(paths.DATA_ROOT))


def uninstall_schedule():
    """The Schedule page's "Turn off" (5.1): boot BOTH of this user's agents (the daily
    round and the health check) out of launchd and remove their plists from
    ~/Library/LaunchAgents — the full off switch; afterwards no job and no plist of
    this user is left (the health check alone would alert falsely every day). Safe to
    repeat: an agent that is already gone is not an error, and a plist that is missing
    still gets a bootout of its label (an orphaned loaded job). The foreign-plist
    guard: a plist that belongs to neither this checkout nor this user's data root
    (see `_plist_belongs_to_this_user`) is NOT touched — that step fails with a plain
    sentence and the saved flags stay as they were, so the page never claims "off"
    while a job is still scheduled. APP_TEST: a labeled stub that only clears the
    persisted flags — nothing outside the repo's files."""
    steps = []
    ok = True
    if not test_mode():
        uid = str(os.getuid())
        for agent in ("jobhealth", "jobapply"):
            label = _launchd_label(agent)
            dest = os.path.join(paths.LAUNCH_AGENTS_DIR, label + ".plist")
            present = os.path.isfile(dest)
            if present and not _plist_belongs_to_this_user(dest):
                steps.append(
                    "REFUSED {} — this plist belongs to a different copy of the pipeline "
                    "or another user's data (not {}). Not touching it. To remove it "
                    "yourself: launchctl bootout gui/{}/{} && rm {}".format(
                        label, paths.REPO_ROOT, uid, label, dest))
                ok = False
                continue
            bootout = _run(["launchctl", "bootout", "gui/{}/{}".format(uid, label)], timeout=15)
            steps.append("launchctl bootout {} : rc={}".format(label, bootout["returncode"]))
            # An answer of "not found" (113) after the bootout = gone. Anything else = the
            # job may still be scheduled: stop this step and keep its plist for a retry.
            still = _run(["launchctl", "print", "gui/{}/{}".format(uid, label)], timeout=10)
            if still["returncode"] != 113:
                steps.append("STILL LOADED or not readable: {} (launchctl print rc={}) — left "
                             "its plist in place; try again".format(label, still["returncode"]))
                ok = False
                continue
            if present:
                try:
                    os.remove(dest)
                    steps.append("rm {} : ok".format(dest))
                except OSError as exc:
                    steps.append("rm {} : {}".format(dest, exc))
                    ok = False
            else:
                steps.append("SKIP rm {} — no plist (already removed)".format(label))
    if ok:
        state.update_state(schedule_installed=False, schedule_loaded_jobapply=False)
    if test_mode():
        return _stub(
            "uninstall launch agents",
            "launchctl bootout gui/$UID/<label>; rm ~/Library/LaunchAgents/<label>.plist "
            "(jobhealth + jobapply, ours only)",
        )
    return {
        "ok": ok,
        "stub": False,
        "returncode": 0 if ok else 1,
        "stdout": "\n".join(steps),
        "stderr": "" if ok else "one or more uninstall steps failed — see output above",
        "message": "Daily run turned off." if ok else "",
    }
