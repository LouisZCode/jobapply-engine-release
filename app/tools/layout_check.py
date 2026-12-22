#!/usr/bin/env python3
"""app/tools/layout_check.py — RESP-001 responsive layout check.

Opens every app page at several window sizes in the system's headless Chrome and
fails on sideways scrolling, content past the viewport or its card, clipped text
(outside a designed ellipsis), and overlapping sibling cards. No dependency beyond
Chrome itself: each page×size is one

    chrome --headless --dump-dom --window-size=W,H --virtual-time-budget=… <url?layoutcheck=1>

run; the page (server.py's APP_TEST-only injection of app/static/layoutcheck.js)
writes a JSON verdict into <script type="application/json" id="layoutcheck">, which
this script reads from the dumped DOM. Chrome is found the same way the CV PDF
render finds it (cv_render.chrome_bin: JOBAPPLY_CV_CHROME, then /Applications).

It starts nothing itself: point it at a running APP_TEST server, seeded but
session-less (JOBAPPLY_DATA set, no JOBAPPLY_USER), e.g.

    APP_TEST=1 JOBAPPLY_PORT=8812 \
      JOBAPPLY_DATA=$(mktemp -d) JOBAPPLY_USERS_DIR=$(mktemp -d) \
      app/.venv/bin/python3 app/server.py &          # stop it when done

    APP_TEST=1 app/.venv/bin/python3 app/tools/layout_check.py --base http://127.0.0.1:8812

Prints one line per page×size (OK / the offending selectors + rules) and a summary;
exits non-zero on any failure (2 = no Chrome, 3 = server unreachable, 1 = failures).
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.dirname(TOOLS_DIR)
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

PAGES = [
    "/",                          # Home
    "/setup",                     # the one setup page
    "/profile",                   # Profile — CVs
    "/profile/about",             # Profile — About you
    "/profile/cv/sync",           # Profile — CV sync review (CVSYNC-001; no stored
                                  # proposals on a bare server -> redirects to
                                  # /profile, whose verdict the tool then reads)
    "/documents",                 # Profile — Background
    "/connections",
    "/schedule",
    "/dashboard",
    "/dashboard/ready",
    "/dashboard/almost",
    "/dashboard/dont-apply",
    "/feedback",
    "/login",
]
SIZES = [(960, 640), (1220, 840), (1600, 1000), (2200, 1300)]
BUDGET_MS = 4000       # virtual-time budget per run (ms) — timers fast-forward
CHROME_TIMEOUT_S = 40  # per run, hard wall-clock cap

VERDICT_RE = re.compile(
    r'<script type="application/json" id="layoutcheck">(\{.*?\})</script>',
    re.DOTALL)


def chrome_bin():
    """Same finder as the CV PDF render (env override first)."""
    from lib import cv_render
    return cv_render.chrome_bin()


def dump_dom(chrome, url, width, height, workdir):
    cmd = [
        chrome,
        "--headless",
        "--disable-gpu",
        "--no-first-run",
        "--hide-scrollbars",
        "--user-data-dir=" + os.path.join(workdir, "profile"),
        "--window-size=%d,%d" % (width, height),
        "--virtual-time-budget=%d" % BUDGET_MS,
        "--dump-dom",
        url,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          timeout=CHROME_TIMEOUT_S)
    return proc.stdout or ""


def one_run(chrome, base, path, width, height, workdir):
    url = base.rstrip("/") + path + ("&" if "?" in path else "?") + "layoutcheck=1"
    dom = dump_dom(chrome, url, width, height, workdir)
    matches = VERDICT_RE.findall(dom)
    if not matches:
        return {"ok": False, "problems": [
            {"rule": "no-verdict", "sel": "-", "text": "",
             "detail": "page did not produce a layoutcheck verdict "
                       "(script missing or page did not render)"}]}
    try:
        verdict = json.loads(matches[-1].replace("\\u003c", "<"))
    except ValueError as exc:
        return {"ok": False, "problems": [
            {"rule": "bad-verdict", "sel": "-", "text": "", "detail": str(exc)}]}
    return verdict


def fmt_problem(p):
    sel = p.get("sel", "?")
    rule = p.get("rule", "?")
    detail = p.get("detail", "")
    text = p.get("text", "")
    bits = [rule, sel]
    if text:
        bits.append('"%s"' % text)
    if detail:
        bits.append(detail)
    return " · ".join(bits)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--base", default=os.environ.get("JOBAPPLY_LAYOUT_BASE",
                                                     "http://127.0.0.1:8812"))
    ap.add_argument("--pages", default="", help="comma-separated paths (default: all)")
    ap.add_argument("--sizes", default="",
                    help="comma-separated WxH (default: 960x640,1220x840,1600x1000,2200x1300)")
    args = ap.parse_args()

    chrome = chrome_bin()
    if not chrome:
        print("NO CHROME — layout check cannot run (set JOBAPPLY_CV_CHROME).")
        return 2

    pages = [p.strip() for p in args.pages.split(",") if p.strip()] or PAGES
    sizes = SIZES
    if args.sizes:
        sizes = []
        for part in args.sizes.split(","):
            w, h = part.strip().lower().split("x")
            sizes.append((int(w), int(h)))

    import urllib.request
    try:
        with urllib.request.urlopen(args.base.rstrip("/") + "/health", timeout=5) as r:
            if r.status != 200:
                raise OSError("health %s" % r.status)
    except Exception as exc:
        print("SERVER UNREACHABLE at %s (/health: %s) — start it first, see the docstring." % (args.base, exc))
        return 3

    workdir = tempfile.mkdtemp(prefix="layoutcheck-")
    fails = 0
    total = 0
    for (w, h) in sizes:
        for path in pages:
            total += 1
            verdict = one_run(chrome, args.base, path, w, h, workdir)
            label = "%5dx%-5d %-26s" % (w, h, path)
            if verdict.get("ok"):
                print("%s OK" % label)
            else:
                fails += 1
                print("%s FAIL" % label)
                for p in verdict.get("problems", []):
                    print("        %s" % fmt_problem(p))

    print("%d/%d page×size OK" % (total - fails, total))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
