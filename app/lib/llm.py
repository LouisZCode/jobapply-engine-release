"""llm.py — the app's own "brains": Claude CLI or any stored provider API key.

The CV pre-fill (and later other app-side helper tasks) should run with WHATEVER
intelligence the user connected, not hard-require the Claude CLI. A brain is:

  claude   the `claude` binary, probed+connected on Connections (existing path)
  zai/codex/openrouter   an API key stored in app/keys.json (lib/keys.py)

Key-brain calls are plain OpenAI-compatible chat completions (all three providers
speak that protocol) — the key stays in this process, only ever sent to the
provider's own API. No CLI to install, no env injection, no restart needed after
saving a key (unlike engine runs, which inject env at spawn).

Model ids: per-provider, user-editable. Zai defaults to glm-5.3-flash (Luis,
2026-11-08); codex/openrouter have no safe default — the user sets one when
picking those brains.

BRAIN-001b adds the APPLICATION brain (which AI fills in the forms on engine runs):
application_options()/application_brain()/set_application_brain() below — a
separate choice from this module's helper brains, saved to app_state and pushed to
the engine as run_config WORKER/WORKER_MODEL switches. BRAIN-003: each application
option also reports `verified` — whether that intelligence answered a real call.

BRAIN-003 Stage 3b (2026-11-30): ONE Z.ai entry. The stored provider `zai` is ONE
key that may belong to either Z.ai platform — the model id picks the platform
(`zai/<model>` = Coding Plan on api.z.ai, `zai-coding-cn/<model>` = Coding Plan on
open.bigmodel.cn) — so the separate `zai_cn` provider id is retired. Legacy
`zai_cn` ids already in app_state (saved brain, saved models, probe records) read
as `zai`; a read never rewrites app_state, a save normalizes the store.

ONEAI-001 (owner, 2026-12-10; PAGES-001 3.2 rework): TWO engine pieces.

1. Claude connects EITHER by account login (the Claude CLI — today's path, the
   default) OR by API key (pi runs the Anthropic provider, model `anthropic/<model>`,
   key env ANTHROPIC_API_KEY from the user's key store; worker_lib.sh maps a stored
   `anthropic` entry to that env name). The method is saved in app_state
   (connection_methods["claude"]) via set_claude_method(); MISSING = "login" =
   today's behavior. Whichever method is picked is the only one used; the other is
   unused, not deleted (the CLI login and a stored key both survive a switch).
2. The model lists are CURATED (provider_models): a short ordered list per provider,
   recommended cheap model first, every id verified against `pi --list-models`
   (2026-12-10) or the Claude CLI's accepted names. The page renders the choices via
   provider_model_choices() (display label + stored value + recommended flag) and
   expands one choice to its real-call candidates via model_probe_candidates() —
   for Z.ai ONE bare name is ONE model on TWO platforms; the save/test probe picks
   the platform, the user never sees "international/China".
"""

import json
import os
import urllib.error
import urllib.request

from . import keys, model_list, state

DEFAULT_MODELS = {"zai": "glm-5.3-flash", "codex": None, "openrouter": None}
# SINGLE SOURCE OF TRUTH for "which model does this provider run": the Profile brain
# picker pre-fills from here, cv_extract uses model_for(), and the engine's WORKER port
# (run_config WORKER_MODEL) must default from this same table — Luis, 2026-11-08:
# pre-fill and launch must always name the SAME model per provider. These models are
# confirmed strong enough for PDF→profile extraction (glm-5.3-flash proved it live).

# BRAIN-001b: the AI that fills in APPLICATIONS (engine runs), keyed by the option id.
# claude runs through the Claude CLI; every other id runs through pi, whose model string
# is provider/model and goes to `pi --model` verbatim. The saved per-id models live in
# app_state (application_models), the active choice in application_brain/application_model.
APPLICATION_MODELS = {
    "claude": "claude-haiku-5-5",
    "zai": "zai/glm-5.3-flash",
    "openrouter": "openrouter/z-ai/glm-5.3-flash",
    "codex": "openai/gpt-5.4-mini",
}
# Which harness an option runs through — every id not listed here runs through pi.
HARNESS = {"claude": "claude"}

