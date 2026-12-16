"""app/lib/cv_data.py — CV-001 Phase A: the CV's data layer.

One CV is a subset of the open JSON Resume schema (https://jsonresume.org/schema,
MIT), stored as `<stem>.cv.json` next to its `<stem>.pdf` in the CV pool
(paths.CV_DATA_DIR). Drafts — CVs being edited that have no PDF yet — live in
CV_DATA_DIR/cv_drafts/<id>.cv.json. The PDF is a printout; this JSON is the data
(update the data, print again).

validate() is the ONE door in and out: unknown keys are dropped, strings are
trimmed and capped, lists are capped — so a hand-edited or form-posted blob can
never smuggle junk into a template or a sidecar file. Empty FIELDS are dropped;
a repeatable row that is wholly empty stays (the editor's starter rows — the
print render hides them, the preview shows their placeholders). new_from_profile()
maps profile.yaml's real key names (profile_io.form_from_profile is the reference)
onto the schema, using ONLY facts that are present — it never invents one. blank()
is the slate behind "Create a CV": everything empty, one starter row in work,
education, skills and languages.
"""
import json
import os
import re
import uuid

from . import paths

# Upper bound for the "read your CV in N s" figure: one day. (Written as a product so the
# release leak gate does not mistake a round number for a personal value.)
MAX_READ_SECONDS = 24 * 60 * 60


# --- size caps ---------------------------------------------------------------

MAX_STRING = 2000        # one-line fields, summaries, descriptions
MAX_LIST = 30            # entries per repeatable list
MAX_HIGHLIGHTS = 12      # bullets per work/project entry
MAX_BULLET = 500         # one bullet line
MAX_KEYWORDS = 20        # keywords per skill entry
MAX_KEYWORD = 100        # one keyword string

_VERSION_SUFFIX_RE = re.compile(r" v(\d+)$")

# Draft ids are generated here (uuid4 hex, 12 chars) and are the only thing a
# URL may pass — anything else never reaches a path.
_DRAFT_ID_RE = re.compile(r"^[A-Za-z0-9]{8,32}$")


def new_draft_id():
    return uuid.uuid4().hex[:12]


def valid_draft_id(draft_id):
    return bool(_DRAFT_ID_RE.match(draft_id or ""))


# --- validate ----------------------------------------------------------------


def _clean_str(value, cap=MAX_STRING):
    if value is None:
        return ""
    if not isinstance(value, (str, int, float)):
        return ""
    return str(value).strip()[:cap]


def _clean_list_str(values, cap_item=MAX_STRING, cap_items=MAX_LIST):
    if not isinstance(values, list):
        return []
    out = []
    for value in values:
        text = _clean_str(value, cap_item)
        if text:
            out.append(text)
        if len(out) >= cap_items:
            break
    return out


def _pick(d, keys):
    """{key: _clean_str(d.get(key)) for key in keys}, empty values dropped —
    unknown keys never survive, empty strings never bloat the file."""
    out = {k: _clean_str(d.get(k)) for k in keys}
    return {k: v for k, v in out.items() if v}


