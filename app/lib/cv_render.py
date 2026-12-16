"""app/lib/cv_render.py — the house-style HTML + PDF render (CV-001 Phase A;
house style reworked CV-002 (a), owner pick Proposal-1 2026-12-13).

render_html(data) fills app/templates/cv/house.html (THE one house style:
one column, standard headings, real bullet lists with hanging indents, ink
body + the single accent #1F4E79 on structure — see the template header for
the research rules it follows) with the CV's JSON data.
render_pdf(html, dest_pdf) prints it through headless Chrome — the same proven
pattern as the engine's write.sh render_letter_pdf: throwaway --user-data-dir,
--no-pdf-header-footer, a watchdog that kills Chrome after ~20 s, success =
non-empty file. It NEVER touches the engine's Chrome profiles or CDP ports.

Chrome lookup: env JOBAPPLY_CV_CHROME first (tests point it at a stub), then
paths.CHROME_APP_CANDIDATES. Everything blocking here runs off the event loop
(the routes call it through asyncio.to_thread) — DEADLOCK-001's rule.
"""
import hashlib
import os
import shutil
import subprocess
import tempfile
import threading

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup, escape

from . import paths

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TEMPLATE_DIR = os.path.join(APP_DIR, "templates", "cv")

# Its own minimal environment: the CV template is a standalone print document,
# not an app page (no layout.html, no url_for) — and it must escape.
_env = Environment(
    loader=FileSystemLoader(_TEMPLATE_DIR),
    autoescape=select_autoescape(default=True, default_for_string=True),
)

RENDER_TIMEOUT_S = 20


class CvRenderError(Exception):
    """A failed PDF render. `raw` is the Chrome log tail for the Details block;
    `chrome_missing` separates "no Chrome installed" from "render went wrong"."""

    def __init__(self, raw, chrome_missing=False):
        super().__init__(raw)
        self.raw = raw or ""
        self.chrome_missing = chrome_missing


def chrome_bin():
    """The Chrome executable to print with, or None when none is installed."""
    override = os.environ.get("JOBAPPLY_CV_CHROME")
    if override:
        return override
    for app_dir in paths.CHROME_APP_CANDIDATES:
        binary = os.path.join(app_dir, "Contents", "MacOS", "Google Chrome")
        if os.path.exists(binary):
            return binary
    return None


# --- view model ---------------------------------------------------------------
# The template loops over prepared rows so the house.html markup stays small
# (headrow/lhs/rhs, proj, stack, …); highlights arrive as {lead, rest} bullet
# dicts (bold lead-in split happens here, escaped, never |safe in the template).
# preview=True (the editor's live view) fills every empty field with a grey
# placeholder span (.ph) and keeps wholly-empty entries as placeholder rows;
# preview=False — THE PRINTOUT — never emits a placeholder and hides empty
# fields/entries exactly as before (byte-identical output for filled data).


def _has_content(entry, fields, list_field=None):
    """True when a repeatable entry carries at least one real value — the check
    validate() applied before it started keeping the editor's empty starter
    rows; the print applies it so an empty row never reaches the PDF."""
    if any((entry.get(k) or "").strip() for k in fields):
        return True
    return bool(list_field and (entry.get(list_field) or []))


def _dates(start, end):
    start, end = (start or "").strip(), (end or "").strip()
    if start and end:
        return "{} – {}".format(start, end)
    return start or end


# CV-002 (a): a highlight that opens with a short name followed by " — " (em
# dash with spaces) reads as a bold lead-in (owner example: "TubeText —
# YouTube transcription…"). The name counts as a lead-in only when it is ≤ 40
# characters and carries no sentence punctuation — anything else (a longer or
# punctuated first part, or no dash at all) prints as one plain bullet.
_LEADIN_DASH = " — "
_LEADIN_MAX = 40
_LEADIN_PUNCT = ".,;:!?"


def _split_leadin(text):
    """('Name', 'rest') for a 'Name — rest' highlight, else ('', text)."""
    text = (text or "").strip()
    head, sep, rest = text.partition(_LEADIN_DASH)
    if not sep or not head.strip() or not rest.strip():
        return "", text
    if len(head.strip()) > _LEADIN_MAX:
        return "", text
    if any(ch in head for ch in _LEADIN_PUNCT):
        return "", text
    return head.strip(), rest.strip()


def _bullet(text):
    """One bullet as separate fields {lead, rest} — both escaped HERE, so the
    template only prints prepared markup and never needs |safe on user text.
    lead is '' when the text has no bold lead-in."""
    lead, rest = _split_leadin(text)
    return {"lead": escape(lead), "rest": escape(rest)}