# ONEAI-001 (2026-12-10): Claude by API key runs through pi with the Anthropic
# provider — its stored ids carry the anthropic/ platform prefix and its default
# (recommended) model. The LOGIN method's ids are the Claude CLI's own names
# (APPLICATION_MODELS["claude"]).
CLAUDE_API_KEY_PREFIX = "anthropic/"
CLAUDE_API_KEY_DEFAULT_MODEL = "anthropic/claude-haiku-5-5"

# ONEAI-001 (2026-12-10): the Claude connection METHODS. "login" = the Claude CLI's
# own account login (today's path; also the default when nothing is saved),
# "api_key" = pi with the stored Anthropic key. Exactly the picked one is used.
CLAUDE_METHODS = ("login", "api_key")

# ONEAI-001 / PAGES-001 3.2 (owner, 2026-12-10): the CURATED per-provider model
# lists — (bare model name, display label), RECOMMENDED (cheap) FIRST, each name
# verified present in `pi --list-models <provider>` on 2026-12-10 (pi 1.7.x:
# zai glm-5.3-flash/glm-5.3/glm-5.4, anthropic claude-haiku-5-5/claude-sonnet-5-5/
# claude-opus-5-5, openai gpt-5.4-mini/gpt-5.5/gpt-5.3-codex) — or, for Claude by
# login, in the Claude CLI's accepted names. Z.ai names are stored WITHOUT the
# platform prefix: the platform is picked automatically by the save/test probe
# (model_probe_candidates), so the user never sees "international/China". The stored
# (run) id adds the provider platform prefix: zai/<name> or zai-coding-cn/<name>,
# openai/<name> for codex, anthropic/<name> for Claude by API key; Claude by login
# stores the CLI name as-is. OpenRouter has NO fixed list (one key, many models) —
# the page renders a free-text field there.
# MODELS-001 (2026-12-22): the names live in lib/models.json (our picks) and the list on the
# page comes from lib/model_list.py — what the provider offers now, our picks first. This
# constant is the shipped picks: the order and labels when nothing was fetched yet.
PROVIDER_MODELS = {pid: tuple((p["id"], p["label"]) for p in model_list.BUNDLED["picks"][pid])
                   for pid in model_list.PROVIDERS}
PROVIDER_MODELS["openrouter"] = ()

# BRAIN-003 Stage 3b: legacy provider ids that now read as their current one —
# `zai_cn` is retired (`zai` is ONE key; the model id picks the Z.ai platform).
_LEGACY_IDS = {"zai_cn": "zai"}

# PAGES-001 step 3 (owner answer 3, 2026-12-10): the model is chosen on Connections,
# provider FIRST then model — so this is the provider order the Intelligence card
# lists (Z.ai, Claude, Codex (OpenAI), OpenRouter) and the set of ids it accepts in
# ?provider=. ONEAI-001: the choice made here is THE one AI for every part.
PROVIDER_ORDER = ("zai", "claude", "codex", "openrouter")

# The two model ids a Z.ai Coding-Plan key may answer on, in probe order — ONE key,
# the id picks the platform (zai/ = international api.z.ai, zai-coding-cn/ = China
# open.bigmodel.cn). ZAI_PLATFORM_MODELS[0] must equal APPLICATION_MODELS["zai"]
# (the default everywhere else comes from APPLICATION_MODELS).
ZAI_PLATFORM_MODELS = ["zai/glm-5.3-flash", "zai-coding-cn/glm-5.3-flash"]


