"""app/lib/profile_io.py — profile.yaml <-> HTML form, both directions.

The on-disk shape written here mirrors claude_applicator/profile.template.yaml
section-for-section and key-for-key (see that file for the authoritative schema and
the policy explanations behind each field). This module only handles translating
between that YAML shape and the flat field names used by app/templates/profile.html;
it never talks to the network or shells out (see server.py for the render_templates.py
subprocess call).

job_search.company_blocklist and job_search.exclude_title_keywords have a UI since
DONTAPPLY-001 (2026-12-10); since NAV-001 (2026-12-10) it lives on its own page,
/dashboard/dont-apply (Application Dashboard → "Don't apply to"). The section posts a
`dont_apply_section=1` marker and build_profile()/validate() then take both lists from
the form (validate_dont_apply()/apply_dont_apply(), one function each shared with the
standalone save route); without the marker they are preserved as-is from the existing
profile.yaml so other callers never wipe them. Since PAGES-001 step 4 (2026-12-10) the
Profile form ALSO edits the title words ("Jobs you never want to apply to") behind its
own `exclude_words_section=1` marker — that branch writes ONLY
exclude_title_keywords, through the same one writer (exclude_keywords_from_form()),
and always preserves company_blocklist. Since LANG-001 (2026-12-13) the Profile form
also edits job_search.posting_languages ("Job languages" checkboxes) behind the
`posting_languages_section=1` marker — same preservation rule, one writer
(posting_languages_from_form()); nothing ticked removes the key (= no language
filter). The remaining advanced job_search knobs the MVP wizard does
not expose a UI for (cv_by_title, titles/locations hints, remote_first, workplace_type,
posted_within_hours) are written with the same sensible defaults profile.template.yaml
ships with, or preserved as-is from an existing profile.yaml when editing (see
load_profile()/build_profile()) so re-saving the form never silently drops hand-edited
values in those knobs.

Since PORT-001 (a)'s follow-up (2026-12-13) the engine also honours PER-ENTRY
job_search.search_queries keys (claude_applicator/query_plan.py): enabled (bool,
default true — false = the scheduled round skips the search, the TL-057 fix),
max_pages (int, default unlimited) and lang (str, default en), plus any other
non-form key a hand edit puts on an entry. The Profile form has no input for them
(owner decides the UI); they ride through load -> form -> save as ONE hidden
`sq_extra` input per row (JSON, see _encode_entry_extra) so they stay with THEIR
row through reorder/delete/add — matching by position after edits would pin flags
onto the wrong search. A save from a form that carries no sq_extra at all (the
retired onboarding draft, any pre-fix form) writes plain entries — engine defaults.
"""
import datetime
import json
import os

import yaml

from . import paths

MAX_SEARCH_QUERIES = 6

# LANG-001 (2026-12-13): job_search.posting_languages — the Profile page's "Job
# languages" checkboxes, ISO 639-1 codes. Meaning for the user: "Only apply to jobs
# written in these languages that don't require any other language." An unset or
# empty list = no language filter (the engine applies to posts in any language).
# Checkbox order is also the SAVE order (a stable sort puts unknown codes — kept
# from a hand-edited profile, never dropped — in their submitted order at the end).
# LANG-002 (2026-12-13, owner: "Let's stay with English, German, and Spanish."): the
# offered checkboxes are ONLY these three. A saved code outside the list (e.g. fr —
# a checkbox until LANG-002 — or a hand-edited ja) still renders as a ticked extra
# row and is never dropped; the engine's checker stays language-agnostic.
POSTING_LANGUAGE_CHOICES = [
    ("en", "English"),
    ("de", "German"),
    ("es", "Spanish"),
]

# ANY-USER-001 C1: job_search.experience_levels, in the order they are saved.
EXPERIENCE_LEVELS = ("entry", "mid", "senior", "lead")

TRI_STATE_TRUE = "yes"
TRI_STATE_FALSE = "no"
TRI_STATE_NULL = ""

# "Fill my profile from my CV" (cv_extract job kind, see app/lib/jobs.py) — the ONLY
# top-level keys its output YAML is allowed to contain. Mirrors profile.yaml's own field
# names/shapes but flattened one level (no identity:/location:/experience: nesting for
# the scalar fields) since a CV extraction has nothing to say about the rest of
# profile.yaml (work authorization, compensation, screening, job search, ...). Used both
# to build the extraction prompt (jobs.py) and to filter the agent's output before it
# ever reaches app_state.json — an agent writing an extra key is silently ignored, never
# trusted.
CV_EXTRACT_ALLOWED_KEYS = (
    "full_name", "email", "phone", "current_city", "country",
    "languages", "education", "certifications", "experience",
    "technical_stack", "portfolio_projects",
)


def tri_to_yaml(val):
    if val == TRI_STATE_TRUE:
        return True
    if val == TRI_STATE_FALSE:
        return False
    return None


