"""app/lib/setup_page.py — the data behind the one setup page, /setup (ANY-USER-001 C7).

Step states are computed live from the same sources the rest of the app uses. What the
AI suggests from the CV is validated here, kept in app_state.json only to be SHOWN, and
reaches profile.yaml only through the user's Save (profile_io's one build/validate path).
Salary and visa answers are never taken from the AI: parse_suggestion() has no key for
them.
"""
import json
import re

import yaml

from . import jobs, profile_io, state

MAX_ROLES = 5
STEPS = (
    ("cv", "Your CV"),
    ("ai", "Your AI"),
    ("linkedin", "LinkedIn"),
    ("jobs", "The jobs you want"),
    ("test", "Try it"),
)
STEP_KEYS = [key for key, _title in STEPS]
WORK_CHOICES = (("remote", "Remote"), ("hybrid", "Hybrid"), ("onsite", "On-site"))

BAD_SUGGESTION = ("The AI's answer could not be used. Try again, or type the jobs "
                  "you want yourself below.")


# ------------------------------------------------------------------ step states

def done_steps():
    status, st = state.compute_status()
    profile_ok = any(i["key"] == "profile_saved" and i["ok"] for i in state.readiness()[0])
    return {
        "cv": bool(state.cv_pdfs()),
        "ai": state.application_connected(),
        "linkedin": bool(st.get("linkedin_confirmed")),
        "jobs": profile_ok,
        "test": bool(st.get("setup_test_done")) or bool(state.own_launch_agent_plists()),
    }


def steps(open_key=None):
    """(rows, current): each row {key, number, title, status done|now|later, open}.
    `current` is the first step not done (None when all are). Only one step is open:
    `open_key` when it is the current or a finished step, else the current one."""
    done = done_steps()
    current = next((key for key in STEP_KEYS if not done[key]), None)
    if open_key not in STEP_KEYS or not (done[open_key] or open_key == current):
        open_key = current
    rows = []
    for number, (key, title) in enumerate(STEPS, 1):
        status = "done" if done[key] else ("now" if key == current else "later")
        rows.append({"key": key, "number": number, "title": title, "status": status,
                     "open": key == open_key})
    return rows, current


# ------------------------------------------------------------------ the AI's suggestion

