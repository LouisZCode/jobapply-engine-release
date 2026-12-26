"""app/lib/words.py — the ONE place where engine codes become sentences a person reads
(ANY-USER-001 C7). The run card, the Almost matched page and the single-job result all
use it, so a code always reads the same way. No engine words, short sentences."""
import datetime

# skip / reason code (contract C2) -> (after a count: "12 in another city",
#                                      after "Not sent because" / on its own)
CODES = {
    "already_applied": ("you already had", "you already have this job"),
    "duplicate_posting": ("posted twice", "you already applied to the same job at this company"),
    "blocklist": ("at companies on your Don't apply to list",
                  "the company is on your Don't apply to list"),
    "cooldown": ("at companies that turned you down recently",
                 "the company turned you down after an interview not long ago"),
    "active_pipeline": ("at companies you are already talking to",
                        "you are already talking to this company"),
    "ghost": ("at companies that never answered you",
              "the company never answered your earlier applications"),
    "title_excluded": ("with a title word you excluded",
                       "the title has a word you excluded"),
    "role_mismatch": ("not the work you are looking for",
                      "it is not the kind of work you are looking for"),
    "level": ("at another experience level", "it asks for another experience level"),
    "location": ("not remote or in another city", "it is not remote or in another city"),
    "language": ("asking for another language",
                 "it asks for a language that is not on your list"),
    "no_answer": ("needed an answer you have not given",
                  "the form asked something you have not answered yet"),
    "needs_review": ("waiting for you to check an answer",
                     "the form asked something you have not checked yet"),
    "letter_review": ("waiting for you to check a letter",
                      "a cover letter is waiting for you to check"),
    "account_required": ("needed an account on another site",
                         "the site asks you to create an account or sign in"),
    "captcha": ("blocked by a human check", "the site asked to check that you are a person"),
    "unreadable": ("that could not be read", "the job page could not be read"),
    "closed": ("no longer open", "the job is no longer open"),
    "submit_failed": ("that could not be sent", "the form could not be sent"),
    "other": ("left out for another reason", "something else stood in the way"),
}

# run code (round_summary.CODES) -> one extra sentence; "" = the headline says it all.
RUN = {
    "ok": "",
    "no_match": "",
    "daily_cap": "Today's limit of applications was already reached.",
    "round_limit": "The limit for one run was reached.",
    "no_searches": "No job search is switched on. Check your profile.",
    "lock_held": "Another run was still working.",
    "signed_out": "Sign in under Connections, then press Run now.",
    "chrome_unreachable": "The browser could not be reached, so nothing was searched.",
    "chrome_failed": "Google Chrome could not be started.",
    "setup_incomplete": "The setup is not finished.",
    "search_settings": "Your job searches could not be read. Check them in your profile.",
    "search_incomplete": "A search did not finish.",
    "red_flag": "LinkedIn showed a warning or asked for a check.",
    "cleanup_failed": "An unfinished application could not be tidied up. Please check your list.",
    "ai_unreachable": "The AI could not be reached. Check Connections.",
    "ai_unavailable": "The AI stopped answering.",
    "ai_auth": "The AI did not accept your key or login. Check Connections.",
    "refresh_failed": "Your saved settings could not be updated. Open Profile and press Save.",
    "browser_test_failed": "The browser did not respond properly.",
    "browser_tool": "The browser stopped responding.",
    "click_failed": "Clicks on the page stopped working.",
    "cv_not_ready": "Your CV was not ready. Check your CVs under Profile.",
    "user_stop": "",
    "time_limit": "It reached its time limit.",
    "crashed": "It ended unexpectedly.",
    "error": "It did not finish cleanly.",
}

# apply_one.sh exit codes that say more than the reason code does.
EXIT = {
    64: "the chosen AI could not be started",
    65: "the AI could not be reached",
    66: "your saved settings could not be updated",
    67: "the browser did not respond properly",
    68: "the browser stopped responding",
    69: "the AI stopped answering",
    70: "your CV file is not ready",
    71: "the time limit was reached",
    72: "you are signed out of LinkedIn. Sign in under Connections",
    73: "there is no prepared application for this job any more",
    74: "you stopped it",
    75: "the application changed after you approved it. Check it again",
}


def count_phrase(code):
    return CODES.get(code, CODES["other"])[0]


def reason(code):
    return CODES.get(code, CODES["other"])[1]


def sentence(text):
    """First letter capital, one full stop."""
    text = (text or "").strip().rstrip(".")
    return text[:1].upper() + text[1:] + "." if text else ""


def plural(n, one, many=None):
    return "{} {}".format(n, one if n == 1 else (many or one + "s"))


def when(moment, now=None):
    """A naive local datetime as "today 05:12", "yesterday 05:12" or "3 Jan 05:12"."""
    if moment is None:
        return ""
    now = now or datetime.datetime.now()
    days = (now.date() - moment.date()).days
    clock = moment.strftime("%H:%M")
    if days == 0:
        return "today " + clock
    if days == 1:
        return "yesterday " + clock
    return "{} {} {}".format(moment.day, moment.strftime("%b"), clock)


def when_utc(text):
    """The DB's and the decisions ledger's UTC 'YYYY-MM-DD HH:MM:SS' in local words."""
    try:
        moment = datetime.datetime.strptime((text or "")[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""
    local = moment.replace(tzinfo=datetime.timezone.utc).astimezone()
    return when(local.replace(tzinfo=None))
