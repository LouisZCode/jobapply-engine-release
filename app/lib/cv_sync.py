"""app/lib/cv_sync.py — CVSYNC-001 (owner pick 2026-12-13, Proposal-1): after a
CV save, an AI job compares the saved CV with the user's profile and answer
bank and PROPOSES updates; the user accepts or skips each one on a review
page; nothing is ever written without an accepted row.

This module is the pure half of the feature (no file IO, no server): the
trigger rule, the text forms of the synced profile fields, proposal
validation (the FORBIDDEN-field law) and the per-row apply logic. server.py
does the file IO (backups, writes) around these functions; jobs.py builds
the prompt from the same field table.

THE LAW (docs/CV_BUILDER.md § CVSYNC + cv_guide.md "Step: sync profile to
the CV"):
- Only the CV the profile actually uses triggers a sync (resume_file, any
  job_search.search_queries[].resume, job_search.cv_by_title[].resume) — a
  versioned save counts when it updates that CV's version family
  ("Ana_CV.pdf" → "Ana_CV v2.pdf" is the same CV to the profile).
- A CV tailored for ONE job (meta.jobapply.tailored_for_job, the later
  CV-002 tailor feature) NEVER triggers a sync and its rows are refused.
- Proposals may only target the screened field table below (years, skill
  years, notice, earliest start, current employer facts, prior companies,
  languages). Salary/compensation, the don't-apply lists, job search
  settings, CV pointers and contact data are refused even when the CV
  differs — the AI is told so, and the app refuses them again here.
- A proposal applies only when its `old` is EXACTLY the file's current
  text; a stale `old` fails that one row with a plain sentence and changes
  nothing else.
"""
import re

from . import cv_data

# The version suffix a CV save writes ("Ana_CV v2.pdf") — same rule as
# cv_data._VERSION_SUFFIX_RE, but on the file name (stem + .pdf).
_VERSION_RE = re.compile(r" v(\d+)$", re.IGNORECASE)

# The ONE field table: `where` path -> (kind, human label). The prompt lists
# these verbatim; validation refuses anything else. `kind` decides how the
# current value is turned into text and how the accepted `new` is parsed
# back into a YAML value.
PROFILE_FIELDS = {
    "screening.total_years_experience": ("int", "Total years of experience"),
    "screening.notice_period": ("text", "Notice period"),
    "screening.earliest_start_date": ("text", "Earliest start date"),
    "experience.most_recent.company": ("text", "Current employer"),
    "experience.most_recent.title": ("text", "Current title"),
    "experience.most_recent.industry": ("text", "Current industry"),
    "experience.most_recent.mode": ("text", "Current work mode"),
    "experience.most_recent.start": ("text", "Current job start"),
    "experience.most_recent.end": ("text", "Current job end"),
    "experience.most_recent.highlight": ("text", "Current job highlight"),
    "experience.prior_companies": ("csv", "Previous employers"),
    "languages": ("languages", "Languages"),
}
# screening.skill_years.<Skill> rows are added dynamically (see parse_path).

_DROP_UNKNOWN_FILE = "only the profile or the answer bank can be updated"
_DROP_UNKNOWN_PATH = ("not a field this sync may change — salary, search "
                      "settings and contact data are never touched")
_DROP_STALE_PROFILE = "the profile does not say that today"
_DROP_NO_BANK = "there is no answer bank saved yet"
_DROP_NOT_FOUND = "that exact text is not in the answer bank"
_DROP_NO_CHANGE = "old and new are the same"

MAX_WHERE = 200
MAX_OLD = 4000
MAX_NEW = 4000
MAX_WHY = 300
MAX_PROPOSALS = 40

STALE_MESSAGE = ("The file changed since this was suggested — nothing was "
                 "written for this row. Ask again from the CV.")


# --------------------------------------------------------------------------
# the trigger: which CV is "the CV the profile actually uses"
# --------------------------------------------------------------------------


def family_base(filename):
    """"Ana_CV v2.pdf" -> "ana_cv" — a CV's version family, case-folded for
    the macOS-style compare (the pool ignores case on renames). Both suffixes
    the SAVE path can stack are stripped, innermost last: the version
    (" vN", split_version_suffix) and the collision guard's "-N" on top of a
    versioned name (_unique_path) — "Ana_CV v2-4.pdf" is Ana_CV's fourth try
    at v2. A plain "-N" WITHOUT a version marker is never stripped: that is
    an upload collision (or a genuine name like "Side-2024"), a different
    file the profile would reference by its full name."""
    name = (filename or "").strip()
    if name.lower().endswith(".pdf"):
        name = name[:-4]
    while True:
        version = _VERSION_RE.search(name)
        if version:
            name = name[:version.start()].strip()
            continue
        guarded = re.match(r"(.+ v\d+)-\d+$", name)
        if guarded:
            name = guarded.group(1).strip()
            continue
        break
    return name.lower()