def _view(data, preview=False):
    basics = data.get("basics") or {}

    def esc(value):
        return escape(value or "")

    def ph(text):
        """One grey placeholder span — same size/weight as the real text, so the
        layout does not jump when typing replaces it (preview only)."""
        return Markup('<span class="ph">{}</span>').format(escape(text))

    def join_bits(parts, sep=" · "):
        return Markup(sep.join(str(p) for p in parts))

    name = (basics.get("name") or "").strip()
    label = (basics.get("label") or "").strip()
    email = (basics.get("email") or "").strip()
    phone = (basics.get("phone") or "").strip()
    url = (basics.get("url") or "").strip()
    summary = (basics.get("summary") or "").strip()

    # Contact line: the real bits joined, as today; in the preview every empty
    # part shows its placeholder (a filled email shows, the empty phone stays
    # "phone"); profile links are only ever real.
    loc = basics.get("location") or {}
    city = (loc.get("city") or "").strip()
    region = (loc.get("region") or "").strip()
    cc = (loc.get("countryCode") or "").strip()
    if preview:
        place = join_bits(
            [esc(city) if city else ph("City")]
            + ([esc(region)] if region else [])
            + [esc(cc) if cc else ph("Country")], ", ")
        contact_bits = [place,
                        esc(email) if email else ph("email"),
                        esc(phone) if phone else ph("phone"),
                        esc(url) if url else ph("website")]
    else:
        place = ", ".join(b for b in (city, region, cc) if b)
        contact_bits = [b for b in (place, email, phone, url) if b]
    for profile in basics.get("profiles") or []:
        p_name = (profile.get("network") or "").strip()
        p_url = (profile.get("url") or "").strip()
        text = "{}: {}".format(p_name, p_url) if p_name else p_url
        if text:
            contact_bits.append(esc(text) if preview else text)

    def build_work(w):
        location = (w.get("location") or "").strip()
        dates = _dates(w.get("startDate"), w.get("endDate"))
        highlights = w.get("highlights") or []
        if preview:
            if not highlights:
                highlights = [{"lead": "", "rest": ph("One achievement per line")}]
            else:
                highlights = [_bullet(h) for h in highlights]
            return {
                "bold": esc(w.get("name")) if w.get("name") else ph("Company"),
                "rest": esc(w.get("position")) if w.get("position") else ph("Role"),
                "right": join_bits([esc(location) if location else ph("Location"),
                                    esc(dates) if dates else ph("Start – End")]),
                "highlights": highlights,
            }
        return {
            "bold": w.get("name", ""),
            "rest": w.get("position", ""),
            "right": " · ".join(b for b in (location, dates) if b),
            "highlights": [_bullet(h) for h in highlights],
        }

    def build_project(p):
        return {
            "name": p.get("name", ""),
            "sub": p.get("description", ""),
            "highlights": [_bullet(h) for h in (p.get("highlights") or [])],
        }

    def build_skill(s):
        keywords = ", ".join(s.get("keywords") or [])
        if preview and not keywords:
            keywords = ph("Skills, comma separated")
        return {"name": s.get("name", ""), "keywords": keywords}

    def build_education(e):
        institution = (e.get("institution") or "").strip()
        dates = _dates(e.get("startDate"), e.get("endDate"))
        bold = e.get("area", "") or e.get("studyType", "")
        if preview:
            if not bold:
                bold = ph("Degree")
            rest = join_bits([esc(institution) if institution else ph("School"),
                              esc(dates) if dates else ph("Start – End")])
        else:
            rest = " · ".join(b for b in (institution, dates) if b)
        return {"bold": bold, "rest": rest}

    def build_certificate(c):
        return {
            "bold": c.get("name", ""),
            "rest": " · ".join(b for b in (c.get("issuer", ""), c.get("date", "")) if b),
        }

    def build_language(l):
        language = l.get("language", "")
        fluency = l.get("fluency", "")
        if preview:
            if not language:
                language = ph("Language")
            if not fluency:
                fluency = ph("level")
        return {"language": language, "fluency": fluency}

    def rows(key, fields, list_field, build):
        out = []
        for entry in data.get(key) or []:
            # the print hides an entry with no content at all; the preview keeps
            # it as its placeholder row
            if not preview and not _has_content(entry, fields, list_field):
                continue
            out.append(build(entry))
        return out

    return {
        # <title> stays plain text (placeholder words, never markup)
        "title_line": Markup(escape(name or ("YOUR NAME" if preview else ""))
                             + (" — {}".format(escape(label or ("Headline" if preview else "")))
                                if (label or preview) else "")),
        # raw: the template's |upper must upper-case TEXT, never placeholder markup —
        # the empty-name placeholder is the template's preview branch
        "name": name,
        "label": esc(label) if (label or not preview) else ph("Headline"),
        "contact_bits": contact_bits,
        "summary": esc(summary) if (summary or not preview) else ph(
            "Three to five lines about who you are and what you bring."),
        "work": rows("work", ("name", "position", "location", "startDate", "endDate"),
                     "highlights", build_work),
        "projects": rows("projects", ("name", "description"), "highlights", build_project),
        "skills": rows("skills", ("name",), "keywords", build_skill),
        "education": rows("education", ("institution", "area", "studyType", "startDate", "endDate"),
                          None, build_education),
        "certificates": rows("certificates", ("name", "issuer", "date"), None, build_certificate),
        "languages": rows("languages", ("language", "fluency"), None, build_language),
    }


