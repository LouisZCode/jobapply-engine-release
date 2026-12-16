#!/usr/bin/env bash
# inbox_reader/install_reader.sh — create the email reader's Python environment
# (MAIL-001, 2026-12-10). The round reads mail only when inbox_reader/.venv/bin/python
# exists (run_scheduled.sh MAIL_READY guard); before this script nothing created it, so a
# connected Gmail was never read. Idempotent: an existing env that imports the Gmail
# client is left alone. Called by the app ("Set up Gmail" on Schedule) and by hand.
#
# Python: the base interpreter of the app's own venv (the one the tower already proved
# works on this Mac), else the macOS system python3. Packages: requirements.txt (pinned).
# Output: progress on stderr; ONE last line on stdout:
#   "[reader] ready (<python version>)"      rc 0
#   "[reader] FAILED: <short reason>"         rc 1
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$HERE/../.." && pwd)"
VENV="$HERE/.venv"
REQ="$HERE/requirements.txt"

fail() { printf '[reader] FAILED: %s\n' "$1"; exit 1; }
check_import() { "$VENV/bin/python" -W ignore -c "import googleapiclient.discovery, google_auth_oauthlib.flow" >/dev/null 2>&1; }

if [[ -x "$VENV/bin/python" ]] && check_import; then
  printf '[reader] ready (%s)\n' "$("$VENV/bin/python" -c 'import platform; print(platform.python_version())')"
  exit 0
fi

[[ -s "$REQ" ]] || fail "requirements.txt missing next to install_reader.sh"

BASE_PY=""
if [[ -x "$REPO_ROOT/app/.venv/bin/python3" ]]; then
  BASE_PY="$("$REPO_ROOT/app/.venv/bin/python3" -c 'import sys; print(getattr(sys, "_base_executable", "") or "")' 2>/dev/null)"
fi
[[ -n "$BASE_PY" && -x "$BASE_PY" ]] || BASE_PY="/usr/bin/python3"
[[ -x "$BASE_PY" ]] || fail "no Python found (looked for the app's Python and /usr/bin/python3)"

# A half-made env (no python, or imports fail) is rebuilt from scratch.
rm -rf "$VENV"
"$BASE_PY" -m venv "$VENV" >&2 || fail "could not create the environment with $BASE_PY"
"$VENV/bin/python" -m pip install --quiet --disable-pip-version-check -r "$REQ" >&2 \
  || { rm -rf "$VENV"; fail "package install failed (is the Mac online?)"; }
check_import || { rm -rf "$VENV"; fail "packages installed but the Gmail client does not import"; }
printf '[reader] ready (%s)\n' "$("$VENV/bin/python" -c 'import platform; print(platform.python_version())')"
