#!/usr/bin/env python3
"""browser_recover.py — WAKE-001: bring a hidden JobApply tab back to the screen.

Called by browser_selftest.py when the tab the browser tool will drive reads
`document.visibilityState == "hidden"` (BROWSER-002: a hidden page gets no
animation frames, so every browser_click in the round would time out). Before
WAKE-001 the round stopped there (rc 67). The 2026-12-15 05:00 round stopped that
way with nobody at the Mac; TL-068 showed the lock screen and a dark display alone
do NOT hide the tab, and the macOS log showed a second (external) display at 05:00.
Whatever the cause, the same few steps put a window back where Chrome draws it:

    1. wake the display (macOS `caffeinate -u -t 2`; it works behind the lock
       screen too, TL-068 part 1);
    2. find the tab over CDP (`/json/list`: the page whose URL matches --url,
       else the first page);
    3. Browser.getWindowForTarget -> if the window is minimized / maximized /
       fullscreen, set it to "normal";
    4. move the window to the top-left of the PRIMARY screen (CDP screen
       coordinates start there), at most 1280x800 — a window left on a screen
       that slept or vanished comes back onto one that exists;
    5. Target.activateTarget -> the tab is the front tab of its window and the
       window is ordered front.

It never navigates, clicks, types or reads page content. It prints ONE JSON line
(the diagnosis: lock state, display count, window before/after, what it did) and
exits 0 when every CDP step answered, 1 otherwise. browser_selftest.py then reads
the visibility again through the SAME Playwright tool and decides.

Safety: under the test suite (APP_TEST=1) it does nothing and says so — a test
must never move a real Chrome window (tests point JOBAPPLY_BROWSER_RECOVER_CMD
at a fake).

Stdlib only, Python 3.9+. A minimal WebSocket client (text frames, client
masking) is enough for the five CDP calls.
"""
import argparse
import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.parse
import urllib.request

HTTP_TIMEOUT = 5.0
WS_TIMEOUT = 8.0
MAX_WIDTH = 1280
MAX_HEIGHT = 800
PARK_LEFT = 40
PARK_TOP = 40


# ---------------------------------------------------------------- CDP over HTTP

