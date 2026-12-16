#!/usr/bin/env python3
"""prepare_uploads.py -- CVUPLOAD-001: put the user's CV where the browser tool may read it.

The job AI uploads the CV with the Playwright MCP tool `browser_file_upload`, and that tool
(@playwright/mcp 0.0.80) only reads files inside its allowed folders: the --output-dir the
wrappers pass (<JOBAPPLY_DATA>/output) and the server's working folder (the engine's
claude_applicator/). The CV itself lives at <JOBAPPLY_DATA>/data/<file>.pdf -- outside both.
Widening the tool to the whole data root is NOT an option (it holds keys and the profile).

So, before any worker starts, the wrappers (run_scheduled.sh, apply_one.sh) run this script:

  1. It reads <JOBAPPLY_DATA>/profile.yaml WITHOUT a YAML library (stdlib only, python 3.9;
     the same line-oriented approach as query_plan.py / job_language.py) and collects every
     distinct CV file the profile names: `resume_file`, every
     `job_search.search_queries[].resume` and every `job_search.cv_by_title[].resume`
     (all written relative to the data root, e.g. `data/Ana_Example_AI_2026.pdf`).
  2. It copies each into <JOBAPPLY_DATA>/output/uploads/ under its exact file name (the file
     is replaced only when its content differs) and removes everything else in that folder,
     so a CV the profile no longer names can never be picked from there.
  3. It refuses any path that leaves the data root (`..`, an absolute path elsewhere, a
     symlink out) and any source inside the uploads folder itself.

Output: ONE plain line on success -- `[uploads] 1 CV ready in output/uploads` -- exit 0.
Any problem prints one plain `[uploads] STOPPED: ...` line per problem and exits non-zero
(1 = the profile's CV settings cannot be used, 2 = JOBAPPLY_DATA is unset / not a folder /
profile unreadable); the wrapper then ends the round BEFORE any worker with exit code 70.
JOBAPPLY_DATA unset is refused -- there is no fallback to the engine folder.
"""
import filecmp
import json
import os
import re
import shutil
import sys

UPLOADS_REL = os.path.join("output", "uploads")


class Stop(Exception):
    """A problem that ends the step with one plain line (and a non-zero exit)."""

    def __init__(self, message, rc=1):
        Exception.__init__(self, message)
        self.message = message
        self.rc = rc


# --------------------------------------------------------------------------------------
# profile.yaml -> [(setting label, raw path)]   (no YAML library)
# --------------------------------------------------------------------------------------

_BAD_START = ("|", ">", "&", "*", "!", "[", "{", "%", "@", "`")


def _scalar(raw, flow=False):
    """One YAML scalar value -> str, or None for empty/null. Quoted strings (double with
    backslash escapes, single with '' escape) and bare ones (trailing ` # comment` cut; in
    a flow mapping also cut at `,` / `}`). Anything it cannot read with confidence raises
    ValueError -- never a guess."""
    s = raw.strip()
    if not s or s.startswith("#"):
        return None
    if s[0] == '"':
        i = 1
        while i < len(s):
            if s[i] == "\\":
                i += 2
                continue
            if s[i] == '"':
                break
            i += 1
        else:
            raise ValueError("unterminated quote")
        body = s[:i + 1]
        try:
            return json.loads(body)
        except ValueError:
            return body[1:-1]
    if s[0] == "'":
        i = 1
        while i < len(s):
            if s[i] == "'":
                if s[i + 1:i + 2] == "'":
                    i += 2
                    continue
                break
            i += 1
        else:
            raise ValueError("unterminated quote")
        return s[1:i].replace("''", "'")
    if s[0] in _BAD_START:
        raise ValueError("unsupported value")
    s = re.sub(r"\s+#.*$", "", s)
    if flow:
        s = re.split(r"[,}]", s, 1)[0]
    s = s.strip()
    if s in ("", "~") or s.lower() == "null":
        return None
    return s


def _is_skip(line):
    t = line.strip()
    return t == "" or t.startswith("#")


def _indent(line):
    return len(line) - len(line.lstrip(" "))


def _block(lines, idx, dash_same=False):
    """The lines indented deeper than lines[idx] (blank/comment lines skipped). With
    dash_same, list items written at the key's own indent (`key:` / `- item`, how a
    PyYAML dump writes them) belong to the block too."""
    base = _indent(lines[idx])
    out = []
    for line in lines[idx + 1:]:
        if _is_skip(line):
            continue
        ind = _indent(line)
        if ind < base or (ind == base and not (dash_same and line.lstrip().startswith("-"))):
            break
        out.append(line)
    return out