def provider_models(provider):
    """The model CHOICE VALUES for a provider — a SHORT ordered list, recommended
    (cheap) first (ONEAI-001 / PAGES-001 answer 3: the model is chosen on the
    Intelligence card, nowhere else). Every id is verified against `pi --list-models`
    (2026-12-10) or the Claude CLI's accepted names. zai returns the bare GLM names
    (NO platform prefix — the platform is picked by the save/test probe, the user
    never sees it); claude follows the connection method (login: the Claude CLI
    names; api_key: pi ids with the anthropic/ prefix); codex the openai/-prefixed
    pi ids. An EMPTY list (OpenRouter: one key, many models — there is no fixed
    list to know) means the page renders a free-text model field with an example
    placeholder instead. The saved model for a provider (a probe-verified stored
    id, e.g. zai-coding-cn/glm-5.4) may carry a platform prefix — the page matches
    choices by bare name via saved_model_choice()."""
    pid = _current_id(provider)
    return [_choice_value(pid, row["id"]) for row in _model_rows(pid)]


def _choice_value(pid, name):
    if pid == "claude":
        return CLAUDE_API_KEY_PREFIX + name if claude_method() == "api_key" else name
    return "openai/" + name if pid == "codex" else name


def _model_rows(pid):
    """model_list.choices with the user's saved model always among them. A saved Claude id
    of the OTHER connection method does not count (its shape does not fit)."""
    if pid not in model_list.PROVIDERS:
        return []
    saved = (_legacy_mapped(state.load_state().get("application_models") or {})).get(pid) or ""
    saved = str(saved).strip()
    if pid == "claude" and saved and not _claude_model_fits_method(saved, claude_method()):
        saved = ""
    return model_list.choices(pid, _bare_model_name(pid, saved))


# The platform prefixes a provider's STORED ids may carry (the run ids — pi and the
# engine need the platform; the display and the choice matching strip it).
_PROVIDER_MODEL_PREFIXES = {
    "zai": ("zai/", "zai-coding-cn/"),
    "claude": (CLAUDE_API_KEY_PREFIX,),
    "codex": ("openai/",),
}


def _bare_model_name(pid, model_id):
    """A stored model id without its platform prefix ('zai-coding-cn/glm-5.4' ->
    'glm-5.4'); a value with no known prefix passes through unchanged."""
    model_id = (model_id or "").strip()
    for prefix in _PROVIDER_MODEL_PREFIXES.get(pid, ()):
        if model_id.startswith(prefix):
            return model_id[len(prefix):]
    return model_id


def provider_model_choices(provider):
    """[{value, label, recommended}] — the Intelligence card's model rows (the
    (display label, stored model id) pairs the page renders): value is EXACTLY a
    provider_models() entry (the save route posts it back verbatim), label is the
    display name, recommended marks the first row (the cheap default the card
    pre-selects). OpenRouter: [] — free text."""
    pid = _current_id(provider)
    return [{"value": _choice_value(pid, row["id"]), "label": row["label"], "recommended": i == 0,
             "note": row["note"], "group": row["group"], "new": row["new"]}
            for i, row in enumerate(_model_rows(pid))]


def model_suggestion():
    """MODELS-001: what to say about the model in use — None, or model_list.suggestion plus
    provider and value (what the Switch button posts; "" = nothing to switch to)."""
    pid, model, _option = application_brain()
    found = model_list.suggestion(pid, _bare_model_name(pid, model)) if pid else None
    if not found:
        return None
    return dict(found, provider=pid, value=_choice_value(pid, found["to"]) if found["to"] else "")


def provider_recommended(provider):
    """The provider's RECOMMENDED default model value — provider_models()' first
    entry — or None when the provider has no fixed list (openrouter: free text)."""
    values = provider_models(provider)
    return values[0] if values else None