def render_html(data, preview=False):
    """The CV as a standalone house-style HTML document (Jinja autoescape on).
    preview=True — the editor's live view: empty fields show grey placeholders
    (.ph) and an existing-but-empty entry shows its placeholder row. preview=False
    — the printout: NO placeholder ever appears and empty fields/entries are
    hidden exactly as before (the printed PDF does not change)."""
    return _env.get_template("house.html").render(
        cv=_view(data or {}, preview=preview), preview=preview)


# --- PDF ----------------------------------------------------------------------


def render_pdf(html_text, dest_pdf):
    """Prints `html_text` to `dest_pdf` via headless Chrome. Raises CvRenderError
    (chrome_missing=True when Chrome isn't installed at all); success = the file
    exists and is non-empty (Chrome may still exit non-zero)."""
    if not (html_text or "").strip():
        raise CvRenderError("nothing to print: the CV rendered empty")
    chrome = chrome_bin()
    if not chrome:
        raise CvRenderError("Google Chrome is not installed", chrome_missing=True)

    dest_pdf = os.path.abspath(dest_pdf)
    workroot = tempfile.mkdtemp(prefix="jobapply_cv_")
    try:
        html_path = os.path.join(workroot, "cv.html")
        with open(html_path, "w", encoding="utf-8") as fh:
            fh.write(html_text)
        log_path = os.path.join(workroot, "chrome_render.log")
        cmd = [
            chrome,
            "--headless", "--disable-gpu",
            "--no-pdf-header-footer",
            "--no-first-run", "--no-default-browser-check", "--hide-scrollbars",
            "--user-data-dir=" + os.path.join(workroot, "chrome_profile"),
            "--print-to-pdf=" + dest_pdf,
            "file://" + html_path,
        ]
        with open(log_path, "wb") as log:
            proc = subprocess.Popen(cmd, stdout=log, stderr=log)

            def _kill():
                try:
                    proc.kill()
                except OSError:
                    pass

            watchdog = threading.Timer(RENDER_TIMEOUT_S, _kill)
            watchdog.daemon = True
            try:
                watchdog.start()
                rc = proc.wait()
            finally:
                watchdog.cancel()

        if os.path.isfile(dest_pdf) and os.path.getsize(dest_pdf) > 0:
            return dest_pdf
        with open(log_path, encoding="utf-8", errors="replace") as fh:
            tail = (fh.read() or "").strip()[-600:]
        raise CvRenderError(
            tail or "Chrome did not write a PDF (exit code {}).".format(rc))
    finally:
        shutil.rmtree(workroot, ignore_errors=True)


def page_count(pdf_path):
    """Pages via pypdf; 0 when the file can't be read."""
    from pypdf import PdfReader

    try:
        return len(PdfReader(pdf_path).pages)
    except Exception:
        return 0


# --- page-count for the editor's live preview ---------------------------------
# The "Your CV is 3 pages" note is honest: it counts pages from a REAL print
# into a throwaway file. Cached by the rendered HTML's hash, so an unchanged
# draft re-counts for free and preview refreshes stay cheap.


_COUNT_CACHE = {}
_COUNT_CACHE_CAP = 50
_COUNT_LOCK = threading.Lock()


def count_pages_for_html(html_text):
    """Real page count for this exact HTML, or None when it can't be counted
    (no Chrome, render failed) — the note just stays hidden then. Never raises."""
    if not (html_text or "").strip():
        return None
    key = hashlib.sha1(html_text.encode("utf-8")).hexdigest()
    with _COUNT_LOCK:
        hit = _COUNT_CACHE.get(key)
    if hit is not None:
        return hit
    if not chrome_bin():
        return None
    fd, tmp_pdf = tempfile.mkstemp(prefix="jobapply_cv_count_", suffix=".pdf")
    os.close(fd)
    try:
        try:
            render_pdf(html_text, tmp_pdf)
        except CvRenderError:
            return None
        pages = page_count(tmp_pdf)
    finally:
        try:
            os.remove(tmp_pdf)
        except OSError:
            pass
    if pages:
        with _COUNT_LOCK:
            if len(_COUNT_CACHE) >= _COUNT_CACHE_CAP:
                _COUNT_CACHE.clear()
            _COUNT_CACHE[key] = pages
    return pages or None
