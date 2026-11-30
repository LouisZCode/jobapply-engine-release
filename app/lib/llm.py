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
"""

import json
import os
import urllib.error
import urllib.request

from . import keys, state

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

# BRAIN-003 Stage 3b: legacy provider ids that now read as their current one —
# `zai_cn` is retired (`zai` is ONE key; the model id picks the Z.ai platform).
_LEGACY_IDS = {"zai_cn": "zai"}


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
    is saved or the saved option is no longer available (key removed, CLI gone…).
    The Connections page uses this to pre-check the radio and to warn when the choice
    stopped working."""
    st = state.load_state()
    # BRAIN-003 Stage 3b: a legacy saved id (`zai_cn`) reads as its current one.
    brain_id = _current_id((st.get("application_brain") or "").strip())
    if not brain_id:
        return None, None, None
    model = (st.get("application_model") or "").strip()
    for option in application_options():
        if option["id"] == brain_id and option["available"]:
            return brain_id, model or option["model"], option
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
