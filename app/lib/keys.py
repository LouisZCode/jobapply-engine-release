"""app/lib/keys.py — Intelligence API-key store (Z.ai / OpenRouter / Codex).

Storage: one gitignored JSON file, app/keys.json, chmod 600 — the same
file-based-secret pattern the engine already uses for Gmail OAuth tokens
(inbox_reader/token.json). The UI (Connections page) and the tower (env injection
at spawn) both read THIS file; the tower's Electron safeStorage copy is only a
legacy fallback for keys added before this store existed.

Laws: key material is written once here and read for env injection or hint
rendering — never rendered back to a page, never logged, never committed.
Hints are provider + last-4 + length, nothing more.

BRAIN-003 Stage 3b (2026-11-30): ONE Z.ai entry, ONE connection at a time. `zai` is
ONE key that may belong to either Z.ai platform — the MODEL ID picks the platform
when the key is used (`zai/<model>` = Coding Plan on api.z.ai,
`zai-coding-cn/<model>` = Coding Plan on open.bigmodel.cn) — so the separate
`zai_cn` provider id is retired: PROVIDERS no longer lists it, a legacy `zai_cn`
entry reads as `zai` (a read never rewrites the file; every writer starts from
_load()/snapshot(), so the next save writes normalized data), and a stored zai key
exports under BOTH env names. save_key replaces the whole store with the new
provider's entry; snapshot()/restore() move the whole store so a failed save brings
the previous connection back; disconnect_all() empties it. The connection test
tries the key on BOTH Z.ai platforms' /models and keeps the one that answers.
"""
import datetime
import json
import os

from . import paths

# BRAIN-003 Stage 3b: ONE Z.ai entry — `zai` is ONE Coding-Plan key tried on BOTH
# platforms (the model id picks the platform at run time), so `zai_cn` is gone. A
# stored zai key exports under BOTH env names (the engine's worker library reads
# either), and the api.z.ai base URL stays the base_env/base_url pair (the chat
# route for `zai/<model>` runs international; `zai-coding-cn/<model>` carries its
# own endpoint in the engine).
PROVIDERS = {
    "zai": {
        "label": "Z.ai (GLM)",
        "env": ["ZAI_API_KEY", "ZAI_CODING_CN_API_KEY"],
        "base_env": "ZAI_BASE_URL",
        "base_url": "https://api.z.ai/api/paas/v4",
        "blurb": "Your Z.ai key. JobApply tries it as a Coding-Plan key on both Z.ai platforms and keeps the one that answers.",
    },
    "openrouter": {
        "label": "OpenRouter",
        "env": "OPENROUTER_API_KEY",
        "base_env": None,
        "base_url": None,
        "blurb": "Add your OpenRouter key — one key, many models; a pay-per-token GLM key runs here.",
    },
    "codex": {
        "label": "Codex / OpenAI",
        "env": "OPENAI_API_KEY",
        "base_env": None,
        "base_url": None,
        "blurb": "Add your OpenAI key — for Codex/OpenAI models.",
    },
    # ONEAI-001 step 2: Claude by API key — pi runs the Anthropic provider with this
    # key as ANTHROPIC_API_KEY (worker_lib.sh's mapping; the deciding check is still
    # the real probe `actions.probe_intelligence("pi", "anthropic/<model>")`). The
    # provider id is "anthropic" — the page's Claude card posts this id when the
    # user picks the API-key way to connect.
    "anthropic": {
        "label": "Claude (API key)",
        "env": "ANTHROPIC_API_KEY",
        "base_env": None,
        "base_url": None,
        "blurb": "Your Anthropic API key — runs Claude models through pi.",
    },
}

# Where a user gets a key, and what to do there (the Intelligence card, ANY-USER-001).
KEY_HELP = {
    "zai": ("https://z.ai/manage-apikey/apikey-list", "sign up, choose a Coding Plan, create a key and paste it here"),
    "openrouter": ("https://openrouter.ai/settings/keys", "sign up, add a little credit, create a key and paste it here"),
    "codex": ("https://platform.openai.com/api-keys", "sign up, add a little credit, create a key and paste it here"),
    "anthropic": ("https://console.anthropic.com/settings/keys", "sign up, add a little credit, create a key and paste it here"),
}