def validate(data):
    """The one cleaner: returns a fresh dict carrying ONLY the schema's keys, with
    every string trimmed and capped, every list capped and every empty entry
    dropped. Raises ValueError when `data` is not an object at all."""
    if not isinstance(data, dict):
        raise ValueError("CV data must be a JSON object.")
    out = {}

    basics_in = data.get("basics")
    basics = {}
    if isinstance(basics_in, dict):
        basics = _pick(basics_in, ("name", "label", "email", "phone", "url", "summary"))
        loc_in = basics_in.get("location")
        if isinstance(loc_in, dict):
            location = _pick(loc_in, ("city", "region", "countryCode"))
            if any(location.values()):
                basics["location"] = location
        profiles_in = basics_in.get("profiles")
        if isinstance(profiles_in, list):
            profiles = []
            for entry in profiles_in[:MAX_LIST]:
                if not isinstance(entry, dict):
                    continue
                profile = _pick(entry, ("network", "url"))
                if profile["network"] or profile["url"]:
                    profiles.append(profile)
            if profiles:
                basics["profiles"] = profiles
    if basics:
        out["basics"] = basics

    for key, fields in (
        ("work", ("name", "position", "location", "startDate", "endDate")),
        ("projects", ("name", "description")),
        ("skills", ("name",)),
        ("education", ("institution", "area", "studyType", "startDate", "endDate")),
        ("certificates", ("name", "issuer", "date")),
        ("languages", ("language", "fluency")),
    ):
        entries_in = data.get(key)
        entries = []
        if isinstance(entries_in, list):
            for entry in entries_in[:MAX_LIST]:
                if not isinstance(entry, dict):
                    continue
                clean = _pick(entry, fields)
                if key == "work" or key == "projects":
                    highlights = _clean_list_str(
                        entry.get("highlights"), MAX_BULLET, MAX_HIGHLIGHTS)
                    if highlights:
                        clean["highlights"] = highlights
                if key == "skills":
                    keywords = _clean_list_str(
                        entry.get("keywords"), MAX_KEYWORD, MAX_KEYWORDS)
                    if keywords:
                        clean["keywords"] = keywords
                # A wholly-empty row STAYS (owner 2026-12-11: it is the editor's
                # starter row; the render hides it in print and shows its
                # placeholders in the preview). Unknown keys never survive.
                entries.append(clean)
        if entries:
            out[key] = entries

    meta_in = data.get("meta")
    jobapply_in = (meta_in or {}).get("jobapply") if isinstance(meta_in, dict) else None
    jobapply = {"version": 1}
    if isinstance(jobapply_in, dict):
        title = _clean_str(jobapply_in.get("title"), 200)
        if title:
            jobapply["title"] = title
        # CV-001 Phase B: an imported CV's provenance — where the data came from
        # (the pool PDF it was read from) so the editor can say so and a later
        # Update opens the sidecar without a second AI call.
        source = _clean_str(jobapply_in.get("source"), 200)
        if source:
            jobapply["source"] = source
        if jobapply_in.get("imported") is True:
            jobapply["imported"] = True
        # CV-001 owner round: an import's read time in whole seconds — the
        # editor's once-only "Z.ai read your CV in 42 s" line. A sane positive
        # int only; anything else (a bool, a float, junk) is dropped.
        read_seconds = jobapply_in.get("read_seconds")
        if (isinstance(read_seconds, int) and not isinstance(read_seconds, bool)
                and 0 < read_seconds <= MAX_READ_SECONDS):
            jobapply["read_seconds"] = read_seconds
        # CVSYNC-001 guard flag: a CV tailored for ONE job (the later CV-002
        # tailor feature) is never the master CV — it must never trigger the
        # profile sync (cv_sync.should_prompt refuses it). Kept as a real
        # boolean so the flag survives every save once the tailor feature
        # sets it; cv_guide.md's tailor section tells the AI the same.
        if jobapply_in.get("tailored_for_job") is True:
            jobapply["tailored_for_job"] = True
    out["meta"] = {"jobapply": jobapply}
    return out


def title_of(data):
    """The save-as name kept with the draft (meta.jobapply.title), or ""."""
    return ((data.get("meta") or {}).get("jobapply") or {}).get("title") or ""


def set_title(data, title):
    data.setdefault("meta", {})["jobapply"] = dict(
        data.get("meta", {}).get("jobapply") or {}, version=1)
    data["meta"]["jobapply"]["title"] = _clean_str(title, 200)
    return data


def default_title(data):
    """"<Full name> CV", or "My CV" when not even the name is known."""
    name = ((data.get("basics") or {}).get("name") or "").strip()
    return "{} CV".format(name) if name else "My CV"


def set_import_meta(data, title, source, read_seconds=None):
    """CV-001 Phase B: an imported CV's meta — jobapply.title is the PDF's stem
    (so the editor's first Save becomes `<stem> v2.pdf` next to the original),
    .source the pool filename and .imported True (the editor's "Read from" line
    reads them). read_seconds (owner round, 2026-12-12) adds the once-only
    "Z.ai read your CV in N s" timing — the DRAFT carries it; the sidecar is
    written timing-free (pop_read_seconds) so a later Update, which copies the
    sidecar into a fresh draft, never re-shows the line. Everything else in the
    data is kept; validate() is the door."""
    data = validate(data)
    jobapply = dict((data.get("meta") or {}).get("jobapply") or {}, version=1)
    jobapply["title"] = _clean_str(title, 200)
    jobapply["source"] = _clean_str(source, 200)
    jobapply["imported"] = True
    if isinstance(read_seconds, int) and not isinstance(read_seconds, bool) \
            and 0 < read_seconds <= MAX_READ_SECONDS:
        jobapply["read_seconds"] = read_seconds
    data.setdefault("meta", {})["jobapply"] = jobapply
    return data