def profile_resume_refs(profile):
    """Every CV file name the profile references: resume_file +
    job_search.search_queries[].resume + job_search.cv_by_title[].resume,
    with the "data/" folder stripped (the pool's own naming)."""
    refs = []
    if not isinstance(profile, dict):
        return refs
    for raw in (
        profile.get("resume_file"),
        *[(q.get("resume") or "") for q in (profile.get("job_search") or {}).get(
            "search_queries") or []],
        *[(e.get("resume") or "") for e in (profile.get("job_search") or {}).get(
            "cv_by_title") or []],
    ):
        name = str(raw or "").strip()
        if name.startswith("data/"):
            name = name[len("data/"):]
        if name:
            refs.append(name)
    return refs


def profile_uses(profile, filename):
    """True when `filename` (or the version family it belongs to) is a CV the
    profile references — "the CV the profile actually uses"."""
    refs = profile_resume_refs(profile)
    if not refs:
        return False
    if filename in refs:
        return True
    base = family_base(filename)
    return any(ref for ref in (family_base(r) for r in refs) if ref == base)


def is_tailored(data):
    """The guard for the later tailor feature: a CV carrying
    meta.jobapply.tailored_for_job is ONE job's CV, never the master — it
    must never trigger the profile sync (cv_guide.md's tailor section says
    the same to the AI)."""
    meta = (data or {}).get("meta") or {}
    jobapply = meta.get("jobapply") if isinstance(meta, dict) else None
    return bool(isinstance(jobapply, dict) and jobapply.get("tailored_for_job"))


def should_prompt(data, filename, profile):
    """The ONE trigger rule the counted saves call: the saved/imported CV
    must be the profile's CV (exact or version family) and must not be a
    tailored one-job CV."""
    if is_tailored(data):
        return False
    return bool(profile) and profile_uses(profile, filename)


# --------------------------------------------------------------------------
# text forms: a whitelisted profile value <-> the text a proposal carries
# --------------------------------------------------------------------------


def scalar_text(value):
    """The text form of a scalar YAML value: None -> "", numbers without
    quotes, everything else str(). (The prompt tells the AI the same rule.)"""
    if value is None:
        return ""
    return str(value)


def csv_text(value):
    """A string list as the comma text the profile form itself uses."""
    if not isinstance(value, list):
        return scalar_text(value)
    return ", ".join(str(item) for item in value if str(item).strip())


def languages_text(value):
    """The languages list as "Language: level" lines — the one text form both
    the prompt and the review use (human-readable, deterministic to parse)."""
    if not isinstance(value, list):
        return scalar_text(value)
    lines = []
    for entry in value:
        if not isinstance(entry, dict):
            continue
        language = str(entry.get("language") or "").strip()
        level = str(entry.get("level") or "").strip()
        if language:
            lines.append("{}: {}".format(language, level))
    return "\n".join(lines)


def parse_languages_text(text):
    """"Language: level" lines back into the profile's list shape. A line
    without ":" or with an empty name is skipped — a proposal that cannot be
    parsed is a failed row, never a corrupt profile."""
    entries = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or ":" not in line:
            continue
        language, _, level = line.partition(":")
        language = language.strip()
        if language:
            entries.append({"language": language, "level": level.strip()})
    return entries


def current_text(profile, path):
    """The current value at a whitelisted `where` path, in its text form.
    A missing section or key reads as "" (so a proposal can ADD it)."""
    screening = profile.get("screening") or {}
    experience = profile.get("experience") or {}
    if path == "languages":
        return languages_text(profile.get("languages"))
    if path.startswith("screening.skill_years."):
        key = path[len("screening.skill_years."):]
        skill_years = screening.get("skill_years") or screening.get("tech_years") or {}
        for existing, value in skill_years.items():
            if existing.lower() == key.lower():
                return scalar_text(value)
        return ""
    if path == "experience.prior_companies":
        return csv_text(experience.get("prior_companies"))
    section, _, rest = path.partition(".")
    leaf, _, sub = rest.partition(".")
    value = (experience if section == "experience" else screening).get(leaf)
    if sub:
        value = (value or {}).get(sub) if isinstance(value, dict) else None
    return scalar_text(value)


def parse_path(where):
    """Normalizes a proposal's `where` to a whitelisted path, or None.
    `screening.skill_years.<Skill>` is whitelisted per key (one proposal per
    skill); a legacy `tech_years` mention is healed to skill_years."""
    where = (where or "").strip()
    if where in PROFILE_FIELDS:
        return where
    match = re.match(r"screening\.(?:skill_years|tech_years)\.(.+)$", where)
    if match and match.group(1).strip():
        return "screening.skill_years." + match.group(1).strip()
    return None


def path_label(path):
    """The review row's human label for a `where` path."""
    if path in PROFILE_FIELDS:
        return PROFILE_FIELDS[path][1]
    if path and path.startswith("screening.skill_years."):
        return "Skill years · " + path[len("screening.skill_years."):]
    return path or ""


# --------------------------------------------------------------------------
# validation: the AI's raw list -> the review's rows
# --------------------------------------------------------------------------


def _clean_str(value, cap):
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    return value.strip()[:cap]