def model_probe_candidates(provider, value):
    """[(model_id, platform_label)] — the real-call candidates a save/test runs for
    one model CHOICE VALUE, in probe order; the FIRST that answers is the stored id
    (set_application_brain saves it and pushes it to run_config). Z.ai: ONE bare
    name is ONE model on TWO platforms — international (api.z.ai) first, then China
    (open.bigmodel.cn) — so the probe picks the platform and the user never sees
    it; a value that already carries a zai platform prefix is fixed (a re-test of
    an old saved id). Every other provider runs exactly the value it was given,
    with no platform label. Unknown provider or empty value: [] (never probe)."""
    pid = _current_id(provider)
    value = (value or "").strip()
    if not value or pid not in PROVIDER_ORDER:
        return []   # unknown provider: nothing to probe (fail closed)
    if pid == "zai" and not value.startswith(_PROVIDER_MODEL_PREFIXES["zai"]):
        return [("zai/" + value, "international platform"),
                ("zai-coding-cn/" + value, "China platform")]
    return [(value, "")]


def model_display(provider, stored_id):
    """The display label for a stored model id — 'GLM 5.3 Flash', 'Claude Haiku
    5.5', 'GPT-5.4 Mini' — with any platform prefix stripped (the user never sees
    'international/China'); openrouter ids and anything unknown show as themselves."""
    pid = _current_id(provider)
    stored_id = (stored_id or "").strip()
    bare = _bare_model_name(pid, stored_id)
    return model_list.label_for(pid, bare) or stored_id


def saved_model_choice(provider):
    """The saved per-provider model as a provider_models() CHOICE VALUE ("" when the
    saved id maps to none — a free-text openrouter id passes through as itself) — so
    the card can preselect the row the user picked last. Platform prefixes are
    stripped for the match (a saved zai-coding-cn/glm-5.3-flash preselects the bare
    glm-5.3-flash row); a claude id saved under the OTHER connection method maps to
    nothing (its shape does not fit, exactly like application_brain() reads it)."""
    pid = _current_id(provider)
    st = state.load_state()
    saved = (_legacy_mapped(st.get("application_models") or {})).get(pid) or ""
    saved = saved.strip()
    if not saved:
        return ""
    values = provider_models(provider)
    if saved in values:
        return saved
    if not values:
        return saved   # no fixed list (openrouter): free text passes through
    if pid == "claude":
        return ""  # a cross-method shape never matches a row
    bare = _bare_model_name(pid, saved)
    for value in values:
        if _bare_model_name(pid, value) == bare:
            return value
    return ""


def claude_method():
    """How the user connects Claude (ONEAI-001): 'login' (the Claude CLI's own
    account login — today's behavior and the default when NOTHING is saved) or
    'api_key' (pi runs the Anthropic provider with the stored ANTHROPIC_API_KEY).
    Whichever is picked is the only one used; an unknown saved value reads as
    'login' (fail closed to today's behavior)."""
    methods = state.load_state().get("connection_methods") or {}
    method = str(methods.get("claude") or "").strip()
    return method if method in CLAUDE_METHODS else "login"


def set_claude_method(method):
    """Validates and saves the Claude connection method ('login' | 'api_key') —
    app_state connection_methods["claude"]. Raises ValueError on anything else.
    Saves NOTHING else: the CLI login, the stored Anthropic key, the saved model
    choice and the verdict records are all left untouched — switching the method
    only changes which of them is USED (a saved model choice from the other method
    reads as no choice until it is re-picked and re-tested, see application_brain).
    Returns the normalized method."""
    method = (method or "").strip()
    if method not in CLAUDE_METHODS:
        raise ValueError("Claude connects by login or by API key.")
    methods = dict(state.load_state().get("connection_methods") or {})
    methods["claude"] = method
    state.update_state(connection_methods=methods)
    return method


