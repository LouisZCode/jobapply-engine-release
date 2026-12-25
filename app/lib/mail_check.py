"""The reply check's state in plain words — one source for Schedule, Home and Jobs, so no
page can say "on" while the round skips the check (MAILRUN-001, owner 2026-12-25)."""
import datetime
import json
import os

from . import actions, paths, profile_io, state as app_state

_WORDS = (("confirmation", "confirmation", "confirmations"),
          ("rejection", "rejection", "rejections"),
          ("invitation", "invitation", "invitations"),
          ("assessment", "test or task", "tests or tasks"),
          ("interview_confirmed", "interview time", "interview times"),
          ("after_interview", "interview follow-up", "interview follow-ups"),
          ("offer", "offer", "offers"),
          ("withdrawn", "withdrawn application", "withdrawn applications"))


def _last():
    """The last check as {when, text, look, failed}, or None when there was none."""
    root = paths.DATA_ROOT or paths.ENGINE_DIR
    try:
        with open(os.path.join(root, "output", "mail_check.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        at = datetime.datetime.fromisoformat(data["at"])
        kinds = [x.get("kind") for x in data.get("recent") or []]
        look = [{"from": str(x.get("from") or ""), "subject": str(x.get("subject") or "")}
                for x in data.get("flagged") or []]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    parts = ["{} {}".format(kinds.count(k), one if kinds.count(k) == 1 else many)
             for k, one, many in _WORDS if k in kinds]
    when = at.strftime("%d %b, %H:%M").lstrip("0")
    return {"when": when, "text": ", ".join(parts) or "no new replies", "look": look,
            "failed": bool(data.get("error"))}


def connected():
    """Cheap test, no process and no network: signed in with permission to sort mail, the
    reader installed, the last Gmail test not failed, and the right address connected."""
    test = app_state.load_state().get("gmail_test") or {}
    if test and not test.get("ok"):
        return False
    mine = ((profile_io.load_profile() or {}).get("identity") or {}).get("email_external")
    mine, address = str(mine or "").strip().lower(), str(test.get("address") or "").strip().lower()
    if mine and address and mine != address:
        return False
    inbox = paths.shadow("claude_applicator/inbox_reader/token_modify.json")
    python = os.path.join(paths.ENGINE_DIR, "inbox_reader", ".venv", "bin", "python")
    return os.path.isfile(inbox) and os.path.exists(python)


def summary(ready=None):
    """{state: on | off | not_set_up, last}. `ready` = the caller's own stricter Gmail test."""
    ready = connected() if ready is None else ready
    state = "not_set_up" if not ready else ("on" if actions.mail_steps_on() else "off")
    return {"state": state, "last": _last()}


def switch(on):
    actions.set_run_config_keys({"MAIL_STEPS": "on" if on else "off"})