def _find_key(lines, key, lo=0, hi=None):
    hi = len(lines) if hi is None else hi
    pat = re.compile(r"^(\s*)" + re.escape(key) + r":\s*(.*)$")
    for i in range(lo, hi):
        if _is_skip(lines[i]):
            continue
        m = pat.match(lines[i])
        if m:
            return i, m.group(2)
    return None, None


def _list_refs(lines, key, label, block_start, block_end):
    """[(label, raw)] for the `resume:` of every entry of the list under `key:`."""
    idx, inline = _find_key(lines, key, block_start, block_end)
    if idx is None:
        return []
    inline = re.sub(r"\s+#.*$", "", inline).strip()
    if inline and inline not in ("[]", "null", "~"):
        raise Stop("[uploads] STOPPED: cannot read the {} list in your profile — write it as a "
                   "plain list, one entry per line — then run again".format(key), 2)
    body = _block(lines, idx, dash_same=True)
    if not body:
        return []
    item_indent = _indent(body[0])
    items = []
    for line in body:
        if _indent(line) == item_indent and line.lstrip().startswith("-"):
            items.append([line])
        elif items:
            items[-1].append(line)
    refs = []
    for n, item in enumerate(items, 1):
        first = item[0]
        after = first.lstrip()[1:]
        key_indent = item_indent + 1 + (len(after) - len(after.lstrip(" ")))
        raw = None
        found = False
        text = after.strip()
        if text.startswith("{"):
            m = re.search(r"[{,]\s*resume\s*:\s*(.*)$", text)
            if m:
                found, raw = True, m.group(1)
                try:
                    raw = _scalar(raw, flow=True)
                except ValueError:
                    raise Stop("[uploads] STOPPED: cannot read the resume of {} #{} in your "
                               "profile — write it as a plain quoted path — then run again"
                               .format(label, n), 2)
        else:
            cands = [after.strip()] + [l.strip() for l in item[1:] if _indent(l) == key_indent]
            for c in cands:
                m = re.match(r"^resume\s*:\s*(.*)$", c)
                if m:
                    found = True
                    try:
                        raw = _scalar(m.group(1))
                    except ValueError:
                        raise Stop("[uploads] STOPPED: cannot read the resume of {} #{} in "
                                   "your profile — write it as a plain quoted path — then "
                                   "run again".format(label, n), 2)
                    break
        if found and raw:
            refs.append(("{} #{} resume".format(label, n), raw))
    return refs


