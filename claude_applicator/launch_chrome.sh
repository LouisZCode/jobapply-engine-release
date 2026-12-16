#!/usr/bin/env bash
# Launch the dedicated, logged-in Chrome-Agent profile with the DevTools port so the
# claude_applicator routine (Playwright MCP over CDP) can attach to it.
# Run this FIRST, then start the routine. Never let Playwright spawn its own Chrome:
# a direct-spawned Chrome can't reach the macOS Keychain, lands logged-out, and has
# deleted the li_at cookie before. See claude_applicator/CLAUDE.md.
#
# PORT-001 (BRAIN-003 Stage 3a): a taken DevTools port must not make the round drive
# another browser. When the configured port answers /json/version but the listener is
# NOT "Google Chrome" (or the port is taken without answering DevTools at all), walk up
# to the first free port (at most 20 tries), launch there, and report the chosen port
# BOTH as the LAST stdout line `CDP_PORT=<n>` and in `$DATA_ROOT/output/cdp_port` —
# run_scheduled.sh / apply_one.sh read one of the two and export JOBAPPLY_CDP_PORT for
# the worker. A listener named exactly "Google Chrome" on ANY walked port is reused.
set -uo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# MULTI-001: per-user overrides. Defaults keep today's behavior byte-identical.
DATA_ROOT="${JOBAPPLY_DATA:-$DIR}"
PROFILE="${JOBAPPLY_CHROME_PROFILE:-$HOME/Library/Application Support/Google/Chrome-Agent}"
CONFIGURED_PORT="${JOBAPPLY_CDP_PORT:-9222}"
CDP_PORT_FILE="$DATA_ROOT/output/cdp_port"
mkdir -p "$DATA_ROOT/output"
URL="https://www.linkedin.com/feed/"

# PORT-002: 9223 is the owner's Pi Brave DevTools port (pi sessions' Playwright attaches there) — never launch on it.
RESERVED_PORTS=" 9223 "

# DevTools answer check. `-f` matters: plain `curl -s` treats a 404 from a foreign HTTP
# server as "Chrome up". `--max-time 2` matters: a non-HTTP listener would hang the old
# check forever.
_devtools_up() {
  curl -sf --max-time 2 "http://127.0.0.1:$1/json/version" >/dev/null 2>&1
}

# Who listens on the port? The `-F pc` FIELD form prints the FULL command name (verified
# on this Mac, lsof 4.91: `cBrave Browser`, real space) — the column form truncates to
# 9 chars with an escaped space (`Brave\x20`). Empty output = nothing listens. Our own
# Chrome is exactly the name "Google Chrome".
_listener_name() {
  lsof -nP -iTCP:"$1" -sTCP:LISTEN -F pc 2>/dev/null | sed -n 's/^c//p' | head -1
}

# Decide the port: the configured one first, then walk up, at most 20 tries. Our own
# Chrome (listener "Google Chrome" AND a DevTools answer) is reused at ANY step of the
# walk; anything else answering or holding a port is a conflict and we move on.
REUSED=0
CDP_PORT=""
P="$CONFIGURED_PORT"
for _ in $(seq 1 20); do
  NAME="$(_listener_name "$P")"
  if _devtools_up "$P"; then
    if [[ "$NAME" == "Google Chrome" ]]; then
      CDP_PORT="$P"; REUSED=1
      echo "Chrome already up on :${CDP_PORT} — reusing it (not relaunching)."
      break
    fi
    echo "CDP_PORT_IN_USE=${P}: ${NAME:-unknown}"
    echo "port ${P} answers DevTools but is held by '${NAME:-unknown}' — not our Chrome; trying the next port"
  elif [[ -n "$NAME" ]]; then
    echo "CDP_PORT_IN_USE=${P}: ${NAME}"
    echo "port ${P} is taken by '${NAME}' (no DevTools answer) — trying the next port"
  else
    # PORT-002: a free but reserved port is skipped (our Chrome REUSED there stays fine,
    # the branch above); a reserved port still counts as one of the 20 tries.
    case "$RESERVED_PORTS" in
      *" $P "*)
        echo "CDP_PORT_RESERVED=${P}"
        echo "port ${P} is reserved (PORT-002) — trying the next port"
        ;;
      *)
        CDP_PORT="$P"
        break
        ;;
    esac
  fi
  P=$(( P + 1 ))
done

if [[ -z "$CDP_PORT" ]]; then
  echo "no free DevTools port in ${CONFIGURED_PORT}..$((CONFIGURED_PORT + 19)) — NOT launching Chrome (PORT-001)" >&2
  exit 1
fi

if (( ! REUSED )); then
  LOCK="$PROFILE/SingletonLock"
  if [ -L "$LOCK" ]; then
    PID="$(readlink "$LOCK" | sed 's/.*-//')"
    if [ -z "$PID" ] || ! kill -0 "$PID" 2>/dev/null; then
      echo "clearing stale SingletonLock"; rm -f "$LOCK"
    else
      echo "A Chrome is already running on this profile (PID $PID) WITHOUT the debug port."
      echo "Quit that window, then re-run this script."; exit 1
    fi
  fi
  echo "launching Chrome (profile: ${PROFILE}, port: ${CDP_PORT}) ..."
  # BROWSER-002 (2026-12-12, TL-016): Chrome's own background flags — the same three
  # Playwright adds when IT launches Chrome. Without them Chrome backgrounded/occluded
  # pages stop receiving animation frames, and the browser tool's click ('stable' check)
  # then times out whenever another window of THIS Chrome lies over the page. Measured
  # fix for that case in TL-016; a hidden CURRENT TAB is covered by the template's
  # tabs-to-front rule + the wrappers' probe-tab close. NOTE: a REUSED Chrome keeps
  # whatever flags it was first launched with — an old Chrome without them still needs
  # the bring-to-front rule; quit it once to pick these up.
  open -na "Google Chrome" --args \
    --user-data-dir="$PROFILE" \
    --remote-debugging-port="${CDP_PORT}" \
    --disable-backgrounding-occluded-windows \
    --disable-renderer-backgrounding \
    --disable-background-timer-throttling \
    "$URL"
fi

# Wait for the DevTools endpoint, then report tab + login state.
for _ in $(seq 1 20); do
  _devtools_up "$CDP_PORT" && break
  sleep 1
done

# PORT-001: the tab/login report decides the report contract. When it fails (endpoint
# not reachable after a launch), exit with its rc and write NOTHING — the wrappers then
# fall back to the configured port rather than driving an unverified endpoint.
REPORT_RC=0
curl -s "http://127.0.0.1:${CDP_PORT}/json" | python3 -c "import sys,json
try: d=json.load(sys.stdin)
except Exception: print('CDP endpoint not reachable — launch may have failed'); raise SystemExit(1)
pages=[t for t in d if t.get('type')=='page']
for t in pages: print('tab:', t.get('url'),'||',t.get('title'))
print('OK: logged in' if any('/feed' in (t.get('url') or '') for t in pages)
      else 'NOTE: not on /feed — if it shows the login page, log in once in this window')" || REPORT_RC=$?
if (( REPORT_RC != 0 )); then
  exit "$REPORT_RC"
fi

# PORT-001 report: the chosen port, as the file (read by the wrappers before their CDP
# probes) AND as the very LAST stdout line `CDP_PORT=<n>` — reuse and fresh launch alike.
printf '%s\n' "$CDP_PORT" > "$CDP_PORT_FILE"
echo "CDP_PORT=${CDP_PORT}"