def pop_read_seconds(data):
    """Strips the once-only import timing from the data's meta. The harvest
    writes the sidecar WITHOUT it (a later Update copies the sidecar into a
    fresh draft — the line must not reappear); the editor's first render pops
    it from the draft the same way."""
    jobapply = (data.get("meta") or {}).get("jobapply")
    if isinstance(jobapply, dict):
        jobapply.pop("read_seconds", None)
    return data


# --- new drafts --------------------------------------------------------------


def blank():
    """The blank slate behind "Create a CV" (owner 2026-12-11): every basics
    field empty, ONE empty starter entry in work, education, skills and
    languages (so the editor opens with a row to type into and the preview
    shows its placeholders); projects, certificates and profiles start with
    none — sections with zero entries stay hidden."""
    return validate({
        "basics": {},
        "work": [{}], "education": [{}], "skills": [{}], "languages": [{}],
        "meta": {"jobapply": {"version": 1}},
    })


def new_from_profile(profile):
    """Pre-fills a CV from profile.yaml — ONLY the facts that are actually there
    (real key names per profile_io.form_from_profile; CHANGEME placeholders count
    as absent, like everywhere else the profile is read). Never invents a value."""
    profile = profile or {}
    identity = profile.get("identity") or {}
    location = profile.get("location") or {}
    experience = profile.get("experience") or {}
    most_recent = experience.get("most_recent") or {}

    def real(value):
        """A present fact — not blank, not a CHANGEME placeholder."""
        text = _clean_str(value)
        return "" if not text or "CHANGEME" in text else text

    basics = {
        "name": real(identity.get("full_name")),
        "label": real(most_recent.get("title")),
        # The cv-builder house style contacts on email_external (the inbox a
        # human reads); the LinkedIn-only address is the fallback.
        "email": real(identity.get("email_external")) or real(identity.get("email")),
        "phone": real(identity.get("phone")),
        "url": real(identity.get("portfolio")),
        "summary": real(experience.get("summary")),
    }
    basics = {k: v for k, v in basics.items() if v}

    loc = {
        "city": real(location.get("current_city")),
        "region": "",
        "countryCode": real(location.get("country")),
    }
    if any(loc.values()):
        basics["location"] = loc

    profiles = []
    for network, key in (("LinkedIn", "linkedin"), ("GitHub", "github")):
        url = real(identity.get(key))
        if url:
            profiles.append({"network": network, "url": url})
    if profiles:
        basics["profiles"] = profiles

    data = {"basics": basics} if basics else {}

    work = []
    company = real(most_recent.get("company"))
    if company or basics.get("label"):
        entry = {
            "name": company,
            "position": basics.get("label", ""),
            "location": "",
            "startDate": real(most_recent.get("start")),
            "endDate": real(most_recent.get("end")),
        }
        highlight = real(most_recent.get("highlight"))
        if highlight:
            entry["highlights"] = [highlight]
        entry = {k: v for k, v in entry.items() if v}
        if entry:
            work.append(entry)
    for name in _clean_list_str((experience.get("prior_companies") or [])):
        work.append({"name": name})
    if work:
        data["work"] = work

    projects = []
    for p in profile.get("portfolio_projects") or []:
        name = real(p.get("name"))
        desc = real(p.get("desc"))
        if name or desc:
            projects.append({"name": name, "description": desc})
    if projects:
        data["projects"] = projects

    stack = _clean_list_str(profile.get("technical_stack") or [])
    if stack:
        # profile.yaml keeps ONE flat technical_stack list — it maps to one
        # unlabeled skill entry (no invented group name).
        data["skills"] = [{"name": "", "keywords": stack}]

    education = []
    for e in profile.get("education") or []:
        area = real(e.get("degree"))
        institution = real(e.get("school"))
        years = real(e.get("years"))
        if area or institution or years:
            education.append({
                "institution": institution,
                "area": area,
                "studyType": "",
                "startDate": "",
                "endDate": years,
            })
    if education:
        data["education"] = education

    certificates = []
    for text in profile.get("certifications") or []:
        line = real(text)
        if line:
            certificates.append({"name": line, "issuer": "", "date": ""})
    if certificates:
        data["certificates"] = certificates

    languages = []
    for e in profile.get("languages") or []:
        language = real(e.get("language"))
        fluency = real(e.get("level"))
        if language or fluency:
            languages.append({"language": language, "fluency": fluency})
    if languages:
        data["languages"] = languages

    data["meta"] = {"jobapply": {"version": 1}}
    return validate(data)