def _line(value, cap=200):
    """One clean line of text, or "" for anything that is not text or a number."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    text = re.sub(r"[\x00-\x1f\x7f\u2028\u2029]+", " ", str(value))
    return re.sub(r"\s+", " ", text).strip()[:cap]


def _records(value, keys, cap=30):
    if not isinstance(value, list):
        return []
    rows = [{k: _line(item.get(k), 500) for k in keys} for item in value if isinstance(item, dict)]
    return [row for row in rows if any(row.values())][:cap]


def _strings(value, cap=60):
    if not isinstance(value, list):
        return []
    return [text for text in (_line(v) for v in value) if text][:cap]


def parse_suggestion(reply):
    """The setup_suggest reply (JSON, or YAML) -> {facts, roles, role_brief,
    experience_levels}. Unknown keys and wrongly typed values are dropped; raises
    ValueError when there is nothing usable."""
    text = "\n".join(line for line in (reply or "").splitlines()
                     if not line.startswith("[APP_TEST]")).strip()
    raw = jobs._json_from_reply(text)
    if raw is None:
        try:
            raw = yaml.safe_load(re.sub(r"^```[A-Za-z]*\s*|\s*```$", "", text))
        except (yaml.YAMLError, ValueError, RecursionError):
            raw = None
    if not isinstance(raw, dict):
        raise ValueError("not an object")

    facts = {}
    for key in ("full_name", "email", "phone", "current_city", "country"):
        facts[key] = _line(raw.get(key))
    facts["languages"] = _records(raw.get("languages"), ("language", "level"))
    facts["education"] = _records(raw.get("education"), ("degree", "school", "years"))
    facts["certifications"] = _strings(raw.get("certifications"))
    facts["technical_stack"] = _strings(raw.get("technical_stack"))
    facts["portfolio_projects"] = _records(raw.get("portfolio_projects"), ("name", "desc"))
    experience = raw.get("experience") if isinstance(raw.get("experience"), dict) else {}
    recent = experience.get("most_recent")
    recent = recent if isinstance(recent, dict) else {}
    facts["experience"] = {
        "most_recent": {k: _line(recent.get(k), 500) for k in
                        ("company", "title", "industry", "mode", "start", "end", "highlight")},
        "prior_companies": _strings(experience.get("prior_companies")),
        "summary": _line(experience.get("summary"), 500),
    }

    roles, seen = [], set()
    for item in raw.get("roles") if isinstance(raw.get("roles"), list) else []:
        if not isinstance(item, dict):
            continue
        title = _line(item.get("title"), 80)
        words = _line(item.get("search_words"), 80)
        if not title or not words or words.lower() in seen:
            continue
        seen.add(words.lower())
        roles.append({"title": title, "search_words": words, "why": _line(item.get("why"), 240)})
    brief = raw.get("role_brief")
    brief = _line(brief, 800) if isinstance(brief, str) else ""
    if not roles and not brief:
        raise ValueError("no jobs and no brief")
    return {"facts": facts, "roles": roles[:MAX_ROLES], "role_brief": brief,
            "experience_levels": profile_io.experience_levels(raw.get("experience_levels"))}


def harvest_suggestion():
    """Resolves a finished setup_suggest job ONCE into app_state."""
    job = jobs.current_job()
    if (not job or job.get("name") != "setup_suggest" or job.get("status") == "running"
            or job.get("harvested")):
        return
    suggestion, error = None, ""
    if job.get("ok"):
        try:
            suggestion = parse_suggestion(jobs.read_log_full(job.get("log_path")))
        except ValueError:
            error = BAD_SUGGESTION
    else:
        error = job.get("harvest_error") or "Reading your CV did not finish. Try again, or type the jobs you want yourself below."
    state.update_state(setup_suggestion=suggestion, setup_suggest_error=error,
                       job=dict(job, harvested=True, ok=suggestion is not None,
                                harvest_error=error))


def harvest_answer_draft():
    """Keeps a finished answer-bank job's text while no answer bank is saved: the
    one-job slot is reused by the test run, the draft must outlive that."""
    job = jobs.current_job()
    if (not job or job.get("name") != "answer_bank" or job.get("status") != "done"
            or not job.get("ok") or state.qa_bank_exists()):
        return
    text = "\n".join(line for line in (jobs.read_log_full(job.get("log_path")) or "").splitlines()
                     if not line.startswith("[APP_TEST]")).strip()
    if text:
        state.update_state(setup_answer_draft=text + "\n")


def harvest_test_run():
    job = jobs.current_job()
    if job and job.get("name") == "test_run" and job.get("status") == "done" and job.get("ok"):
        state.update_state(setup_test_done=True)


# ------------------------------------------------------------------ the step 4 form

def _base_form(suggestion):
    """The saved profile as a flat form; empty fields filled from the CV facts."""
    existing = profile_io.load_profile()
    base = profile_io.form_from_profile(existing)
    if existing is None:
        base["posting_languages"] = ["en"]  # searches are English for now
    if suggestion:
        base = profile_io.merge_profile_draft(
            base, profile_io.form_from_cv_extract(suggestion["facts"]))
    return existing, base


def _choice_from(text):
    text = (text or "").strip().lower().replace("-", "")
    return text if text in dict(WORK_CHOICES) else ""


def _visa_from(value):
    """"May you work without a visa?" is the opposite of "do you need sponsorship"."""
    return {"yes": "no", "no": "yes"}.get(value, "")


def form_values(suggestion, posted=None):
    """What the step 4 form shows. `posted` (a failed save) wins over everything."""
    existing, base = _base_form(suggestion)
    saved = [q for q in base.get("search_queries") or [] if q.get("query")]
    brief = base.get("role_brief") or (suggestion or {}).get("role_brief", "")
    levels = base.get("experience_levels") or (suggestion or {}).get("experience_levels", [])
    values = {
        "roles": [], "own_roles": "",
        "role_brief": brief, "experience_levels": levels,
        "where": saved[0].get("location", "") if saved else base.get("country", ""),
        "work": _choice_from(base.get("remote_preference")),
        "exclude_title_keywords": base.get("exclude_title_keywords", ""),
        "full_name": base.get("full_name", ""), "email": base.get("email", ""),
        "phone": base.get("phone", ""), "current_city": base.get("current_city", ""),
        "country": base.get("country", ""), "currency": base.get("currency", ""),
        "salary": str(base.get("comp_forced_single_number") or ""),
        "visa": _visa_from(base.get("visa_sponsorship_required")),
        "years": str(base.get("screening_total_years_experience") or ""),
    }
    if posted is not None:
        for key in values:
            if key in ("roles", "experience_levels"):
                continue
            values[key] = posted.get(key) or ""
        values["roles"] = posted.getlist("role")
        values["experience_levels"] = posted.getlist("experience_levels")
    values["saved_searches"] = saved
    return values


def cv_extras(suggestion):
    """[(label, text)] — what Save also stores from the CV, shown before it does. Only
    fields the profile does not have yet."""
    if not suggestion:
        return []
    saved = profile_io.form_from_profile(profile_io.load_profile())
    draft = profile_io.form_from_cv_extract(suggestion["facts"])
    labels = (("exp_company", "Latest employer"), ("exp_title", "Latest job title"),
              ("exp_industry", "Industry"), ("exp_mode", "Work mode"), ("exp_start", "Start"),
              ("exp_end", "End"), ("exp_highlight", "Highlight"), ("prior_companies", "Earlier employers"),
              ("exp_summary", "Summary"), ("technical_stack", "Skills and tools"),
              ("languages", "Languages"), ("education", "Education"),
              ("certifications", "Certificates"), ("portfolio_projects", "Projects"))
    out = []
    for key, label in labels:
        value = draft.get(key)
        if not value or saved.get(key):
            continue
        if isinstance(value, list):
            value = "; ".join(
                ", ".join(v for v in row.values() if v) if isinstance(row, dict) else row
                for row in value)
        out.append((label, value))
    return out


_DETAIL_FIELDS = (
    "phone", "current_city", "country", "street_address", "postal_code", "linkedin",
    "nationality", "languages", "education", "exp_title", "technical_stack",
    "screening_total_years_experience", "screening_notice_period",
    "screening_earliest_start_date", "screening_has_bachelors_degree",
    "screening_has_drivers_license",
)


def empty_details():
    form = profile_io.form_from_profile(profile_io.load_profile())
    return sum(1 for key in _DETAIL_FIELDS if form.get(key) in ("", None, [], 0))


def parse_salary(text):
    """"65000", "65,000", "65.000", "65 000" -> "65000"; anything else -> None, so a
    number is never guessed from "65k" or "about 60"."""
    text = (text or "").strip()
    if re.match(r"^\d{1,3}(?:([.,' ])\d{3})(?:\1\d{3})*$", text):
        text = re.sub(r"[.,' ]", "", text)
    return text if re.match(r"^\d+$", text) and int(text) > 0 else None


def chosen_roles(posted):
    out, seen = [], set()
    own = (posted.get("own_roles") or "").split(",")
    for raw in list(posted.getlist("role")) + own:
        words = _line(raw, 80)
        if words and words.lower() not in seen:
            seen.add(words.lower())
            out.append(words)
    return out


def save_jobs(posted, suggestion, cv_pool):
    """Step 4's Save. Returns (errors, profile); with no errors profile.yaml is
    written. Searches are appended (lang en, past 24 hours); none is removed."""
    existing, form = _base_form(suggestion if posted.get("keep_cv_details") == "on" else None)
    errors = []
    get = lambda name: (posted.get(name) or "").strip()

    for name in ("full_name", "email", "phone", "current_city", "country"):
        value = _line(get(name))
        if name == "email" and form.get("email_external") == form.get("email"):
            form["email_external"] = value
        form[name] = value
    form["currency"] = _line(get("currency"), 10)

    salary = get("salary")
    if salary:
        parsed = parse_salary(salary)
        if parsed is None:
            errors.append("Type the salary as one number, for example 45000.")
        elif parsed != str(form.get("comp_forced_single_number")):
            form["comp_forced_single_number"] = parsed
            form["comp_range_or_text_field"] = ""
    else:
        form["comp_forced_single_number"] = ""

    years = get("years").replace(",", ".")
    if years and not re.match(r"^\d{1,2}(?:\.\d)?$", years):
        errors.append("Type your years of experience as a number, for example 4.")
    form["screening_total_years_experience"] = years

    visa = get("visa")
    if visa in ("yes", "no"):
        answer = _visa_from(visa)
        form["visa_sponsorship_required"] = answer
        form["screening_requires_sponsorship"] = answer
        country = form["country"]
        have = profile_io.csv_to_list(form.get("authorized_in"))
        if visa == "yes" and country and country.lower() not in [c.lower() for c in have]:
            form["authorized_in"] = profile_io.list_to_csv(have + [country])

    form["role_brief"] = get("role_brief")[:2000]
    form["experience_levels"] = posted.getlist("experience_levels")
    form["exclude_title_keywords"] = get("exclude_title_keywords")

    # Keep every saved search. form_from_profile() shows at most 6, so a longer
    # hand-edited list is re-read whole here and put back after the build.
    saved_entries = list(((existing or {}).get("job_search") or {}).get("search_queries") or [])
    saved = [q for q in form.get("search_queries") or [] if q.get("query")]
    have = {(q["query"].strip().lower(), q["location"].strip().lower()) for q in saved}
    roles = chosen_roles(posted)
    where, work = _line(get("where"), 80), get("work")
    added = []
    if len(roles) > MAX_ROLES:
        errors.append("Pick at most {} jobs.".format(MAX_ROLES))
    if roles:
        if not where:
            errors.append("Type where you want to work: a country or a city.")
        if work not in dict(WORK_CHOICES):
            errors.append("Choose remote, hybrid or on-site.")
        for words in roles:
            if (words.lower(), where.lower()) in have:
                continue
            added.append({"query": words, "location": where, "resume": "",
                          "filters": "past 24 hours + remote" if work == "remote" else "past 24 hours",
                          "extra_json": json.dumps({"lang": "en"})})
        room = profile_io.MAX_SEARCH_QUERIES - len(saved_entries)
        if len(added) > max(room, 0):
            errors.append("You already have {} searches and there is room for {} more. Pick fewer, "
                          "or remove one in Profile, About you.".format(len(saved_entries), max(room, 0)))
    elif not saved:
        errors.append("Tick a job, or add your own.")
    if work in dict(WORK_CHOICES):
        form["remote_preference"] = work
        if work != "remote" and where:
            cities = profile_io.csv_to_list(form.get("onsite_hybrid_cities"))
            if where.lower() not in [c.lower() for c in cities]:
                form["onsite_hybrid_cities"] = profile_io.list_to_csv(cities + [where])
    form["search_queries"] = saved + added

    flat = profile_io.FlatForm(form)
    if not errors:
        errors = profile_io.validate(flat)
    if errors:
        return errors, None
    profile = profile_io.build_profile(flat, existing=existing, cv_pool=cv_pool)
    if work in dict(WORK_CHOICES):
        profile["job_search"]["workplace_type"] = work
        profile["job_search"]["remote_first"] = work == "remote"
    if len(saved_entries) > profile_io.MAX_SEARCH_QUERIES:
        profile["job_search"]["search_queries"] = saved_entries
    profile_io.save_profile_yaml(profile)
    return [], profile
