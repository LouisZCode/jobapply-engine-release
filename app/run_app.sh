#!/usr/bin/env bash
# app/run_app.sh — bootstrap + start the local setup web app.
#
# Creates a private venv under app/.venv (gitignored) the first time it runs, installs the
# packages the app needs from app/requirements.txt (pinned — see the file for why) if missing,
# then starts the FastAPI app (served by uvicorn) bound to 127.0.0.1 only and opens it in
# the default browser.
#
# Works from any CWD — everything is derived from this script's own location, never
# from the caller's working directory.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
VENV_DIR="$SCRIPT_DIR/.venv"
PORT="${JOBAPPLY_PORT:-8765}"
HOST=127.0.0.1
export JOBAPPLY_PORT="$PORT"

# Tools installed per user must be visible no matter who starts this script. An app opened
# from Finder/Dock (the JobApply desktop app) and launchd hand us a minimal PATH
# (/usr/bin:/bin:/usr/sbin:/sbin) — without this line the app cannot find the Claude CLI in
# ~/.local/bin (its native installer), Homebrew's python3/node/uv, or an Intel Mac's
# /usr/local/bin. Same line as claude_applicator/run_scheduled.sh.
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

if ! command -v python3 >/dev/null 2>&1; then
  echo "ERROR: python3 not found on PATH — install Python 3 first." >&2
  exit 1
fi

# Python floor: the pinned runtime (app/requirements.txt) is proven on 3.9 and 3.15.
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1; then
  echo "ERROR: Python 3.9 or newer is required — \"$(command -v python3)\" is $(python3 --version 2>&1 | cut -d' ' -f2)." >&2
  echo "       Install a current Python 3 (e.g. https://www.python.org/downloads/macos/) and retry." >&2
  exit 1
fi

if [[ ! -d "$VENV_DIR" ]]; then
  echo "[run_app] creating venv at $VENV_DIR ..."
  python3 -m venv "$VENV_DIR"
elif ! "$VENV_DIR/bin/python3" -c 'import sys' >/dev/null 2>&1; then
  # The Python it was made with is gone (an update, or Xcode removed): the folder is there but
  # nothing in it runs. It holds only installed packages, so build it again.
  echo "[run_app] the app's Python no longer runs — rebuilding $VENV_DIR ..."
  python3 -m venv --clear "$VENV_DIR"
fi

PY="$VENV_DIR/bin/python3"
PIP="$VENV_DIR/bin/pip"

# Install only what's missing, quietly.
NEED_INSTALL=0
"$PY" -c "import fastapi" >/dev/null 2>&1 || NEED_INSTALL=1
"$PY" -c "import uvicorn" >/dev/null 2>&1 || NEED_INSTALL=1
"$PY" -c "import multipart" >/dev/null 2>&1 || NEED_INSTALL=1
"$PY" -c "import jinja2" >/dev/null 2>&1 || NEED_INSTALL=1
"$PY" -c "import yaml" >/dev/null 2>&1 || NEED_INSTALL=1
"$PY" -c "import pypdf" >/dev/null 2>&1 || NEED_INSTALL=1
# google-auth(-oauthlib): only the onboarding wizard's Gmail consent flow needs it
# (app/lib/gmail_connect.py); a plain "skip Gmail" install works without them.
"$PY" -c "import google.oauth2" >/dev/null 2>&1 || NEED_INSTALL=1
"$PY" -c "import google_auth_oauthlib" >/dev/null 2>&1 || NEED_INSTALL=1
if [[ "$NEED_INSTALL" -eq 1 ]]; then
  echo "[run_app] installing the pinned runtime from app/requirements.txt into the venv ..."
  "$PIP" install --quiet --upgrade pip >/dev/null 2>&1
  "$PIP" install --quiet -r "$SCRIPT_DIR/requirements.txt"
fi

echo "[run_app] starting server on http://${HOST}:${PORT} ..."

# Open the browser shortly after the server starts listening. Backgrounded so it
# doesn't block server startup; a short sleep gives uvicorn time to bind the port.
# Skipped entirely when an embedding shell (the Electron tower) sets JOBAPPLY_NO_BROWSER=1.
if [[ "${JOBAPPLY_NO_BROWSER:-0}" != "1" ]]; then
  ( sleep 1; open "http://${HOST}:${PORT}" >/dev/null 2>&1 ) &
fi

cd "$REPO_ROOT"

