#!/usr/bin/env python3
"""query_plan.py -- launch plan for the scheduled wrapper (PORT-001, 2026-12-13).

Ported (re-implemented) from the original engine's commit a28fac2 (item 19, decision
D8) after TL-057 ran two `enabled: false` queries: nothing in prod-mvp read the flag.
The original is a read-only reference; this file is adapted to THIS repo:

- Language: the per-user switch here is `job_search.posting_languages` (LANG-001),
  NOT the original's ENABLE_GERMAN_QUERIES run_config knob (deliberately NOT ported).
  A query whose `lang` is not on the list is `lang-off`; an empty/unset list means
  NO language filter (the same rule job_language.py applies to posts). The list is
  read with job_language.py's own tested reader -- one reader, one rule.
- Interpreter: stdlib-only, NO PyYAML -- plain `python3` runs it (the same contract
  as job_language.py; system python3 has no PyYAML, and the original's own P5a fix
  found its PyYAML path never ran under launchd). The profile reader below is the
  original's reviewed minimal line-oriented parser (it only ever consumes
  enabled/max_pages/lang, reads only an entry's own top-level keys, and refuses any
  value it cannot read with confidence instead of guessing).

Reads `job_search.search_queries` from a profile.yaml-shaped file: an ordered list of
entries, each the existing keys (query, location, filters, resume, ...) plus three
OPTIONAL per-entry keys:
    enabled    bool, default True   -- False means the wrapper never launches this query.
    max_pages  int,  default None  -- caps how many result pages the query runs before
                                       the worker treats it as exhausted.
    lang       str,  default "en"  -- with posting_languages set, a lang not on the
                                       list is skipped at selection.

Query NUMBER = the entry's 1-based position in the list. Numbers are never reassigned:
a disabled entry keeps its number, it is just absent from --enabled-only output and
from the wrapper's launch list.

This script never reads or prints the `query` field (or any other free-text field) of
an entry -- only numbers and the flags above ever reach stdout.

Output (default): one line per entry --
    N<TAB>enabled|disabled|lang-off<TAB>max_pages-or-0<TAB>lang
--enabled-only: just the numbers (one per line) of entries the wrapper should launch.

Exit 0 on success. On any parse error: nothing on stdout, the error on stderr, exit 1
(the wrapper FAILS SAFE: it runs nothing this round -- never a fallback to running
every query; TL-057).
"""

import argparse
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

# The LANG-001 reader: one tested implementation of "posting_languages from
# profile.yaml, empty/unset = no filter". resolve_profile_path(None) resolves
# $JOBAPPLY_DATA/profile.yaml, else this script's dir (the same resolution every
# engine helper uses). A missing job_language.py is a broken engine install and
# surfaces as a plan failure (exit 1) -- fail safe.
from job_language import read_posting_languages, resolve_profile_path  # noqa: E402


class PlanError(Exception):
    """Any problem that should exit 1 with an empty stdout."""


# --------------------------------------------------------------------------------------
# profile.yaml -> list of search_queries entry dicts (only enabled/max_pages/lang matter
# to callers; the other keys are never read).
# --------------------------------------------------------------------------------------