def clean_proposals(raw, profile, bank_text):
    """Validates the thread's parsed proposal list against the CURRENT files.
    Returns (kept, dropped): kept rows carry stable ids ("p0"…) and their
    display labels; dropped rows carry a plain `reason`. The exact-match law
    is enforced HERE (a misquoted proposal never reaches the review) and
    AGAIN at apply time (the file may change between review and Apply)."""
    profile = profile or {}
    kept, dropped = [], []
    if not isinstance(raw, list):
        return kept, dropped
    for index, item in enumerate(raw[:MAX_PROPOSALS]):
        if not isinstance(item, dict):
            dropped.append({"reason": "not a proposal object"})
            continue
        file_name = _clean_str(item.get("file"), 20).lower()
        path = parse_path(item.get("where"))
        old = _clean_str(item.get("old"), MAX_OLD)
        new = _clean_str(item.get("new"), MAX_NEW)
        why = _clean_str(item.get("why"), MAX_WHY)
        if file_name not in ("profile", "qa_bank"):
            dropped.append({"reason": _DROP_UNKNOWN_FILE})
            continue
        if file_name == "profile":
            where = path
            if where is None:
                dropped.append({"reason": _DROP_UNKNOWN_PATH,
                                "where": _clean_str(item.get("where"), MAX_WHERE)})
                continue
            if current_text(profile, where) != old:
                dropped.append({"reason": _DROP_STALE_PROFILE, "where": where})
                continue
            if old == new:
                dropped.append({"reason": _DROP_NO_CHANGE, "where": where})
                continue
            kept.append({"id": "p{}".format(len(kept)), "file": "profile",
                         "where": where, "old": old, "new": new, "why": why})
        else:
            where = _clean_str(item.get("where"), MAX_WHERE)
            if bank_text is None:
                dropped.append({"reason": _DROP_NO_BANK, "where": where})
                continue
            if old not in bank_text:
                dropped.append({"reason": _DROP_NOT_FOUND, "where": where})
                continue
            if old == new:
                dropped.append({"reason": _DROP_NO_CHANGE, "where": where})
                continue
            kept.append({"id": "p{}".format(len(kept)), "file": "qa_bank",
                         "where": where, "old": old, "new": new, "why": why})
    return kept, dropped


# --------------------------------------------------------------------------
# apply: one accepted row, against the file's CURRENT content
# --------------------------------------------------------------------------


def _set_nested(profile, parts, value):
    """Writes `value` at the whitelisted path parts, creating the two known
    parent sections (screening / experience.most_recent) when missing. An
    empty value REMOVES the key — profile.yaml never keeps empty fields."""
    node = profile
    for part in parts[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    key = parts[-1]
    if value == "" or value is None:
        node.pop(key, None)
    else:
        node[key] = value


def apply_profile_proposal(profile, prop):
    """Applies ONE accepted profile row against the CURRENT profile dict
    (mutates it; the caller saves through profile_io's writer, which keeps
    every other key — per-search flags included). Raises ValueError with a
    plain sentence when the file no longer says `old` (stale)."""
    path = parse_path(prop.get("where"))
    if path is None:
        raise ValueError(_DROP_UNKNOWN_PATH)
    if current_text(profile, path) != (prop.get("old") or ""):
        raise ValueError(STALE_MESSAGE)
    new = prop.get("new") or ""
    if path == "languages":
        _set_nested(profile, ["languages"], parse_languages_text(new))
        return
    if path == "experience.prior_companies":
        # the profile stores a YAML list (the form edits it as CSV text only)
        items = [item.strip() for item in new.split(",") if item.strip()]
        _set_nested(profile, ["experience", "prior_companies"],
                    items if items else "")  # empty -> key removed
        return
    if path.startswith("screening.skill_years."):
        skill = path[len("screening.skill_years."):]
        screening = profile.get("screening")
        if not isinstance(screening, dict):
            screening = {}
            profile["screening"] = screening
        years = screening.get("skill_years")
        if not isinstance(years, dict):
            # heal the legacy tech_years name so the row lands where the
            # engine reads it (screening.skill_years)
            legacy = screening.get("tech_years")
            years = dict(legacy) if isinstance(legacy, dict) else {}
        existing = None
        for key in years:
            if key.lower() == skill.lower():
                existing = key
                break
        stripped = new.strip()
        if not stripped:
            if existing is not None:
                years.pop(existing, None)
        else:
            try:
                value = int(stripped)
            except ValueError:
                value = stripped
            years[existing if existing is not None else skill] = value
        if years:
            screening["skill_years"] = years
        else:
            screening.pop("skill_years", None)
            screening.pop("tech_years", None)
        return
    kind, _label = PROFILE_FIELDS[path]
    parts = path.split(".")
    if kind == "int":
        stripped = new.strip()
        try:
            value = int(stripped)
        except ValueError:
            value = stripped
        _set_nested(profile, parts, "" if not stripped else value)
        return
    _set_nested(profile, parts, new)


def apply_bank_text(bank_text, prop):
    """ONE accepted answer-bank row: exact-text replace of `old` (first
    occurrence). Raises ValueError with a plain sentence when `old` is no
    longer found exactly — nothing else changes."""
    old = prop.get("old") or ""
    if old not in bank_text:
        raise ValueError(STALE_MESSAGE)
    return bank_text.replace(old, prop.get("new") or "", 1)