def _claude_model_fits_method(model, method):
    """Whether a stored/proposed claude model id has the shape its connection method
    runs: api_key needs the anthropic/ prefix (a pi id), login needs a bare CLI
    name. The fail-closed check behind application_brain() and
    validate_application_brain(): a model saved under the OTHER method never runs."""
    model = (model or "").strip()
    if not model:
        return False
    if method == "api_key":
        return model.startswith(CLAUDE_API_KEY_PREFIX) and len(model) > len(CLAUDE_API_KEY_PREFIX)
    return not model.startswith(CLAUDE_API_KEY_PREFIX)


def _current_id(pid):
    """The current id for a provider id: a legacy id maps to its replacement
    (`zai_cn` -> `zai`), every other id passes through unchanged."""
    return _LEGACY_IDS.get(pid, pid)


def _legacy_mapped(store):
    """A copy of an app_state mapping (saved models / probe records) with legacy ids
    renamed to their current ones. LEGACY entries go in first and current entries
    second, so a current `zai` entry wins when the store transiently holds both.
    A read helper: nothing here rewrites app_state."""
    out = {}
    for legacy_id, current_id in _LEGACY_IDS.items():
        if legacy_id in store:
            out[current_id] = store[legacy_id]
    for pid, value in store.items():
        out[_current_id(pid)] = value
    return out


_CHAT_URLS = {
    "zai": "https://api.z.ai/api/paas/v4/chat/completions",
    "codex": "https://api.openai.com/v1/chat/completions",
    "openrouter": "https://openrouter.ai/api/v1/chat/completions",
}


def brains():
    """Ordered [{id, label, kind}] — Claude first when actually connected (not merely
    installed: the binary can exist while the user has no Claude account at all —
    Luis, 2026-11-08), then stored keys. Empty list = nothing can think."""
    out = []
    if state.load_state().get("claude_connected") and state.claude_cli_path() is not None:
        out.append({"id": "claude", "label": "Claude", "kind": "cli"})
    for pid, meta in keys.PROVIDERS.items():
        if (keys.hints().get(pid)):
            out.append({"id": pid, "label": meta["label"], "kind": "key"})
    return out


def model_for(provider, override=None):
    """Effective model id for a key-brain: explicit override > saved choice > default."""
    if override:
        return override.strip()
    saved = (state.load_state().get("llm_models") or {}).get(provider)
    return saved or DEFAULT_MODELS.get(provider)


def remember_model(provider, model):
    models = state.load_state().get("llm_models") or {}
    models[provider] = model.strip()
    state.update_state(llm_models=models)


# --- BRAIN-001b: which AI runs applications -------------------------------------------