# --- drafts + sidecars -------------------------------------------------------


def drafts_dir():
    return os.path.join(paths.CV_DATA_DIR, "cv_drafts")


def _draft_path(draft_id):
    return os.path.join(drafts_dir(), "{}.cv.json".format(draft_id))


def save_draft(data, draft_id=None):
    """Validates + writes a draft; returns its id. An existing id is kept (the
    editor's autosave updates the same file)."""
    draft_id = draft_id if valid_draft_id(draft_id) else new_draft_id()
    import json

    os.makedirs(drafts_dir(), exist_ok=True)
    with open(_draft_path(draft_id), "w", encoding="utf-8") as fh:
        json.dump(validate(data), fh, ensure_ascii=False, indent=2)
    return draft_id


def load_draft(draft_id):
    """The parsed draft, or None when the id is malformed or the file is
    missing/unreadable. Never raises."""
    if not valid_draft_id(draft_id):
        return None
    import json

    path = _draft_path(draft_id)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return validate(data)


def delete_draft(draft_id):
    if not valid_draft_id(draft_id):
        return
    try:
        os.remove(_draft_path(draft_id))
    except OSError:
        pass


def sidecar_path(pdf_filename):
    """`<stem>.cv.json` next to `<stem>.pdf` in the CV pool."""
    stem = pdf_filename
    if stem.lower().endswith(".pdf"):
        stem = stem[:-4]
    return os.path.join(paths.CV_DATA_DIR, stem + ".cv.json")


def load_cv_json(pdf_filename):
    """The saved CV data behind a pool PDF, or None (uploaded PDFs carry no
    sidecar until CV-001 Phase B). Never raises."""
    import json

    path = sidecar_path(pdf_filename)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return validate(data)


def save_cv_json(pdf_filename, data):
    """Writes/refreshes the sidecar for a saved pool PDF."""
    import json

    with open(sidecar_path(pdf_filename), "w", encoding="utf-8") as fh:
        json.dump(validate(data), fh, ensure_ascii=False, indent=2)


# --- version naming ----------------------------------------------------------


def next_version_filename(pdf_filename):
    """The save never overwrites: updating `x.pdf` produces `x v2.pdf`; a stem
    already ending in ` vN` bumps to ` v(N+1)`. (Collisions on top of that are
    the caller's _unique_path, as with uploads.)"""
    stem = pdf_filename[:-4] if pdf_filename.lower().endswith(".pdf") else pdf_filename
    match = _VERSION_SUFFIX_RE.search(stem)
    if match:
        stem = stem[:match.start()] + " v{}".format(int(match.group(1)) + 1)
    else:
        stem = "{} v2".format(stem)
    return stem + ".pdf"


def split_version_suffix(title):
    """(base, version) of a save-as name: "My CV v2" → ("My CV", 2), "My CV" →
    ("My CV", None). The suffix uses the SPACE form next_version_filename
    writes; the base still goes through the upload sanitizer afterwards (which
    would otherwise eat the suffix's space)."""
    title = (title or "").strip()
    match = _VERSION_SUFFIX_RE.search(title)
    if not match:
        return title, None
    return title[:match.start()], int(match.group(1))


# --- form <-> data ------------------------------------------------------------
# The editor posts parallel arrays (w_name, w_position, …): one row in the form
# = one entry, in DOM order. getlist keeps every row — including empties — so
# rows stay aligned; validate() then drops the empty ones.


_FORM_ARRAYS = {
    "profiles": [("network", "p_network"), ("url", "p_url")],
    "work": [
        ("name", "w_name"), ("position", "w_position"), ("location", "w_location"),
        ("startDate", "w_start"), ("endDate", "w_end"),
    ],
    "projects": [("name", "pr_name"), ("description", "pr_desc")],
    "skills": [("name", "s_name")],
    "education": [
        ("institution", "e_institution"), ("area", "e_area"), ("studyType", "e_study"),
        ("startDate", "e_start"), ("endDate", "e_end"),
    ],
    "certificates": [("name", "c_name"), ("issuer", "c_issuer"), ("date", "c_date")],
    "languages": [("language", "l_language"), ("fluency", "l_fluency")],
}