# MULTI-002: when JOBAPPLY_DATA is already set at launch (tests, development, the old
# single-user way) nothing changes — plain exec, no login page, no loop. Otherwise this
# is the switch loop: the server ends itself with exit code 62 to ask for a restart as
# another user (or as the login page). It writes the next user (or "login") to
# <users dir>/.switch; we read it, export that user's env from their user.json and start
# the server again on the same port. Never abort on the server's exit code (no set -e
# here; keep set -uo pipefail).
if [[ -n "${JOBAPPLY_DATA:-}" ]]; then
  exec "$PY" "$SCRIPT_DIR/server.py"
fi

export JOBAPPLY_USERS_DIR="${JOBAPPLY_USERS_DIR:-${JOBAPPLY_ENGINE_HOME:-$HOME/JobApply}/users}"

# REOPEN-001 (2026-12-03): in the loop below the server runs as a CHILD of this
# script — a plain SIGTERM to us used to kill only bash and orphan the server (the
# tower's old single-signal stop depended on the pre-MULTI-002 `exec`). The tower
# now kills the whole process group; this trap is the second half of the contract:
# a TERM/INT/HUP that reaches ONLY this script (`kill <pid>` in a terminal, a
# closing window, launchd) is forwarded to the server child, and both go down
# together. bash 3.2-compatible: numeric signals only.
SERVER_PID=""
stop_with_server() {
  SIG="$1"
  if [[ -n "$SERVER_PID" ]] && kill -0 "$SERVER_PID" 2>/dev/null; then
    kill -"$SIG" "$SERVER_PID" 2>/dev/null
    wait "$SERVER_PID" 2>/dev/null
  fi
  exit $((128 + SIG))
}
trap 'stop_with_server 15' TERM
trap 'stop_with_server 2'  INT
trap 'stop_with_server 1'  HUP

# One place that turns a user name (or empty / "login" / a name without a
# user.json) into that user's environment. Used by the first start (reopen as the
# last user) and by every exit-62 switch below — the same env export both times.
apply_user_env() {
  WHO="$1"
  if [[ -z "$WHO" || "$WHO" == "login" || ! -f "$JOBAPPLY_USERS_DIR/$WHO/user.json" ]]; then
    unset JOBAPPLY_DATA JOBAPPLY_USER JOBAPPLY_CHROME_PROFILE JOBAPPLY_CDP_PORT
    echo "[run_app] login page"
    return
  fi
  # data_root, chrome_profile, cdp_port — one line, tab-separated (chrome_profile
  # contains spaces, so the separator must not be a plain space).
  LINE="$("$PY" -c 'import json,sys
u = json.load(open(sys.argv[1]))
print(u["data_root"] + "\t" + u["chrome_profile"] + "\t" + str(u["cdp_port"]))' "$JOBAPPLY_USERS_DIR/$WHO/user.json")"
  IFS=$'\t' read -r DATA_ROOT CHROME_PROFILE CDP_PORT <<< "$LINE"
  export JOBAPPLY_DATA="$DATA_ROOT" JOBAPPLY_USER="$WHO" \
         JOBAPPLY_CHROME_PROFILE="$CHROME_PROFILE" JOBAPPLY_CDP_PORT="$CDP_PORT"
  echo "[run_app] user: $WHO"
}

# The next user the server asked for: it writes <users dir>/.switch before its
# exit-62 ("login" after a logout). Empty output when the file does not exist.
pending_switch() {
  if [[ -f "$JOBAPPLY_USERS_DIR/.switch" ]]; then
    tr -d '[:space:]' < "$JOBAPPLY_USERS_DIR/.switch"
  fi
}

# REOPEN-001: the app reopens as its last user. .switch survives an app restart and
# names whoever was active when it was closed; logout writes "login", so a
# logged-out app reopens on the login page. No file at all (first ever run) → login.
apply_user_env "$(pending_switch)"

# MULTI-002 switch loop, REOPEN-001 process shape: the server runs in the
# background so `wait` can be interrupted by the traps above; exit 62 still means
# "restart me as .switch's user, same port". Any other exit code ends the loop (the
# tower's supervisor takes it from there — one automatic restart, then an error).
while true; do
  "$PY" "$SCRIPT_DIR/server.py" &
  SERVER_PID=$!
  wait "$SERVER_PID"
  CODE=$?
  SERVER_PID=""
  if [[ "$CODE" -ne 62 ]]; then
    exit "$CODE"
  fi
  apply_user_env "$(pending_switch)"
done