# MULTI-001: under a per-user data root the key store lives at $DATA_ROOT/app/keys.json
# (default unchanged: app/keys.json next to the server). _save() makedirs the parent.
_KEYS_DIR = os.path.join(paths.DATA_ROOT, "app") if paths.DATA_ROOT else paths.APP_DIR
KEYS_FILE = os.path.join(
    _KEYS_DIR,
    "keys.test.json" if os.environ.get("APP_TEST") == "1" else "keys.json",
)
# APP_TEST=1 writes keys.test.json instead — automated curl walkthroughs must NEVER
# clobber a real saved key (that exact mistake deleted Luis's key on 2026-11-08).


def get_key(provider):
    """The stored key for a provider, or "" — used by llm.py's chat() (in-process,
    never rendered). Not for templates: hints() is the render-safe view."""
    return (_load().get(provider) or {}).get("key") or ""


def snapshot():
    """BRAIN-003 Stage 3b: the whole NORMALIZED store as a fresh dict — taken before a
    save so a failed one can put the previous connection back (restore). A read:
    nothing here rewrites the file."""
    return dict(_load())


def restore(data):
    """Put a whole snapshot back — the connection that was there before a failed save
    comes back (the whole store, not one provider). Same atomic-write path as save."""
    _save(dict(data or {}))


def disconnect_all():
    """BRAIN-003 Stage 3b: empty the store — one connection at a time means a new
    connection (Claude or a key) drops every stored key."""
    _save({})


# --- "quickly test it": one cheap authenticated GET per provider -----------------
# GET {base}/models (OpenAI-compatible) or the provider's key-introspection endpoint.
# BRAIN-003: since then a 200 only says "the key authenticates" (the clear "rejected
# the key (unauthorized)" message) — it no longer decides alone. The REAL call
# (actions.probe_intelligence, run by the /connections/keys/save route) decides
# whether the provider answers on the path a run actually takes — a key that passes
# this GET but fails the probe is never stored. The key only ever goes to the
# provider's own API; never logged, never in a hint.

_CHECK_URLS = {
    # BRAIN-003 Stage 3b: BOTH Z.ai platforms' /models — the first that answers 200
    # names its platform in the ok message ("China" = open.bigmodel.cn,
    # "international" = api.z.ai).
    "zai": [
        "https://api.z.ai/api/paas/v4/models",
        "https://open.bigmodel.cn/api/paas/v4/models",
    ],
    "codex": "https://api.openai.com/v1/models",
    "openrouter": "https://openrouter.ai/api/v1/key",
    # Anthropic's own API — NOT OpenAI-compatible: it authenticates with
    # `x-api-key` + an `anthropic-version` header instead of a Bearer token
    # (special-cased in test_key below).
    "anthropic": "https://api.anthropic.com/v1/models",
}


def test_key(provider, timeout=15):
    """{ok, message} — validates the STORED key (test what's saved). Blocking
    urllib; the route runs it in a threadpool. BRAIN-003: this cheap GET only says
    whether the key AUTHENTICATES (the clear "rejected the key (unauthorized)"
    message) — it no longer decides alone: the real call (actions.probe_intelligence,
    run by the /connections/keys/save route) decides. BRAIN-003 Stage 3b: for zai the
    key is tried on BOTH platforms' /models and the first that answers 200 names its
    platform in the message; under APP_TEST the whole thing is a labeled stub."""
    import urllib.error
    import urllib.request

    meta = PROVIDERS.get(provider)
    label = (meta or {}).get("label", "")
    # BRAIN-003 Stage 3b, law 3: everything that leaves the repo is stubbed under
    # APP_TEST — an automated walkthrough must never call a provider from here.
    if os.environ.get("APP_TEST") == "1":
        return {"ok": True, "message": "{} accepted the key — APP_TEST stub (nothing was called).".format(label)}
    key = (_load().get(provider) or {}).get("key") or ""
    urls = _CHECK_URLS.get(provider)
    if not meta or not key or not urls:
        return {"ok": False, "message": "Save the key first, then test it."}
    urls = urls if isinstance(urls, list) else [urls]
    unauthorized = None  # the first 401/403 — the clear "rejected" wording wins
    last_error = None    # the last non-200 failure, for the unreachable wording
    for url in urls:
        headers = {"Authorization": "Bearer " + key}
        if provider == "anthropic":
            headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read(8192)
            n = -1
            try:
                n = len(json.loads(body).get("data", []))
            except Exception:
                pass
            detail = " — {} models visible".format(n) if n >= 0 else ""
            if provider == "zai":
                platform = "China" if "open.bigmodel.cn" in url else "international"
                return {"ok": True,
                        "message": "{} accepted the key{} ({} platform).".format(meta["label"], detail, platform)}
            return {"ok": True, "message": "{} accepted the key{}.".format(meta["label"], detail)}
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code in (401, 403) and unauthorized is None:
                unauthorized = exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last_error = exc
    if unauthorized is not None:
        reason = {401: "rejected the key (unauthorized)", 403: "rejected the key (forbidden)"}.get(
            unauthorized.code, "failed (HTTP {})".format(unauthorized.code))
        return {"ok": False, "message": "{} {}.".format(meta["label"], reason)}
    return {"ok": False, "message": "{} could not be reached — {}.".format(meta["label"], last_error)}