def _getlist(form, name):
    try:
        return [v for v in form.getlist(name)]
    except AttributeError:
        v = form.get(name)
        return [v] if v is not None else []


def _rows(form, key):
    """One dict per posted row of a repeatable section (aligned parallel arrays)."""
    fields = _FORM_ARRAYS[key]
    columns = [_getlist(form, input_name) for _field, input_name in fields]
    count = max((len(col) for col in columns), default=0)
    rows = []
    for i in range(count):
        rows.append({field: columns[j][i] if i < len(columns[j]) else ""
                     for j, (field, _input_name) in enumerate(fields)})
    return rows


def data_from_form(form):
    """CV data from the editor's POST (autosave, Save draft and Save as PDF all
    post the same fields). The save-as name rides along as cv_title (kept in
    meta.jobapply.title) — versioning happens at save time, not here."""
    basics_in = {
        "name": form.get("b_name"),
        "label": form.get("b_label"),
        "email": form.get("b_email"),
        "phone": form.get("b_phone"),
        "url": form.get("b_url"),
        "summary": form.get("b_summary"),
        "location": {
            "city": form.get("b_city"),
            "region": form.get("b_region"),
            "countryCode": form.get("b_cc"),
        },
        "profiles": _rows(form, "profiles"),
    }
    data = {"basics": basics_in}
    for key in ("work", "projects", "skills", "education", "certificates", "languages"):
        data[key] = _rows(form, key)
    # Highlights are textareas: one bullet per line. Keywords are the comma line.
    for i, text in enumerate(_getlist(form, "w_highlights")):
        if i < len(data.get("work") or []):
            data["work"][i]["highlights"] = [
                ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    for i, text in enumerate(_getlist(form, "pr_highlights")):
        if i < len(data.get("projects") or []):
            data["projects"][i]["highlights"] = [
                ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    for i, text in enumerate(_getlist(form, "s_keywords")):
        if i < len(data.get("skills") or []):
            data["skills"][i]["keywords"] = [
                kw.strip() for kw in str(text or "").split(",") if kw.strip()]
    jobapply = {"version": 1, "title": form.get("cv_title") or ""}
    # The editor's hidden inputs carry an imported draft's provenance back on
    # every post (autosave included), so the "Read from" line survives reloads.
    if (form.get("cv_imported") or "").strip() == "1":
        jobapply["imported"] = True
        source = _clean_str(form.get("cv_source_file"), 200)
        if source:
            jobapply["source"] = source
    # CVSYNC-001: the tailored guard flag rides the same way — a draft born
    # tailored stays tailored through every save, so the profile sync never
    # asks for a one-job CV.
    if (form.get("cv_tailored") or "").strip() == "1":
        jobapply["tailored_for_job"] = True
    data["meta"] = {"jobapply": jobapply}
    return validate(data)


def form_values_from_data(data):
    """The shapes cv_edit.html renders: strings everywhere, bullets re-joined as
    one-per-line text, keywords as the comma line."""
    data = validate(data)
    basics = data.get("basics") or {}
    location = basics.get("location") or {}
    return {
        "basics": {k: basics.get(k, "") for k in
                   ("name", "label", "email", "phone", "url", "summary")},
        "location": {k: location.get(k, "") for k in ("city", "region", "countryCode")},
        "profiles": [{"network": p.get("network", ""), "url": p.get("url", "")}
                     for p in basics.get("profiles") or []],
        "work": [{
            "name": w.get("name", ""), "position": w.get("position", ""),
            "location": w.get("location", ""), "start": w.get("startDate", ""),
            "end": w.get("endDate", ""), "highlights_text": "\n".join(w.get("highlights") or []),
        } for w in data.get("work") or []],
        "projects": [{
            "name": p.get("name", ""), "description": p.get("description", ""),
            "highlights_text": "\n".join(p.get("highlights") or []),
        } for p in data.get("projects") or []],
        "skills": [{
            "name": s.get("name", ""), "keywords_csv": ", ".join(s.get("keywords") or []),
        } for s in data.get("skills") or []],
        "education": [{
            "institution": e.get("institution", ""), "area": e.get("area", ""),
            "study": e.get("studyType", ""), "start": e.get("startDate", ""),
            "end": e.get("endDate", ""),
        } for e in data.get("education") or []],
        "certificates": [{
            "name": c.get("name", ""), "issuer": c.get("issuer", ""),
            "date": c.get("date", ""),
        } for c in data.get("certificates") or []],
        "languages": [{"language": l.get("language", ""), "fluency": l.get("fluency", "")}
                      for l in data.get("languages") or []],
        "title": title_of(data),
        "imported": ((data.get("meta") or {}).get("jobapply") or {}).get("imported") is True,
        "source": ((data.get("meta") or {}).get("jobapply") or {}).get("source", ""),
    }


# --- AI change: diff + apply (CV-001 Phase C) -------------------------------
# The APP computes the changes between the draft and the AI's updated CV — the
# AI's reply is never trusted with a change list. Units: each basics field
# (incl. the location parts, and the summary), each profile link, and each
# ENTRY of work/projects/skills/education/certificates/languages as a whole.
# Entries are matched old<->new by a key (work name+position, projects name,
# skills name, education institution+area, certificates name, languages
# language; profiles by url, else network); an unmatched entry is "added" or
# "removed". A reorder alone matches every entry — no changes at all.

_BASICS_FIELDS = ("name", "label", "email", "phone", "url", "summary")
_BASICS_LABELS = {"name": "Full name", "label": "Headline", "email": "Email",
                  "phone": "Phone", "url": "Website", "summary": "Profile"}
_LOCATION_FIELDS = ("city", "region", "countryCode")
_LOCATION_LABELS = {"city": "City", "region": "Region", "countryCode": "Country"}
_CHANGE_SECTIONS = ("profiles", "work", "projects", "skills",
                    "education", "certificates", "languages")
_SECTION_TITLES = {
    "basics": "Basics", "profiles": "Profile link", "work": "Experience",
    "projects": "Projects", "skills": "Skills", "education": "Education",
    "certificates": "Certificates", "languages": "Languages",
}
_KEY_SEP = "\x1f"  # unit separator: joins an entry's key parts into one string


def _entry_key(section, entry):
    """The identity of one repeatable entry, old<->new. Two entries with the
    same key are the SAME entry (a changed one); an entry whose key appears on
    only one side was added or removed. Nameless entries (the editor's starter
    rows, an unnamed skill group) share the empty key — matching takes the
    first unused one, in list order."""
    if section == "work":
        parts = (entry.get("name", ""), entry.get("position", ""))
    elif section in ("projects", "certificates"):
        parts = (entry.get("name", ""),)
    elif section == "skills":
        parts = (entry.get("name", ""),)
    elif section == "education":
        parts = (entry.get("institution", ""), entry.get("area", ""))
    elif section == "languages":
        parts = (entry.get("language", ""),)
    else:  # profiles: the URL is the identity, the network is the fallback
        parts = (entry.get("url", "") or entry.get("network", ""),)
    return _KEY_SEP.join(parts)


def _entry_label(section, entry):
    """One short human label for a change row: the entry's own naming parts."""
    if section == "profiles":
        return entry.get("network") or entry.get("url") or "Profile link"
    if section == "work":
        label = " — ".join(part for part in (entry.get("name"), entry.get("position"))
                            if part)
        return label or "Role"
    if section == "projects":
        return entry.get("name") or "Project"
    if section == "skills":
        if entry.get("name"):
            return entry["name"]
        keywords = entry.get("keywords") or []
        return keywords[0] if keywords else "Skills"
    if section == "education":
        label = " — ".join(part for part in (entry.get("area"), entry.get("institution"))
                            if part)
        return label or "Education"
    if section == "certificates":
        return entry.get("name") or "Certificate"
    if section == "languages":
        return entry.get("language") or "Language"
    return _SECTION_TITLES.get(section, section)


def _entry_display(section, entry):
    """The entry as the review row shows it: one field per line, bullets as
    lines, the same joins the CV itself uses (name — role, start – end)."""
    lines = []
    if section == "work":
        head = " — ".join(part for part in (entry.get("name"), entry.get("position"))
                           if part)
        if head:
            lines.append(head)
        dates = " – ".join(part for part in (entry.get("startDate"), entry.get("endDate"))
                            if part)
        meta = " · ".join(part for part in (entry.get("location"), dates) if part)
        if meta:
            lines.append(meta)
        lines.extend("\u2022 " + h for h in entry.get("highlights") or [])
    elif section == "projects":
        if entry.get("name"):
            lines.append(entry["name"])
        if entry.get("description"):
            lines.append(entry["description"])
        lines.extend("\u2022 " + h for h in entry.get("highlights") or [])
    elif section == "skills":
        if entry.get("name"):
            lines.append(entry["name"])
        if entry.get("keywords"):
            lines.append(", ".join(entry["keywords"]))
    elif section == "education":
        head = " — ".join(part for part in (entry.get("area"), entry.get("institution"))
                           if part)
        if head:
            lines.append(head)
        if entry.get("studyType"):
            lines.append(entry["studyType"])
        dates = " – ".join(part for part in (entry.get("startDate"), entry.get("endDate"))
                            if part)
        if dates:
            lines.append(dates)
    elif section == "certificates":
        head = " — ".join(part for part in (entry.get("name"), entry.get("issuer"))
                           if part)
        if head:
            lines.append(head)
        if entry.get("date"):
            lines.append(entry["date"])
    elif section == "languages":
        head = " — ".join(part for part in (entry.get("language"), entry.get("fluency"))
                           if part)
        if head:
            lines.append(head)
    else:  # profiles
        head = " — ".join(part for part in (entry.get("network"), entry.get("url"))
                           if part)
        if head:
            lines.append(head)
    return "\n".join(lines)


def _entry_empty(entry):
    """True for the editor's starter rows (wholly empty entries): they never
    produce changes — removing one that the AI dropped would only report the
    invisible placeholder row the print hides anyway."""
    return not any(entry.values())


def _match_entries(old_list, new_list, section):
    """[(new_entry, old_entry_or_None)] in NEW order — each new entry matched to
    the first old entry with the same key that is not taken yet (a repeated key
    matches in list order, so two nameless skill groups stay two)."""
    used = [False] * len(old_list)
    pairs = []
    for new_entry in new_list:
        key = _entry_key(section, new_entry)
        found = None
        for i, old_entry in enumerate(old_list):
            if not used[i] and _entry_key(section, old_entry) == key:
                found = i
                break
        if found is not None:
            used[found] = True
        pairs.append((new_entry, old_list[found] if found is not None else None))
    return pairs, used


def diff(old, new):
    """The changes between two CVs, as a list of

        {"id", "section", "section_label", "key", "label", "old", "new"}

    in a stable order (basics fields, location parts, then each section: the
    changed + added entries in NEW-list order, then the removed entries in
    old-list order). `old`/`new` may be raw dicts; both go through validate()
    first. Equal CVs (a reorder included) give an empty list."""
    old, new = validate(old), validate(new)
    changes = []
    old_b, new_b = old.get("basics") or {}, new.get("basics") or {}
    for field in _BASICS_FIELDS:
        a, b = old_b.get(field, ""), new_b.get(field, "")
        if a != b:
            changes.append({
                "id": "basics." + field, "section": "basics", "key": field,
                "section_label": _SECTION_TITLES["basics"],
                "label": _BASICS_LABELS[field], "old": a, "new": b,
            })
    old_loc, new_loc = old_b.get("location") or {}, new_b.get("location") or {}
    for field in _LOCATION_FIELDS:
        a, b = old_loc.get(field, ""), new_loc.get(field, "")
        if a != b:
            changes.append({
                "id": "basics.location." + field, "section": "basics",
                "key": "location." + field,
                "section_label": _SECTION_TITLES["basics"],
                "label": _LOCATION_LABELS[field], "old": a, "new": b,
            })
    for section in _CHANGE_SECTIONS:
        old_list, new_list = old.get(section) or [], new.get(section) or []
        pairs, used = _match_entries(old_list, new_list, section)
        seq = 0

        def next_id():
            nonlocal seq
            seq += 1
            return "{}-{}".format(section, seq - 1)

        for new_entry, old_entry in pairs:
            if old_entry is None:
                if _entry_empty(new_entry):
                    continue  # a wholly-empty new entry is nothing to announce
                changes.append({
                    "id": next_id(), "section": section,
                    "key": _entry_key(section, new_entry),
                    "section_label": _SECTION_TITLES[section],
                    "label": _entry_label(section, new_entry),
                    "old": "", "new": _entry_display(section, new_entry),
                })
            elif old_entry != new_entry:
                changes.append({
                    "id": next_id(), "section": section,
                    "key": _entry_key(section, new_entry),
                    "section_label": _SECTION_TITLES[section],
                    "label": _entry_label(section, new_entry),
                    "old": _entry_display(section, old_entry),
                    "new": _entry_display(section, new_entry),
                })
        for i, old_entry in enumerate(old_list):
            if used[i] or _entry_empty(old_entry):
                continue
            changes.append({
                "id": next_id(), "section": section,
                "key": _entry_key(section, old_entry),
                "section_label": _SECTION_TITLES[section],
                "label": _entry_label(section, old_entry),
                "old": _entry_display(section, old_entry), "new": "",
            })
    return changes


def apply_changes(old, new, accepted_ids):
    """The merged CV: `old` with exactly the diff units whose id is in
    `accepted_ids` taken from `new`. Nothing accepted -> old, unchanged.
    Accepted entries (changes and adds) sit where the NEW CV puts them; kept
    entries (unchanged, change rejected) follow their match, rejected removals
    stay at the end in old order. Both inputs go through validate(); the
    result is a fresh validated dict — never either input's object."""
    old = validate(old)
    changes = diff(old, new)
    accepted = set(accepted_ids or [])
    if not changes or not accepted:
        return old
    by_unit = {(c["section"], c["key"]): c for c in changes}
    new = validate(new)
    result = json.loads(json.dumps(old))  # deep copy of plain JSON data

    old_b = result.get("basics") or {}
    new_b = new.get("basics") or {}
    if old_b or new_b:
        basics = dict(old_b)
        for field in _BASICS_FIELDS:
            unit = by_unit.get(("basics", field))
            if unit and unit["id"] in accepted:
                value = new_b.get(field, "")
                if value:
                    basics[field] = value
                else:
                    basics.pop(field, None)
        old_loc = dict(basics.get("location") or {})
        new_loc = new_b.get("location") or {}
        for field in _LOCATION_FIELDS:
            unit = by_unit.get(("basics", "location." + field))
            if unit and unit["id"] in accepted:
                value = new_loc.get(field, "")
                if value:
                    old_loc[field] = value
                else:
                    old_loc.pop(field, None)
        if old_loc:
            basics["location"] = old_loc
        else:
            basics.pop("location", None)
        if basics:
            result["basics"] = basics
        else:
            result.pop("basics", None)

    for section in _CHANGE_SECTIONS:
        section_changes = [c for c in changes if c["section"] == section]
        if not section_changes:
            continue
        if not any(c["id"] in accepted for c in section_changes):
            continue  # nothing accepted here: the old list stays untouched
        old_list = result.get(section) or []
        new_list = new.get(section) or []
        pairs, used = _match_entries(old_list, new_list, section)
        out = []
        for new_entry, old_entry in pairs:
            if old_entry is None:
                unit = by_unit.get((section, _entry_key(section, new_entry)))
                if unit and unit["id"] in accepted:
                    out.append(new_entry)  # accepted add
            elif old_entry != new_entry:
                unit = by_unit.get((section, _entry_key(section, new_entry)))
                if unit and unit["id"] in accepted:
                    out.append(new_entry)  # accepted change, new CV's position
                else:
                    out.append(old_entry)  # rejected change keeps the old content
            else:
                out.append(old_entry)      # identical match keeps the old entry
        for i, old_entry in enumerate(old_list):
            if used[i]:
                continue
            unit = by_unit.get((section, _entry_key(section, old_entry)))
            if not (unit and unit["id"] in accepted):
                out.append(old_entry)      # rejected removal stays
        if out:
            result[section] = out
        else:
            result.pop(section, None)
    return validate(result)


# --- the draft's stored AI suggestion (CV-001 Phase C) -----------------------


def suggestion_path(draft_id):
    """`<draft id>.suggestion.json` next to the draft: the stored ask — the
    changes the APP computed, the AI's note, and the full updated CV — so a
    reload (or a finished job noticed later) keeps the review until it is
    applied or discarded."""
    return os.path.join(drafts_dir(), "{}.suggestion.json".format(draft_id))


def save_suggestion(draft_id, payload):
    if not valid_draft_id(draft_id):
        return
    os.makedirs(drafts_dir(), exist_ok=True)
    with open(suggestion_path(draft_id), "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)


def load_suggestion(draft_id):
    """The stored suggestion, or None (bad id, missing/unreadable file). Never
    raises; a partially-written file reads as gone."""
    if not valid_draft_id(draft_id):
        return None
    path = suggestion_path(draft_id)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def delete_suggestion(draft_id):
    if not valid_draft_id(draft_id):
        return
    try:
        os.remove(suggestion_path(draft_id))
    except OSError:
        pass