def application_options():
    """Ordered [{id, label, harness, model, available, why_not}] — every way an
    application could currently be filled in, for the Connections page's picker:
    Claude first (needs a connected login AND the CLI), then each stored key provider
    (needs pi). Only key providers with a key hint in the store are listed. `model` is
    the saved model for that id or the default (APPLICATION_MODELS).

    BRAIN-003: each option also carries the save-time probe's verdict — `verified`
    says whether that intelligence ANSWERED a real call (claude's probe is itself a
    real call, so verified == available there; a key provider needs
    key_test_results[pid] with real_call True AND ok True — a failed real call does
    not count), plus `verified_at` (when it answered) and `verified_model` (which
    model answered); both are "" when not verified.
    """
    st = state.load_state()
    hints = keys.hints()
    # BRAIN-003 Stage 3b: legacy ids (`zai_cn`) read as their current one (`zai`) —
    # a read never rewrites app_state.
    saved = _legacy_mapped(st.get("application_models") or {})
    tests = _legacy_mapped(st.get("key_test_results") or {})  # BRAIN-003: per-provider probe records
    out = []
    for pid in APPLICATION_MODELS:
        model = saved.get(pid) or APPLICATION_MODELS[pid]
        harness = HARNESS.get(pid, "pi")
        if pid == "claude":
            # ONEAI-001 (owner, 2026-12-10): Claude connects by LOGIN (the CLI, the
            # default) or by API KEY (pi + the stored Anthropic key) — the picked
            # method is the only one used; the other stays stored but unused.
            if claude_method() == "api_key":
                model = saved.get("claude") or ""
                if not _claude_model_fits_method(model, "api_key"):
                    model = CLAUDE_API_KEY_DEFAULT_MODEL
                harness = "pi"   # the key method runs through pi, like every key provider
                available = state.pi_cli_path() is not None and bool(keys.get_key("anthropic"))
                if available:
                    why_not = ""
                elif state.pi_cli_path() is None:
                    why_not = ("pi is not installed — run "
                               "`curl -fsSL https://pi.dev/install.sh | sh` once.")
                else:
                    why_not = "Add your Anthropic API key first."
                # verified = the save-time probe of THIS method (recorded under the
                # provider id like every key provider), not the login probe.
                record = tests.get("claude") or {}
                verified = bool(record.get("real_call")) and bool(record.get("ok"))
                verified_at = str(record.get("at") or "") if verified else ""
                verified_model = str(record.get("model") or "") if verified else ""
                out.append({
                    "id": "claude",
                    "label": "Claude",
                    "harness": harness,
                    "model": model,
                    "available": available,
                    "why_not": why_not,
                    "verified": verified,
                    "verified_at": verified_at,
                    "verified_model": verified_model,
                })
                continue
            available = bool(st.get("claude_connected")) and state.claude_cli_path() is not None
            if available:
                why_not = ""
            elif not st.get("claude_connected"):
                why_not = "Connect Claude above first."
            else:
                why_not = "Claude is not installed."
            # BRAIN-003: claude's probe (`claude -p`) IS a real call, so verified is
            # available; the answer time is the probe's timestamp and the model that
            # answered is the option's own model.
            verified = available
            verified_at = (st.get("claude_probe_checked_at") or "") if verified else ""
            verified_model = model if verified else ""
            out.append({
                "id": "claude",
                "label": "Claude",
                "harness": harness,
                "model": model,
                "available": available,
                "why_not": why_not,
                "verified": verified,
                "verified_at": verified_at,
                "verified_model": verified_model,
            })
            continue
        meta = keys.PROVIDERS.get(pid) or {}
        if pid not in hints:
            continue  # only providers whose key is actually stored
        available = state.pi_cli_path() is not None
        # BRAIN-003: verified = the save-time probe both ran (real_call) and
        # succeeded (ok) — a failed real call does not make "answered" true.
        record = tests.get(pid) or {}
        verified = bool(record.get("real_call")) and bool(record.get("ok"))
        verified_at = str(record.get("at") or "") if verified else ""
        verified_model = str(record.get("model") or "") if verified else ""
        out.append({
            "id": pid,
            "label": meta.get("label") or pid,
            "harness": harness,
            "model": model,
            "available": available,
            "why_not": "" if available else
                       "pi is not installed — run `curl -fsSL https://pi.dev/install.sh | sh` once.",
            "verified": verified,
            "verified_at": verified_at,
            "verified_model": verified_model,
        })
    return out


def application_brain():
    """(id, model, option) for the saved choice — or (None, None, None) when nothing
    is saved, the saved option is no longer available (key removed, CLI gone…), or
    the saved claude model was saved under the OTHER connection method (ONEAI-001:
    its shape does not fit — an anthropic/ id under login, a bare CLI name under
    api_key). The Connections page uses this to pre-check the radio and to warn when
    the choice stopped working."""
    st = state.load_state()
    # BRAIN-003 Stage 3b: a legacy saved id (`zai_cn`) reads as its current one.
    brain_id = _current_id((st.get("application_brain") or "").strip())
    if not brain_id:
        return None, None, None
    model = (st.get("application_model") or "").strip()
    for option in application_options():
        if option["id"] == brain_id and option["available"]:
            model = model or option["model"]
            if brain_id == "claude" and not _claude_model_fits_method(model, claude_method()):
                # saved under the other method — reads as no choice (fail closed,
                # nothing is rewritten; the user re-picks and re-tests)
                return None, None, None
            return brain_id, model, option
    return None, None, None