def _load():
    try:
        with open(KEYS_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    # BRAIN-003 Stage 3b: a legacy `zai_cn` entry reads as `zai` (ONE Z.ai entry);
    # when both exist `zai` wins and `zai_cn` is dropped. A READ never rewrites the
    # file — every writer below starts from _load()/snapshot(), so the next save
    # writes normalized data on its own.
    legacy = data.pop("zai_cn", None)
    if legacy and "zai" not in data:
        data["zai"] = legacy
    return data


def _save(data):
    os.makedirs(os.path.dirname(KEYS_FILE), exist_ok=True)
    tmp = KEYS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, KEYS_FILE)  # atomic — a reader never sees half a file


def save_key(provider, value):
    """Returns (ok, message_or_hint). Validates shape; stores; returns a HINT.
    BRAIN-003 Stage 3b: ONE connection at a time — the write replaces the WHOLE store
    with this provider's entry (the other providers are disconnected by it); on a
    write failure the previous store is put back before the error re-raises."""
    meta = PROVIDERS.get(provider)
    value = str(value or "").strip()
    if not meta:
        return False, "Unknown provider."
    if len(value) < 12:
        return False, "That doesn't look like an API key (too short)."
    before = _load()
    data = {
        provider: {
            "key": value,
            # keep the ORIGINAL added_at when replacing — it's when the user first set
            # this provider up, not when the stored value last changed.
            "added_at": (before.get(provider) or {}).get("added_at")
            or datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
    }
    try:
        _save(data)
    except OSError:
        _save(before)  # the snapshot survives — then let the caller see the failure
        raise
    return True, {"last4": value[-4:], "length": len(value)}


def remove_key(provider):
    if provider not in PROVIDERS:
        return False
    data = _load()
    had = provider in data
    data.pop(provider, None)
    _save(data)
    return had


def hints():
    """{provider: {last4, length, added_at}} for the Connections page — no material."""
    data = _load()
    out = {}
    for provider, entry in data.items():
        key = entry.get("key") or ""
        if provider in PROVIDERS and key:
            out[provider] = {
                "last4": key[-4:],
                "length": len(key),
                "added_at": entry.get("added_at", ""),
            }
    return out


def env_map():
    """{ENV_NAME: value[, BASE_ENV: url]} for spawn-time injection (tower). The only
    other reader of key material besides save/hints. BRAIN-003 Stage 3b: ONE entry per
    env NAME in meta["env"] — a stored zai key exports under BOTH names (ZAI_API_KEY
    and ZAI_CODING_CN_API_KEY; the engine's worker library reads either)."""
    env = {}
    for provider, entry in _load().items():
        meta = PROVIDERS.get(provider)
        key = (entry or {}).get("key") or ""
        if meta and key:
            names = meta["env"] if isinstance(meta["env"], list) else [meta["env"]]
            for name in names:
                env[name] = key
            if meta["base_env"] and meta["base_url"]:
                env[meta["base_env"]] = meta["base_url"]
    return env