def http_json(port, path):
    with urllib.request.urlopen("http://127.0.0.1:%d%s" % (port, path), timeout=HTTP_TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def pick_target(pages, url_hint):
    """The page the browser tool drives: exact URL match, else the same URL without
    query/fragment, else the first page. None when there is no page."""
    if not pages:
        return None
    if url_hint:
        for p in pages:
            if p.get("url") == url_hint:
                return p
        base = url_hint.split("#", 1)[0].split("?", 1)[0]
        for p in pages:
            if (p.get("url") or "").split("#", 1)[0].split("?", 1)[0] == base:
                return p
    return pages[0]


# ---------------------------------------------------------------- minimal WebSocket

class WS(object):
    """Just enough RFC 6455 for CDP: one connection, text frames, client masking."""

    def __init__(self, url, timeout=WS_TIMEOUT):
        u = urllib.parse.urlparse(url)
        self.sock = socket.create_connection((u.hostname, u.port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = u.path + (("?" + u.query) if u.query else "")
        req = ("GET %s HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\n"
               "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
               "Sec-WebSocket-Version: 13\r\n\r\n" % (path, u.hostname, u.port, key))
        self.sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise IOError("websocket handshake: connection closed")
            buf += chunk
        head, self.buf = buf.split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n", 1)[0]
        if b" 101" not in status:
            raise IOError("websocket handshake refused: %s" % status.decode("latin-1"))

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise IOError("websocket closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send_text(self, text):
        payload = text.encode("utf-8")
        header = bytearray([0x81])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack("!H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", n)
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + mask + masked)

    def recv_text(self):
        parts = []
        while True:
            b1, b2 = self._read(2)
            fin, opcode = b1 & 0x80, b1 & 0x0F
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack("!H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._read(8))[0]
            mask = self._read(4) if (b2 & 0x80) else None
            data = self._read(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 0x8:
                raise IOError("websocket closed by Chrome")
            if opcode in (0x9, 0xA):      # ping / pong: not used by CDP, skip
                continue
            parts.append(data)
            if fin:
                return b"".join(parts).decode("utf-8", "replace")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class CDP(object):
    def __init__(self, ws_url):
        self.ws = WS(ws_url)
        self.next_id = 0

    def call(self, method, params=None):
        self.next_id += 1
        mid = self.next_id
        self.ws.send_text(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv_text())
            if msg.get("id") != mid:
                continue                    # an event — not ours
            if "error" in msg:
                raise IOError("%s: %s" % (method, (msg["error"] or {}).get("message", msg["error"])))
            return msg.get("result") or {}

    def close(self):
        self.ws.close()


# ---------------------------------------------------------------- machine state (diagnosis)

def screen_locked():
    """True / False on macOS (the session's CGSSessionScreenIsLocked flag); None elsewhere."""
    if sys.platform != "darwin":
        return None
    try:
        out = subprocess.run(["ioreg", "-n", "Root", "-d1"], capture_output=True,
                             text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return 'CGSSessionScreenIsLocked"=Yes' in out


def display_count():
    """How many displays macOS lists right now (None when unknown)."""
    if sys.platform != "darwin":
        return None
    try:
        out = subprocess.run(["system_profiler", "-json", "SPDisplaysDataType"],
                             capture_output=True, text=True, timeout=15).stdout
        data = json.loads(out)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    n = 0
    for gpu in data.get("SPDisplaysDataType", []):
        n += len(gpu.get("spdisplays_ndrvs") or [])
    return n


def wake_display():
    """`caffeinate -u -t 2`: declares the user active, which turns the display on even
    behind the lock screen (TL-068). macOS only; False when not done."""
    if sys.platform != "darwin" or not shutil.which("caffeinate"):
        return False
    try:
        subprocess.run(["caffeinate", "-u", "-t", "2"], timeout=6)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def window_info(cdp, target_id):
    res = cdp.call("Browser.getWindowForTarget", {"targetId": target_id})
    b = res.get("bounds") or {}
    return res.get("windowId"), {k: b.get(k) for k in ("windowState", "left", "top", "width", "height")}


# ---------------------------------------------------------------- the recovery

def recover(port, url_hint=None, wake=True):
    """Run the five steps once. Returns the diagnosis dict (never raises)."""
    diag = {"ok": False, "port": port, "locked": screen_locked(), "displays": display_count()}
    if os.environ.get("APP_TEST") == "1":
        diag["error"] = "skipped under the test suite (APP_TEST=1)"
        return diag
    diag["display_woken"] = wake_display() if wake else False
    cdp = None
    try:
        pages = [t for t in http_json(port, "/json/list") if t.get("type") == "page"]
        diag["pages"] = len(pages)
        target = pick_target(pages, url_hint)
        if target is None:
            diag["error"] = "no page in this Chrome"
            return diag
        ws_url = http_json(port, "/json/version").get("webSocketDebuggerUrl")
        if not ws_url:
            diag["error"] = "no browser websocket in /json/version"
            return diag
        cdp = CDP(ws_url)
        tid = target.get("id")
        win_id, before = window_info(cdp, tid)
        diag["window_before"] = before
        if before.get("windowState") not in (None, "normal"):
            cdp.call("Browser.setWindowBounds", {"windowId": win_id, "bounds": {"windowState": "normal"}})
            time.sleep(0.5)
            _, cur = window_info(cdp, tid)
        else:
            cur = before
        width = min(cur.get("width") or MAX_WIDTH, MAX_WIDTH)
        height = min(cur.get("height") or MAX_HEIGHT, MAX_HEIGHT)
        cdp.call("Browser.setWindowBounds", {"windowId": win_id, "bounds": {
            "left": PARK_LEFT, "top": PARK_TOP, "width": width, "height": height}})
        cdp.call("Target.activateTarget", {"targetId": tid})
        time.sleep(0.5)
        _, after = window_info(cdp, tid)
        diag["window_after"] = after
        diag["ok"] = True
    except Exception as exc:  # never raise: the self-test decides from the visibility
        diag["error"] = str(exc).replace("\n", " ")[:160]
    finally:
        if cdp is not None:
            cdp.close()
    return diag


def main(argv=None):
    ap = argparse.ArgumentParser(prog="browser_recover.py",
                                 description="WAKE-001: bring a hidden JobApply tab back to the screen.")
    ap.add_argument("--port", type=int, required=True, help="CDP port of the JobApply Chrome")
    ap.add_argument("--url", default=None, help="URL of the tab the browser tool drives")
    ap.add_argument("--no-wake", action="store_true", help="do not wake the display")
    args = ap.parse_args(argv)
    diag = recover(args.port, args.url, wake=not args.no_wake)
    print(json.dumps(diag, sort_keys=True))
    return 0 if diag.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