def validate_application_brain(brain_id, model):
    """BRAIN-003 Stage 3b: the validation half of set_application_brain — checks the
    choice (unknown option, unavailable option, empty model, spaces in model, too
    long) with the SAME ValueError messages and returns the validated option,
    saving NOTHING. The save route runs validate -> probe -> set (the probe half is
    the dashboard CM's), so a save only happens for a choice that already passed
    this exact check.
    """
    brain_id = (brain_id or "").strip()
    model = (model or "").strip()
    option = next((o for o in application_options() if o["id"] == brain_id), None)
    if option is None:
        # BRAIN-001c: names the options so the message tells the user what to do.
        # BRAIN-003: no "press Save" — the Applications card saves on change (A6).
        raise ValueError("Pick an AI above first (Z.ai, OpenRouter, OpenAI or Claude).")
    if not option["available"]:
        raise ValueError("{} isn't available right now — {}".format(option["label"], option["why_not"]))
    if not model:
        raise ValueError("The model can't be empty.")
    if " " in model:
        raise ValueError("The model can't contain spaces — it's one id, like zai/glm-5.3-flash.")
    if len(model) > 80:
        raise ValueError("The model is too long (80 characters at most).")
    # ONEAI-001: the model must fit the Claude connection method that will run it —
    # api_key runs pi ids (anthropic/<model>), login runs the CLI's own names.
    if brain_id == "claude":
        method = claude_method()
        if not _claude_model_fits_method(model, method):
            if method == "api_key":
                raise ValueError(
                    "Claude is connected by API key — pick a model like {}.".format(
                        CLAUDE_API_KEY_DEFAULT_MODEL))
            raise ValueError(
                "Claude is connected by login — pick a Claude model like {}.".format(
                    APPLICATION_MODELS["claude"]))
    return option


def set_application_brain(brain_id, model):
    """Validates and saves the application AI, then writes the engine's switches
    (run_config WORKER/WORKER_MODEL — read fresh by every run). Raises ValueError with
    a short message on a bad choice; returns the validated option. The validation is
    validate_application_brain() (BRAIN-003 Stage 3b); actions is imported here, not
    at the top, to stay out of any import cycle.
    """
    option = validate_application_brain(brain_id, model)
    brain_id = option["id"]
    model = (model or "").strip()

    models = dict(state.load_state().get("application_models") or {})
    models[brain_id] = model
    for legacy_id in _LEGACY_IDS:
        # BRAIN-003 Stage 3b: ONE Z.ai entry — a save drops a legacy `zai_cn` key
        # (reads already map it; the store itself normalizes on the next save).
        models.pop(legacy_id, None)
    state.update_state(
        application_brain=brain_id,
        application_model=model,
        application_models=models,
    )
    from . import actions
    actions.set_run_config_keys({"WORKER": option["harness"], "WORKER_MODEL": model})
    return option


def chat(provider, system, user, model, timeout=120):
    """{ok, text|message} — one OpenAI-compatible completion with the stored key."""
    url = _CHAT_URLS.get(provider)
    # the real key only exists in the store — hints are sanitized on purpose
    key = keys.get_key(provider)
    if not url or not key:
        return {"ok": False, "message": "No key stored for {}.".format(provider)}
    if not model:
        return {"ok": False, "message": "Set a model id for {} first.".format(provider)}
    body = json.dumps({
        "model": model,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Authorization": "Bearer " + key,
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
        text = (data.get("choices") or [{}])[0].get("message", {}).get("content", "")
        if not text.strip():
            return {"ok": False, "message": "{} returned an empty answer.".format(provider)}
        return {"ok": True, "text": text}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "message": "{} rejected the call (HTTP {}).".format(provider, exc.code)}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"ok": False, "message": "{} could not be reached — {}.".format(provider, exc)}