def tri_from_yaml(val):
    if val is True:
        return TRI_STATE_TRUE
    if val is False:
        return TRI_STATE_FALSE
    return TRI_STATE_NULL


def csv_to_list(s):
    if not s:
        return []
    return [p.strip() for p in s.split(",") if p.strip()]


def list_to_csv(lst):
    return ", ".join(lst or [])


def to_number(s, default=0):
    s = (s or "").strip()
    if not s:
        return default
    try:
        f = float(s)
    except ValueError:
        return default
    return int(f) if f.is_integer() else f


def load_profile():
    """Returns the parsed profile.yaml dict, or None if it doesn't exist yet."""
    if not os.path.isfile(paths.PROFILE_YAML):
        return None
    with open(paths.PROFILE_YAML, encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    return data or {}


def save_profile_yaml(data):
    os.makedirs(os.path.dirname(paths.PROFILE_YAML), exist_ok=True)
    with open(paths.PROFILE_YAML, "w", encoding="utf-8") as fh:
        yaml.dump(data, fh, sort_keys=False, allow_unicode=True, default_flow_style=False)


def parse_cv_extract_yaml(path):
    """Reads and validates a cv_extract job's output YAML (see app/lib/jobs.py). Returns a
    dict filtered down to CV_EXTRACT_ALLOWED_KEYS on success. Raises ValueError with a
    human-readable reason on anything malformed — bad YAML syntax, or a top level that
    isn't a mapping at all — so the caller can surface a clear job failure instead of
    storing a bogus draft."""
    with open(path, encoding="utf-8") as fh:
        try:
            raw = yaml.safe_load(fh)
        except yaml.YAMLError as exc:
            # Only PyYAML's short "problem" phrase — never str(exc), whose problem_mark
            # context quotes the offending line (i.e. extracted personal data).
            raise ValueError("not valid YAML ({})".format(getattr(exc, "problem", None) or "syntax error"))
    if not isinstance(raw, dict):
        raise ValueError("top level of the file isn't a mapping of keys to values")
    return {k: v for k, v in raw.items() if k in CV_EXTRACT_ALLOWED_KEYS}


# ------------------------------------------------------------------------------
# YAML -> flat form dict (for pre-filling the edit form)
# ------------------------------------------------------------------------------

def _clean(value):
    """A template placeholder is shown as an empty field, never as literal CHANGEME."""
    value = value or ""
    return "" if (isinstance(value, str) and "CHANGEME" in value) else value


def form_from_profile(profile):
    """profile: parsed profile.yaml dict (or {} for a blank/new form). Returns a flat
    dict of form-field-name -> string/bool, matching the <input name="..."> values used
    in app/templates/profile.html."""
    profile = profile or {}
    identity = profile.get("identity") or {}
    acct = profile.get("account_credentials") or {}
    location = profile.get("location") or {}
    auth = profile.get("work_authorization") or {}
    comp = profile.get("compensation") or {}
    experience = profile.get("experience") or {}
    most_recent = experience.get("most_recent") or {}
    screening = profile.get("screening") or {}
    job_search = profile.get("job_search") or {}

    f = {
        "full_name": identity.get("full_name") or "",
        "email": identity.get("email") or "",
        "email_external": identity.get("email_external") or "",
        "phone": identity.get("phone") or "",
        "portfolio": identity.get("portfolio") or "",
        "github": identity.get("github") or "",
        "linkedin": identity.get("linkedin") or "",
        "acc_username": acct.get("username") or "",
        "acc_password": acct.get("password") or "",
        "current_city": location.get("current_city") or "",
        "street_address": location.get("street_address") or "",
        "postal_code": location.get("postal_code") or "",
        "country": location.get("country") or "",
        "relocating_to": location.get("relocating_to") or "",
        "relocation_date": location.get("relocation_date") or "",
        "remote_preference": location.get("remote_preference") or "",
        "travel": location.get("travel") or "",
        "location_note": location.get("note") or "",
        "must_be_based_in": location.get("must_be_based_in") or "",
        "onsite_hybrid_cities": list_to_csv(location.get("onsite_hybrid_cities") or []),
        "willing_to_relocate": bool(location.get("willing_to_relocate")),
        "authorized_in": list_to_csv(auth.get("authorized_in") or []),
        "visa_sponsorship_required": tri_from_yaml(auth.get("visa_sponsorship_required")),
        "nationality": _clean(auth.get("nationality")),
        "eu_citizen": tri_from_yaml(auth.get("eu_citizen")),
        "right_to_work_eu": tri_from_yaml(auth.get("right_to_work_eu")),
        "work_permit_type": auth.get("work_permit_type") or "",
        "work_permit_note": auth.get("work_permit_note") or "",
        "citizenship_gate_pick_citizen": bool(auth.get("citizenship_gate_pick_citizen")),
        "currency": _clean(comp.get("currency")),
        "comp_floor": comp.get("floor") if comp.get("floor") is not None else "",
        "comp_target": comp.get("target") if comp.get("target") is not None else "",
        "comp_range_low": comp.get("range_low") if comp.get("range_low") is not None else "",
        "comp_range_high": comp.get("range_high") if comp.get("range_high") is not None else "",
        "comp_forced_single_number": comp.get("forced_single_number")
        if comp.get("forced_single_number") is not None else "",
        "comp_range_or_text_field": _clean(comp.get("range_or_text_field")),
        "comp_strategy_note": comp.get("strategy_note") or "",
        "resume_file": _clean(profile.get("resume_file")),
        "exp_company": most_recent.get("company") or "",
        "exp_title": most_recent.get("title") or "",
        "exp_industry": most_recent.get("industry") or "",
        "exp_mode": most_recent.get("mode") or "",
        "exp_start": most_recent.get("start") or "",
        "exp_end": most_recent.get("end") or "",
        "exp_highlight": most_recent.get("highlight") or "",
        "prior_companies": list_to_csv(experience.get("prior_companies") or []),
        "exp_summary": experience.get("summary") or "",
        "technical_stack": list_to_csv(profile.get("technical_stack") or []),
        "screening_total_years_experience": screening.get("total_years_experience")
        if screening.get("total_years_experience") is not None else "",
        # Legacy fallback: old profile.yaml files wrote default_unlisted_tech_years.
        "screening_default_unlisted_skill_years": screening.get("default_unlisted_skill_years")
        if screening.get("default_unlisted_skill_years") is not None
        else (screening.get("default_unlisted_tech_years")
              if screening.get("default_unlisted_tech_years") is not None else ""),
        "screening_notice_period": screening.get("notice_period") or "",
        "screening_earliest_start_date": screening.get("earliest_start_date") or "",
        "screening_willing_to_relocate": tri_from_yaml(screening.get("willing_to_relocate")),
        "screening_willing_remote": tri_from_yaml(screening.get("willing_remote")),
        "screening_willing_hybrid": tri_from_yaml(screening.get("willing_hybrid")),
        "screening_willing_onsite": tri_from_yaml(screening.get("willing_onsite")),
        "screening_has_bachelors_degree": tri_from_yaml(screening.get("has_bachelors_degree")),
        "screening_has_drivers_license": tri_from_yaml(screening.get("has_drivers_license")),
        "screening_requires_sponsorship": tri_from_yaml(screening.get("requires_sponsorship")),
        "screening_gender": screening.get("gender") or "prefer not to say",
        "mail_label": profile.get("mail_label") or "Job Applications",
    }

    languages = profile.get("languages") or []
    f["languages"] = [{"language": e.get("language", ""), "level": e.get("level", "")} for e in languages]

    education = profile.get("education") or []
    f["education"] = [
        {"degree": e.get("degree", ""), "school": e.get("school", ""), "years": e.get("years", "")}
        for e in education
    ]

    f["certifications"] = list(profile.get("certifications") or [])

    projects = profile.get("portfolio_projects") or []
    f["portfolio_projects"] = [{"name": p.get("name", ""), "desc": p.get("desc", "")} for p in projects]

    # Legacy fallback: old profile.yaml files wrote tech_years.
    skill_years = screening.get("skill_years") or screening.get("tech_years") or {}
    f["skill_years"] = [{"key": k, "val": v} for k, v in skill_years.items()]

    search_queries = job_search.get("search_queries") or []
    f["search_queries"] = [
        {
            "query": _clean(q.get("query", "")),
            "location": _clean(q.get("location", "")),
            "filters": q.get("filters", ""),
            "resume": _clean(q.get("resume", "")),
            # PORT-001 (a) follow-up: the entry's engine flags (enabled/max_pages/lang,
            # …) as JSON for the row's hidden sq_extra input — the form carries them so
            # a save neither re-enables a switched-off search nor drops page caps or
            # languages (the TL-057 fix must survive a Profile save).
            "extra_json": _encode_entry_extra(q),
        }
        for q in search_queries[:MAX_SEARCH_QUERIES]
    ]

    # "Don't apply to" page (dont_apply.html). YAML parses an unquoted until date (2026-10-15) as a
    # datetime.date — a <input type="date"> needs the ISO string; empty stays "".
    f["company_blocklist"] = [
        {
            "company": e.get("company") or "",
            "until": "" if e.get("until") is None else str(e.get("until")),
            "reason": e.get("reason") or "",
        }
        for e in (job_search.get("company_blocklist") or [])
    ]
    f["exclude_title_keywords"] = list_to_csv(job_search.get("exclude_title_keywords") or [])

    # LANG-001: the "Job languages" checkboxes read the raw code list; the template
    # ticks the known codes and renders any other saved code as a ticked extra row
    # (server passes the precomputed extras — see server.profile_context).
    f["posting_languages"] = [str(c) for c in (job_search.get("posting_languages") or [])]

    # ANY-USER-001 C1: the role brief (the user's own words) and the wanted levels.
    f["role_brief"] = str(job_search.get("role_brief") or "")
    f["experience_levels"] = experience_levels(job_search.get("experience_levels"))

    return f


def form_from_cv_extract(data):
    """data: a CV_EXTRACT_ALLOWED_KEYS-filtered dict (see parse_cv_extract_yaml). Returns a
    flat dict shaped like form_from_profile()'s output, covering only the subset of form
    fields a CV extraction can plausibly produce — used purely to pre-fill EMPTY profile
    form fields (see merge_profile_draft), never to overwrite a saved value."""
    data = data or {}
    experience = data.get("experience") or {}
    most_recent = experience.get("most_recent") or {}

    draft = {
        "full_name": data.get("full_name") or "",
        "email": data.get("email") or "",
        "phone": data.get("phone") or "",
        "current_city": data.get("current_city") or "",
        "country": data.get("country") or "",
        "exp_company": most_recent.get("company") or "",
        "exp_title": most_recent.get("title") or "",
        "exp_industry": most_recent.get("industry") or "",
        "exp_mode": most_recent.get("mode") or "",
        "exp_start": most_recent.get("start") or "",
        "exp_end": most_recent.get("end") or "",
        "exp_highlight": most_recent.get("highlight") or "",
        "prior_companies": list_to_csv(experience.get("prior_companies") or []),
        "exp_summary": experience.get("summary") or "",
        "technical_stack": list_to_csv(data.get("technical_stack") or []),
        "languages": [
            {"language": e.get("language", ""), "level": e.get("level", "")}
            for e in (data.get("languages") or [])
        ],
        "education": [
            {"degree": e.get("degree", ""), "school": e.get("school", ""), "years": e.get("years", "")}
            for e in (data.get("education") or [])
        ],
        "certifications": list(data.get("certifications") or []),
        "portfolio_projects": [
            {"name": p.get("name", ""), "desc": p.get("desc", "")}
            for p in (data.get("portfolio_projects") or [])
        ],
    }
    return draft


def merge_profile_draft(form, draft):
    """form: form_from_profile()'s output (the saved profile, or a blank one). draft:
    form_from_cv_extract()'s output, or None. Returns a new dict where a draft value only
    shows up for a field that's currently empty/falsy in form — any non-empty saved value
    wins. Same "empty means unset" convention the rest of this module already uses."""
    if not draft:
        return form
    merged = dict(form)
    for key, draft_val in draft.items():
        if not merged.get(key):
            merged[key] = draft_val
    return merged


# ------------------------------------------------------------------------------
# Flat form (request.form — a dict-like object with .get()/.getlist(), same shape whether
# it's Flask's ImmutableMultiDict or Starlette's FormData) -> profile.yaml dict
# ------------------------------------------------------------------------------

def _zip_lists(form, *names):
    """Given parallel array field names (e.g. lang_language[], lang_level[]), zip them
    into a list of tuples, one per submitted row."""
    lists = [form.getlist(n) for n in names]
    return list(zip(*lists)) if lists and lists[0] else []


# The four search_queries keys the Profile form has real inputs for; every OTHER key
# on an entry is an engine/hand-edit flag carried through the form hidden (see
# _encode_entry_extra). PORT-001 (a) follow-up, 2026-12-13.
_SQ_KNOWN_KEYS = ("query", "location", "filters", "resume")


def _encode_entry_extra(entry):
    """One search_queries entry's keys beyond the four form fields (enabled,
    max_pages, lang, any hand-edited extra), as a JSON string for the row's hidden
    `sq_extra` input. "{}" = no flags (a fresh entry)."""
    extra = {k: v for k, v in (entry or {}).items() if k not in _SQ_KNOWN_KEYS}
    return json.dumps(extra, ensure_ascii=False)


def _decode_entry_extra(raw):
    """The inverse: the hidden input's JSON back into a dict — {} for a new row
    (empty value) or anything unreadable (never trust the browser more than needed).
    build_profile() never lets these keys override the four form fields."""
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


# What a real run cannot do without — required at save time and never written as a
# placeholder; see build_profile() below. Until 2026-11-25 this also demanded phone, city,
# country, nationality and currency. ONBOARD-001 (Luis) reduced it to the three a run
# cannot skip its way past: the name and email every form takes, and the salary number
# the engine types when a form forces one (an empty one would be written as 0 — the one
# answer that must never be guessed). The rest stays on the Profile page as optional: the
# routine already treats a blank as "no answer" and skips-and-logs the field (CLAUDE.md).
# One email only: the same address is used for LinkedIn and for external application forms
# (it should be the one on the LinkedIn account).
REQUIRED_FIELDS = [
    ("full_name", "Full name"),
    ("email", "Email"),
    ("comp_forced_single_number", "Salary — single number"),
]
OPTIONAL_NOTE = "(optional — some forms ask for it; a job that needs it is skipped until you add it)"


def validate(form):
    """Returns a list of human-readable error strings; empty list = OK to save."""
    errors = []
    for field, label in REQUIRED_FIELDS:
        if not (form.get(field) or "").strip():
            errors.append("{} is required.".format(label))
    queries = list(zip(form.getlist("sq_query"), form.getlist("sq_location")))
    filled = [(q, loc) for q, loc in queries if q.strip()]
    if not filled:
        errors.append("At least one job search is required — what to search for, and where.")
    elif any(not loc.strip() for _q, loc in filled):
        errors.append("Every job search needs a location (a country or a city).")
    if len(filled) > MAX_SEARCH_QUERIES:
        errors.append("Job searches: at most {} entries.".format(MAX_SEARCH_QUERIES))
    # "Don't apply to" — only judged when its section was actually submitted (the marker
    # the /dashboard/dont-apply page posts); absent marker = the lists aren't in this form.
    if form.get("dont_apply_section") == "1":
        errors.extend(validate_dont_apply(form))
    return errors


def validate_dont_apply(form):
    """The "Don't apply to" rules and messages (DONTAPPLY-001), on their own — shared by
    validate()'s marker branch above and the standalone /dashboard/dont-apply save."""
    errors = []
    rows = [
        (c.strip(), u.strip(), r.strip())
        for c, u, r in _zip_lists(form, "bl_company", "bl_until", "bl_reason")
    ]
    if any((not company) and (until or reason) for company, until, reason in rows):
        errors.append("Don't apply to: every company row needs a company name.")
    for company, until, _reason in rows:
        if until:
            try:
                datetime.date.fromisoformat(until)
            except ValueError:
                errors.append(
                    "Don't apply to: the date for '{}' must be a date (YYYY-MM-DD).".format(company)
                )
    return errors


def exclude_keywords_from_form(form):
    """job_search.exclude_title_keywords from a form, by the DONTAPPLY-001 rules:
    csv_to_list already strips and drops empties; de-duplicate case-insensitively,
    keeping the first occurrence's original spelling. The ONE writer for BOTH pages
    that edit the list (PAGES-001 2.2) — apply_dont_apply() (the "Don't apply to"
    page's marker branch) and build_profile()'s exclude_words_section branch (the
    Profile page's "Jobs you never want to apply to" field) — so they can never
    fall out of sync."""
    keywords_seen = set()
    exclude_title_keywords = []
    for keyword in csv_to_list(form.get("exclude_title_keywords") or ""):
        key = keyword.lower()
        if key not in keywords_seen:
            keywords_seen.add(key)
            exclude_title_keywords.append(keyword)
    return exclude_title_keywords


def posting_languages_from_form(form):
    """job_search.posting_languages from a form, by the LANG-001 rules (2026-12-13):
    the Profile page's "Job languages" checkboxes post the codes
    (form field name: posting_languages). Strip + lowercase (ISO 639-1 codes have one
    canonical spelling, so a hand-edited `EN` heals to `en` on the next save),
    de-duplicate, and sort by the checkbox order of POSTING_LANGUAGE_CHOICES — a
    stable sort, so codes the checkbox list doesn't know keep their submitted order
    at the end. The ONE writer (same rule as exclude_keywords_from_form()); an empty
    result means "no language filter" and the caller drops the key entirely."""
    seen = set()
    codes = []
    for value in form.getlist("posting_languages"):
        code = (value or "").strip().lower()
        if code and code not in seen:
            seen.add(code)
            codes.append(code)
    order = {code: i for i, (code, _name) in enumerate(POSTING_LANGUAGE_CHOICES)}
    return sorted(codes, key=lambda code: order.get(code, len(order)))


def experience_levels(values):
    """The known levels in `values` (a list, or anything else = none), in fixed order."""
    if not isinstance(values, (list, tuple)):
        return []
    wanted = {str(v).strip().lower() for v in values}
    return [level for level in EXPERIENCE_LEVELS if level in wanted]


class FlatForm:
    """A form_from_profile()-shaped dict dressed up as the posted About-you form, so
    a page that edits only a few fields (ANY-USER-001: /setup) saves through the
    same validate()/build_profile() path without dropping the rest. Every section
    marker is set: the lists carry the saved values unless the caller changed them."""

    _ROWS = (
        ("languages", (("lang_language", "language"), ("lang_level", "level"))),
        ("education", (("edu_degree", "degree"), ("edu_school", "school"), ("edu_years", "years"))),
        ("portfolio_projects", (("proj_name", "name"), ("proj_desc", "desc"))),
        ("skill_years", (("skillyears_key", "key"), ("skillyears_val", "val"))),
        ("search_queries", (("sq_query", "query"), ("sq_location", "location"),
                            ("sq_filters", "filters"), ("sq_resume", "resume"),
                            ("sq_extra", "extra_json"))),
    )

    def __init__(self, form):
        text = lambda v: "" if v is None else str(v)
        rows = dict(self._ROWS)
        self._data = {
            "exclude_words_section": "1",
            "posting_languages_section": "1",
            "role_brief_section": "1",
        }
        for key, value in form.items():
            if key in rows:
                for field, name in rows[key]:
                    self._data[field] = [text(row.get(name)) for row in value or []]
            elif key == "certifications":
                self._data["cert_text"] = [text(v) for v in value or []]
            elif isinstance(value, (list, tuple)):
                self._data[key] = [text(v) for v in value]
            elif isinstance(value, bool):
                self._data[key] = "on" if value else ""
            else:
                self._data[key] = text(value)

    def get(self, name, default=""):
        return self._data.get(name, default)

    def getlist(self, name):
        value = self._data.get(name, [])
        return list(value) if isinstance(value, list) else [value]


def apply_dont_apply(profile, form):
    """Applies the two "Don't apply to" lists from the form onto the profile dict — in
    place AND returned. DONTAPPLY-001 rules: a saved blocklist entry with the same
    company (case-insensitive) is the base for the new row so any extra keys survive;
    until empty → YAML null (indefinite), else the typed string; an empty company drops
    the row. Keywords go through exclude_keywords_from_form() (the one writer the
    Profile page's field shares, PAGES-001 2.2). Used by build_profile()'s marker
    branch (below) and by the standalone /dashboard/dont-apply save route."""
    profile = profile or {}
    job_search = profile.get("job_search")
    if not isinstance(job_search, dict):
        job_search = {}
    blocklist_by_company = {}
    for entry in job_search.get("company_blocklist") or []:
        name = (entry.get("company") or "").strip() if isinstance(entry, dict) else ""
        if name:
            blocklist_by_company.setdefault(name.lower(), entry)
    company_blocklist = []
    for company, until, reason in _zip_lists(form, "bl_company", "bl_until", "bl_reason"):
        company = company.strip()
        if not company:
            continue
        # Same company as a saved entry (case-insensitive) → start from a copy of it
        # so keys the app doesn't edit survive; the three keys below are then set.
        entry = dict(blocklist_by_company.get(company.lower()) or {})
        entry["company"] = company
        until = until.strip()
        entry["until"] = until or None  # YAML null = indefinite
        entry["reason"] = reason.strip()
        company_blocklist.append(entry)
    job_search["company_blocklist"] = company_blocklist
    job_search["exclude_title_keywords"] = exclude_keywords_from_form(form)
    profile["job_search"] = job_search
    return profile


def default_resume_path(existing=None, cv_pool=None):
    """The resume path a profile falls back to: keep a saved one that still exists, else
    the newest PDF in the CV pool (uploaded or generated), else '' — never a placeholder."""
    current = ((existing or {}).get("resume_file") or "").strip()
    if current and "CHANGEME" not in current and os.path.isfile(paths.engine_file(current)):
        return current
    pool = list(cv_pool or [])
    if pool:
        newest = max(pool, key=lambda f: os.path.getmtime(os.path.join(paths.CV_DATA_DIR, f)))
        return "data/{}".format(newest)
    return ""


def _money(n):
    try:
        return "{:,}".format(int(n))
    except (TypeError, ValueError):
        return str(n)


def build_profile(form, existing=None, cv_pool=None):
    """form: request.form (Flask's ImmutableMultiDict or Starlette's FormData — both
    support .get()/.getlist(), so this function is framework-agnostic). existing: previously-loaded
    profile.yaml dict (or None) — used to preserve advanced job_search knobs the
    wizard doesn't expose a UI for. cv_pool: filenames in claude_applicator/data/ (see
    state.cv_pdfs) — the default resume is picked from it when the form doesn't name one.
    Returns the full profile dict, ready for save_profile_yaml()."""
    existing = existing or {}
    existing_job_search = existing.get("job_search") or {}

    g = lambda name: (form.get(name) or "").strip()

    resume_file = g("resume_file") or default_resume_path(existing, cv_pool)
    single_number = to_number(g("comp_forced_single_number"), 0)
    range_low = to_number(g("comp_range_low"), 0)
    range_high = to_number(g("comp_range_high"), 0)
    range_text = g("comp_range_or_text_field")
    if not range_text:
        if range_low and range_high:
            range_text = "{}-{}".format(_money(range_low), _money(range_high))
        elif single_number:
            range_text = _money(single_number)

    languages = [
        {"language": lang, "level": level}
        for lang, level in _zip_lists(form, "lang_language", "lang_level")
        if lang.strip() or level.strip()
    ]
    education = [
        {"degree": degree, "school": school, "years": years}
        for degree, school, years in _zip_lists(form, "edu_degree", "edu_school", "edu_years")
        if degree.strip() or school.strip() or years.strip()
    ]
    certifications = [c.strip() for c in form.getlist("cert_text") if c.strip()]
    portfolio_projects = [
        {"name": name, "desc": desc}
        for name, desc in _zip_lists(form, "proj_name", "proj_desc")
        if name.strip() or desc.strip()
    ]
    skill_years = {
        key.strip().lower(): to_number(val, 0)
        for key, val in _zip_lists(form, "skillyears_key", "skillyears_val")
        if key.strip()
    }
    sq_rows = _zip_lists(form, "sq_query", "sq_location", "sq_filters", "sq_resume")
    sq_extras = form.getlist("sq_extra")
    if len(sq_extras) != len(sq_rows):
        # Rows that carry no sq_extra at all (the retired onboarding draft, any form
        # from before the hidden field existed): EVERY row is treated as flag-free —
        # padding positionally could pin flags onto the wrong row after edits.
        sq_extras = [""] * len(sq_rows)
    search_queries = []
    for (query, location, filters, resume), extra_raw in zip(sq_rows, sq_extras):
        if not query.strip():
            continue
        entry = {"query": query.strip(), "location": location.strip(), "filters": filters,
                 "resume": (resume.strip() or resume_file)}
        # PORT-001 (a) follow-up: the row's hidden sq_extra JSON — the engine's
        # per-entry flags (enabled/max_pages/lang) and any other saved key. Known form
        # keys can never be overridden by it; a new row's empty JSON adds nothing.
        for key, value in _decode_entry_extra(extra_raw).items():
            if key not in _SQ_KNOWN_KEYS:
                entry[key] = value
        search_queries.append(entry)
    search_queries = search_queries[:MAX_SEARCH_QUERIES]

    # "Don't apply to": the two lists the /dashboard/dont-apply page edits. Only taken
    # from the form when its section was submitted (dont_apply_section=1) — a
    # build_profile() call without the marker (other callers, or a form from before the
    # page existed) preserves the saved values instead of silently wiping them.
    company_blocklist = existing_job_search.get("company_blocklist", [])
    exclude_title_keywords = existing_job_search.get("exclude_title_keywords", [])
    if form.get("dont_apply_section") == "1":
        # One function with the standalone save (NAV-001): apply_dont_apply() computes
        # both lists onto the existing job_search dict; read them back out of the scratch
        # copy so build_profile's own profile dict below stays the single write shape.
        scratch = {"job_search": existing_job_search}
        apply_dont_apply(scratch, form)
        company_blocklist = scratch["job_search"]["company_blocklist"]
        exclude_title_keywords = scratch["job_search"]["exclude_title_keywords"]
    elif form.get("exclude_words_section") == "1":
        # PAGES-001 2.2 (2026-12-10): the Profile page's "Jobs you never want to apply
        # to" field edits ONLY the title words, through the SAME one writer the "Don't
        # apply to" page uses (exclude_keywords_from_form) — so both pages write the
        # same list the same way. The company blocklist is that page's list and is
        # ALWAYS preserved here (the Profile form never carries its rows).
        exclude_title_keywords = exclude_keywords_from_form(form)

    # LANG-001 (2026-12-13): the Profile form's "Job languages" checkboxes edit
    # job_search.posting_languages ONLY when their section was submitted
    # (posting_languages_section=1) — any other save path preserves the saved list
    # exactly, the same marker rule as dont_apply_section above. An empty result
    # (nothing ticked) removes the key = no language filter.
    posting_languages = existing_job_search.get("posting_languages", [])
    if form.get("posting_languages_section") == "1":
        posting_languages = posting_languages_from_form(form)

    # ANY-USER-001 C1: same marker rule — only a form carrying the "What jobs do
    # you want?" section may change the brief and the levels.
    role_brief = existing_job_search.get("role_brief")
    levels = existing_job_search.get("experience_levels")
    if form.get("role_brief_section") == "1":
        role_brief = g("role_brief").replace("\r\n", "\n")
        levels = experience_levels(form.getlist("experience_levels"))

    profile = {
        "identity": {
            "full_name": g("full_name"),
            "email": g("email"),
            # One address for everything (LinkedIn + external forms) — the form asks for
            # just one; the engine still reads both keys.
            "email_external": g("email_external") or g("email"),
            "phone": g("phone"),
            "portfolio": g("portfolio"),
            "github": g("github"),
            "linkedin": g("linkedin"),
        },
        "account_credentials": {
            "username": g("acc_username"),
            "password": g("acc_password"),
        },
        "do_not_use": existing.get("do_not_use") or {"phones": [], "emails": []},
        "location": {
            "current_city": g("current_city"),
            "street_address": g("street_address"),
            "postal_code": g("postal_code"),
            "country": g("country"),
            "relocating_to": g("relocating_to") or None,
            "relocation_date": g("relocation_date") or None,
            "remote_preference": g("remote_preference"),
            "travel": g("travel"),
            "note": g("location_note"),
            "must_be_based_in": g("must_be_based_in") or None,
            "onsite_hybrid_cities": csv_to_list(g("onsite_hybrid_cities")),
            "willing_to_relocate": form.get("willing_to_relocate") == "on",
        },
        "work_authorization": {
            "authorized_in": csv_to_list(g("authorized_in")),
            "visa_sponsorship_required": tri_to_yaml(g("visa_sponsorship_required")),
            "nationality": g("nationality"),
            "eu_citizen": tri_to_yaml(g("eu_citizen")),
            "right_to_work_eu": tri_to_yaml(g("right_to_work_eu")),
            "work_permit_type": g("work_permit_type"),
            "work_permit_note": g("work_permit_note"),
            "citizenship_gate_pick_citizen": form.get("citizenship_gate_pick_citizen") == "on",
        },
        "compensation": {
            "currency": g("currency").upper(),
            "floor": to_number(g("comp_floor"), 0),
            "target": to_number(g("comp_target"), 0),
            "range_low": range_low,
            "range_high": range_high,
            "forced_single_number": single_number,
            "range_or_text_field": range_text,
            "strategy_note": g("comp_strategy_note"),
        },
        "languages": languages,
        "education": education,
        "certifications": certifications,
        "experience": {
            "most_recent": {
                "company": g("exp_company"),
                "title": g("exp_title"),
                "industry": g("exp_industry"),
                "mode": g("exp_mode"),
                "start": g("exp_start"),
                "end": g("exp_end"),
                "highlight": g("exp_highlight"),
            },
            "prior_companies": csv_to_list(g("prior_companies")),
            "summary": g("exp_summary"),
        },
        "portfolio_projects": portfolio_projects,
        "technical_stack": csv_to_list(g("technical_stack")),
        "resume_file": resume_file,
        "screening": {
            "total_years_experience": to_number(g("screening_total_years_experience"), None),
            "default_unlisted_skill_years": to_number(g("screening_default_unlisted_skill_years"), 0),
            "skill_years": skill_years,
            "notice_period": g("screening_notice_period"),
            "earliest_start_date": g("screening_earliest_start_date"),
            "willing_to_relocate": tri_to_yaml(g("screening_willing_to_relocate")),
            "willing_remote": tri_to_yaml(g("screening_willing_remote")),
            "willing_hybrid": tri_to_yaml(g("screening_willing_hybrid")),
            "willing_onsite": tri_to_yaml(g("screening_willing_onsite")),
            "has_bachelors_degree": tri_to_yaml(g("screening_has_bachelors_degree")),
            "has_drivers_license": tri_to_yaml(g("screening_has_drivers_license")),
            "requires_sponsorship": tri_to_yaml(g("screening_requires_sponsorship")),
            "gender": g("screening_gender") or "prefer not to say",
        },
        "job_search": {
            "search_queries": search_queries,
            # company_blocklist / exclude_title_keywords come from the "Don't apply to"
            # page (already decided by the dont_apply_section marker above). The remaining
            # advanced knobs the MVP wizard doesn't expose a form for: keep whatever was
            # already in profile.yaml (empty defaults for a brand-new profile) so
            # re-saving the form never clobbers hand-edited values.
            "cv_by_title": existing_job_search.get("cv_by_title", []),
            "company_blocklist": company_blocklist,
            "titles": existing_job_search.get("titles", []),
            "locations": existing_job_search.get("locations", []),
            "remote_first": existing_job_search.get("remote_first", True),
            "workplace_type": existing_job_search.get("workplace_type", "remote"),
            "posted_within_hours": existing_job_search.get("posted_within_hours", 24),
            "exclude_title_keywords": exclude_title_keywords,
            "posting_languages": posting_languages or [],
        },
        "mail_label": g("mail_label") or "Job Applications",
    }
    # LANG-001: nothing ticked (or nothing saved) = no language filter — the key is
    # REMOVED rather than written as an empty list, so profile.yaml stays clean and
    # the engine's "unset or empty = no filter" reads the same either way.
    if not profile["job_search"]["posting_languages"]:
        del profile["job_search"]["posting_languages"]
    # Written only when there is something to say: an old profile stays as it was.
    if role_brief:
        profile["job_search"]["role_brief"] = role_brief
    if levels:
        profile["job_search"]["experience_levels"] = levels
    return profile