def _read_text(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except OSError as e:
        raise PlanError(f"cannot read {path}: {e}")


def load_search_queries(profile_path):
    text = _read_text(profile_path)
    return _parse_entries(text, profile_path)


def _parse_entries(text, profile_path):
    """Minimal line-oriented parser for the documented `job_search: / search_queries:`
    block-list shape (stdlib-only; no YAML library exists on the launchd python3).

        job_search:
          search_queries:
            - query: ...
              ...
              enabled: false
              max_pages: 3
              lang: de
            - query: ...
              ...

    It locates the `search_queries:` line, then splits the indented block that follows
    into per-entry chunks on lines that start a new list item at the item's own indent
    level, and regex-reads `enabled:` / `max_pages:` / `lang:` from each entry's own
    top-level lines only. It deliberately never looks at (or captures) `query`,
    `location`, `filters`, `resume`, or any other field.
    """
    lines = text.split("\n")
    sq_indent = None
    sq_idx = None
    for i, line in enumerate(lines):
        m = re.match(r"^(\s*)search_queries:\s*(#.*)?$", line)
        if m:
            sq_idx = i
            sq_indent = len(m.group(1))
            break
    if sq_idx is None:
        raise PlanError(f"{profile_path}: 'search_queries:' key not found")

    item_indent = None
    chunks = []
    i = sq_idx + 1
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped == "" or stripped.startswith("#"):
            i += 1
            continue
        indent = len(line) - len(line.lstrip(" "))
        # The app saves the profile with PyYAML, which puts a list's dashes at the KEY's own
        # indent ("indentless"), so a dash there is an entry, not the end of the block.
        if indent < sq_indent or (indent == sq_indent and not re.match(r"-(\s|$)", stripped)):
            break
        if item_indent is None:
            if not stripped.startswith("-"):
                raise PlanError(f"{profile_path}: expected a list item under search_queries")
            item_indent = indent
        if indent == item_indent:
            if not stripped.startswith("-"):
                raise PlanError(f"{profile_path}: malformed search_queries list")
            chunks.append([line])
        elif indent > item_indent:
            if not chunks:
                raise PlanError(f"{profile_path}: malformed search_queries list")
            chunks[-1].append(line)
        else:
            raise PlanError(f"{profile_path}: bad indentation under search_queries")
        i += 1

    if not chunks:
        raise PlanError(f"{profile_path}: no entries found under search_queries")

    entries = []
    for pos, chunk in enumerate(chunks, start=1):
        entries.append(_entry_flags(chunk, pos, profile_path))
    return entries


# YAML 1.1 booleans, which a hand-edited profile can plausibly contain. The parser
# accepts exactly these (quoted or not, any case) and refuses anything else rather
# than guessing, so a typo like `enabled: flase` is a LOUD plan failure, never a
# silently re-enabled query.
_YAML_TRUE = {"true", "yes", "on", "y"}
_YAML_FALSE = {"false", "no", "off", "n"}


def _entry_flags(chunk, pos, profile_path):
    """Read enabled / max_pages / lang out of ONE entry's own top-level lines.

    Only lines at the entry's own key indent are considered, so a `query: |` block
    scalar or any other nested or quoted text that happens to contain something like
    `enabled: false` is never mistaken for the real key. A value this parser cannot
    read with confidence raises, instead of pretending the key was absent.
    """
    entry = {}
    key_indent = None
    pos_first = [True]
    for raw in chunk:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        # The first line of a chunk is the `- key: value` list item itself; its key sits
        # after the dash, so measure the key indent from there. A chunk that does not
        # start `key: value` is not a mapping-shaped entry — refuse it loudly rather
        # than silently defaulting a garbage entry into the plan.
        if raw.lstrip(" ").startswith("-"):
            dash_at = len(raw) - len(raw.lstrip(" "))
            after_dash = raw[dash_at + 1:]
            this_indent = dash_at + 1 + (len(after_dash) - len(after_dash.lstrip(" ")))
            line = after_dash.strip()
            if pos_first[0] and not re.match(r"^[A-Za-z_][A-Za-z0-9_]*\s*:", line):
                raise PlanError(
                    "{}: entry #{} is not a mapping-shaped list item".format(
                        profile_path, pos)
                )
            pos_first[0] = False
        else:
            this_indent = len(raw) - len(raw.lstrip(" "))
            line = stripped
        if key_indent is None:
            key_indent = this_indent
        if this_indent != key_indent:
            continue  # nested value, block scalar body, or a deeper mapping: not our key
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$", line)
        if not m:
            continue
        key, value = m.group(1), m.group(2).strip()
        if key not in ("enabled", "max_pages", "lang"):
            continue
        # A block scalar or an empty value means the real value lives on following
        # (deeper) lines, which this parser deliberately does not read.
        if value in ("", "|", ">", "|-", ">-"):
            raise PlanError(
                "{}: entry #{}: '{}' has no inline value the parser can read "
                "(write the value on one line)".format(profile_path, pos, key)
            )
        value = value.split(" #", 1)[0].strip()
        quoted = len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'"
        if quoted:
            if key != "lang":
                # A quoted value is a STRING in YAML, so `enabled: "false"` would not
                # act as a flag for a YAML-reading tool either. Refuse it: the answer
                # must never depend on which parser ran.
                raise PlanError(
                    "{}: entry #{}: '{}' is quoted, so YAML reads it as text; write it "
                    "unquoted".format(profile_path, pos, key)
                )
            value = value[1:-1].strip()
        if key == "enabled":
            low = value.lower()
            if low in _YAML_TRUE or low == "1":
                entry["enabled"] = True
            elif low in _YAML_FALSE or low == "0":
                entry["enabled"] = False
            else:
                raise PlanError(
                    "{}: entry #{}: 'enabled' must be a boolean (got '{}')".format(
                        profile_path, pos, value)
                )
        elif key == "max_pages":
            if not re.match(r"^-?\d+$", value):
                raise PlanError(
                    "{}: entry #{}: 'max_pages' must be a positive integer (got '{}')".format(
                        profile_path, pos, value)
                )
            entry["max_pages"] = int(value)
        else:
            if not re.match(r"^[A-Za-z-]+$", value):
                raise PlanError(
                    "{}: entry #{}: 'lang' must be a language code (got '{}')".format(
                        profile_path, pos, value)
                )
            entry["lang"] = value
    return entry


# --------------------------------------------------------------------------------------
# Plan construction
# --------------------------------------------------------------------------------------

def build_plan(entries, allowed_languages):
    """One (number, status, max_pages, lang) tuple per entry, stable numbers.

    allowed_languages: the user's job_search.posting_languages (LANG-001 rule).
    Empty/unset list = NO language filter -- no entry is lang-off, exactly the same
    rule job_language.py applies to posts. Otherwise an entry whose `lang` (default
    "en") is not on the list is `lang-off`.
    """
    allowed = {str(c).strip().lower() for c in (allowed_languages or []) if str(c).strip()}
    plan = []
    for i, entry in enumerate(entries, start=1):
        enabled_flag = entry.get("enabled", True)
        if isinstance(enabled_flag, int) and not isinstance(enabled_flag, bool) and enabled_flag in (0, 1):
            enabled_flag = bool(enabled_flag)  # the parser accepts 0/1 too; stay in step
        if not isinstance(enabled_flag, bool):
            raise PlanError(f"entry #{i}: 'enabled' must be a boolean")

        lang = entry.get("lang", "en")
        if not isinstance(lang, str) or not lang:
            raise PlanError(f"entry #{i}: 'lang' must be a non-empty string")

        max_pages = entry.get("max_pages")
        if max_pages is not None:
            if isinstance(max_pages, bool) or not isinstance(max_pages, int) or max_pages < 1:
                raise PlanError(f"entry #{i}: 'max_pages' must be a positive integer")

        if not enabled_flag:
            status = "disabled"
        elif allowed and lang.strip().lower() not in allowed:
            status = "lang-off"
        else:
            status = "enabled"

        plan.append((i, status, max_pages if max_pages is not None else 0, lang))
    return plan


def print_plan(plan):
    for n, status, max_pages, lang in plan:
        print(f"{n}\t{status}\t{max_pages}\t{lang}")


def print_enabled_only(plan):
    for n, status, _max_pages, _lang in plan:
        if status == "enabled":
            print(n)


# --------------------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(description="Print the query launch plan for run_scheduled.sh")
    parser.add_argument("--profile", default=None,
                        help="path to a profile.yaml-shaped file "
                             "(default: $JOBAPPLY_DATA/profile.yaml, else profile.yaml next to this script)")
    parser.add_argument("--enabled-only", action="store_true",
                        help="print only the query numbers to launch, one per line")
    args = parser.parse_args(argv)

    try:
        profile_path = args.profile or resolve_profile_path(None)
        entries = load_search_queries(profile_path)
        allowed = read_posting_languages(profile_path)
        plan = build_plan(entries, allowed)
    except PlanError as e:
        print(str(e), file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001 - any other failure is still a parse error to the wrapper
        print(f"query_plan.py: unexpected error: {e}", file=sys.stderr)
        return 1

    if args.enabled_only:
        print_enabled_only(plan)
    else:
        print_plan(plan)
    return 0


if __name__ == "__main__":
    sys.exit(main())