def read_cv_refs(profile_path):
    """[(label, raw path)] for every CV the profile names, in profile order (the three
    places: resume_file, search_queries[].resume, cv_by_title[].resume)."""
    try:
        with open(profile_path, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError as e:
        raise Stop("[uploads] STOPPED: cannot read your profile ({}) — nothing was prepared"
                   .format(e.strerror or e.__class__.__name__), 2)
    lines = text.split("\n")
    refs = []
    for line in lines:
        m = re.match(r"^resume_file\s*:\s*(.*)$", line)
        if m:
            try:
                raw = _scalar(m.group(1))
            except ValueError:
                raise Stop("[uploads] STOPPED: cannot read resume_file in your profile — "
                           "write it as a plain quoted path — then run again", 2)
            if raw:
                refs.append(("resume_file", raw))
            break
    js_idx = None
    for i, line in enumerate(lines):
        if re.match(r"^job_search\s*:\s*(#.*)?$", line):
            js_idx = i
            break
    if js_idx is not None:
        body_lines = [lines[js_idx]] + _block(lines, js_idx)
        refs += _list_refs(body_lines, "search_queries", "search", 0, len(body_lines))
        refs += _list_refs(body_lines, "cv_by_title", "cv_by_title", 0, len(body_lines))
    return refs


# --------------------------------------------------------------------------------------
# validation + copy
# --------------------------------------------------------------------------------------

def _inside(root_real, path_real):
    try:
        return os.path.commonpath([root_real, path_real]) == root_real and path_real != root_real
    except ValueError:
        return False


def _clear_dir(path):
    """Remove everything in the folder (files, links, sub-folders), never following a link."""
    try:
        names = os.listdir(path)
    except OSError:
        return
    for name in names:
        full = os.path.join(path, name)
        try:
            if os.path.isdir(full) and not os.path.islink(full):
                shutil.rmtree(full)
            else:
                os.unlink(full)
        except OSError:
            pass


def _who(labels):
    """'search #1 resume' / 'search #1 resume, search #2 resume and 3 more' — the
    settings that name one path, for the stop line."""
    if len(labels) <= 3:
        return ", ".join(labels)
    return "{} and {} more".format(", ".join(labels[:3]), len(labels) - 3)


def _verb(who):
    return "point to" if (", " in who or " and " in who) else "points to"


def _check_ref(root, root_real, uploads_real, label, raw):
    """(file name, real source path) for one profile CV setting (or the group of settings
    naming one path), or raises Stop."""
    if "\x00" in raw:
        raise Stop("[uploads] STOPPED: {} is not a valid path — fix it in your profile, then run "
                   "again".format(label))
    candidate = raw if os.path.isabs(raw) else os.path.join(root, raw)
    candidate = os.path.normpath(candidate)
    real = os.path.realpath(candidate)
    if not _inside(root_real, real) or _inside(uploads_real, real):
        raise Stop("[uploads] STOPPED: {} {} {}, which is outside your data folder — only "
                   "a CV inside your data folder can be uploaded; choose the CV again in Profile, "
                   "then run again".format(label, _verb(label), raw))
    name = os.path.basename(candidate)
    if not name or not os.path.isfile(real):
        raise Stop("[uploads] STOPPED: {} {} {}, but that file is not in your data folder "
                   "— add the CV in Profile or change that setting, then run again"
                   .format(label, _verb(label), raw))
    if os.path.getsize(real) == 0:
        raise Stop("[uploads] STOPPED: {} {} {}, but that file is empty — add the CV "
                   "again in Profile, then run again".format(label, _verb(label), raw))
    return name, real


def prepare(data_root):
    """Do the whole step. Returns the sorted list of file names now in the uploads folder;
    raises Stop with the plain line(s) on any problem. Messages of several problems are
    joined with newlines."""
    if not data_root:
        raise Stop("[uploads] STOPPED: JOBAPPLY_DATA is not set — the CV cannot be prepared "
                   "without your data folder", 2)
    if not os.path.isdir(data_root):
        raise Stop("[uploads] STOPPED: the data folder does not exist — the CV cannot be "
                   "prepared", 2)
    root = os.path.abspath(data_root)
    root_real = os.path.realpath(root)
    uploads = os.path.join(root, UPLOADS_REL)
    uploads_real = os.path.join(root_real, UPLOADS_REL)
    if os.path.islink(uploads):
        raise Stop("[uploads] STOPPED: output/uploads is a link, not a folder — remove it, then "
                   "run again", 2)

    refs = read_cv_refs(os.path.join(root, "profile.yaml"))
    if not refs:
        _clear_dir_if_exists(uploads)
        raise Stop("[uploads] STOPPED: your profile names no CV (resume_file and the resume of "
                   "every search are empty) — choose a CV in Profile, then run again")

    # One check per distinct path: a CV named by several settings is reported once.
    groups = []   # [raw path, [setting labels]] in profile order
    for label, raw in refs:
        for g in groups:
            if g[0] == raw:
                g[1].append(label)
                break
        else:
            groups.append([raw, [label]])

    problems = []
    wanted = {}   # file name -> real source path
    for raw, labels in groups:
        who = _who(labels)
        try:
            name, real = _check_ref(root, root_real, uploads_real, who, raw)
        except Stop as e:
            problems.append(e.message)
            continue
        prior = wanted.get(name)
        if prior is None:
            wanted[name] = real
        elif prior != real and not filecmp.cmp(prior, real, shallow=False):
            problems.append("[uploads] STOPPED: {} names a different CV called {} than another "
                            "setting does — give the two files different names, then run again"
                            .format(who, name))
    if problems:
        _clear_dir_if_exists(uploads)
        raise Stop("\n".join(problems))

    try:
        os.makedirs(uploads, exist_ok=True)
        for entry in os.listdir(uploads):
            if entry not in wanted or entry.startswith("."):
                _clear_one(os.path.join(uploads, entry))
        for name, real in sorted(wanted.items()):
            dest = os.path.join(uploads, name)
            if os.path.isfile(dest) and not os.path.islink(dest) and \
                    filecmp.cmp(real, dest, shallow=False):
                continue
            tmp = os.path.join(uploads, ".tmp_" + name)
            shutil.copyfile(real, tmp)
            os.replace(tmp, dest)
    except OSError as e:
        raise Stop("[uploads] STOPPED: could not copy your CV into output/uploads ({}) — check "
                   "free disk space and folder permissions, then run again"
                   .format(e.strerror or e.__class__.__name__))
    return sorted(wanted)


def _clear_one(full):
    if os.path.isdir(full) and not os.path.islink(full):
        shutil.rmtree(full)
    else:
        os.unlink(full)


def _clear_dir_if_exists(uploads):
    if os.path.isdir(uploads) and not os.path.islink(uploads):
        _clear_dir(uploads)


def main():
    try:
        names = prepare(os.environ.get("JOBAPPLY_DATA", ""))
    except Stop as e:
        print(e.message)
        return e.rc
    print("[uploads] {} CV{} ready in output/uploads".format(len(names), "" if len(names) == 1 else "s"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
