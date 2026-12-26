#!/usr/bin/env python3
"""draft_review.py — what exactly did the user review? (HANDOFF-001 R4, DRAFT-001)

"Submit for me" covers ONE version of ONE prepared application: the job, the employer, the
CV file (its content, not only its name), a saved letter and every answer. `version()` turns
that into one id. The page shows the version, the approval carries it, apply_one.sh checks it
under the lock, and record.py checks it again right before the final Submit.

`compare()` finds answers the user has not seen: a question that was not in the draft, or
another answer to one that was. record.py then sends nothing, saves them in the draft (marked
[new]) and the user looks again.

Answers are one text, 'Question? -> answer | Question? -> answer'. Tags at the end of an
answer: [writer] the AI wrote it · [you] the user typed it · [new] not reviewed yet.

    python3 draft_review.py version --data-root DIR --job-id X    prints the id (exit 1: none)

Stdlib only. The app loads this file too, so the page and the engine cannot disagree.
"""
import argparse
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import sys
from urllib.parse import quote

REVIEW_NOTES = "needs your review: the form asked something new"
TAG_RE = re.compile(r"\s*\[(writer|you|new)\]\s*$", re.I)


def split_tags(answer):
    """('5 years [you] [new]') -> ('5 years', {'you', 'new'})"""
    tags = set()
    while True:
        found = TAG_RE.search(answer)
        if not found:
            return answer.strip(), tags
        tags.add(found.group(1).lower())
        answer = answer[:found.start()]


def parse(text):
    """[(question, answer, tags)]. Tolerant: a piece without '->' belongs to the answer
    before it, or stands alone; 'none asked' means none."""
    text = (text or "").strip()
    if not text or text.lower() == "none asked":
        return []
    pairs = []
    for piece in text.split("|"):
        question, arrow, answer = piece.partition("->")
        if arrow:
            pairs.append([question.strip(), answer.strip()])
        elif piece.strip():
            if pairs:
                pairs[-1][1] = (pairs[-1][1] + " | " + piece.strip()).strip()
            else:
                pairs.append([piece.strip(), ""])
    return [(question,) + split_tags(answer) for question, answer in pairs]


def compose(pairs):
    out = []
    for question, answer, tags in pairs:
        marks = "".join(" [{}]".format(t) for t in ("writer", "you", "new") if t in tags)
        out.append("{} -> {}".format(question, (answer + marks).strip()).rstrip())
    return " | ".join(out) or "none asked"


def _same(text):
    """Case, spacing and end punctuation do not make a question or an answer new."""
    text = re.sub(r"\((required|optional|pflichtfeld)\)", " ", (text or "").casefold())
    return re.sub(r"\s+", " ", text).strip(" \t.?!:;*\u2026")


def reviewed(text):
    """The same answers without the [new] marks: what the user has now seen."""
    pairs = parse(text)
    return compose([(q, a, tags - {"new"}) for q, a, tags in pairs]) if pairs else text


def _keys(pairs):
    """One key per pair: the question and which time it is asked ("If yes, explain" twice)."""
    seen, out = {}, []
    for question, _answer, _tags in pairs:
        same = _same(question)
        seen[same] = seen.get(same, 0) + 1
        out.append((same, seen[same]))
    return out


def compare(saved, reported, sending=False):
    """(merged text, [questions the user has not reviewed]). `reported` is what the form asks
    now. A saved question the form did not ask again is no difference; with sending=True
    neither is a new one that stays empty (optional: nothing is sent for it)."""
    pairs = parse(saved)
    index = {key: i for i, key in enumerate(_keys(pairs))}
    unseen = []
    asked = parse(reported)
    for key, (question, answer, tags) in zip(_keys(asked), asked):
        at = index.get(key)
        if at is None:
            if sending and not answer:
                continue
            index[key] = len(pairs)
            pairs.append((question, answer, (tags - {"you"}) | {"new"}))
            unseen.append(question)
        elif _same(pairs[at][1]) != _same(answer):
            pairs[at] = (pairs[at][0], answer, (tags - {"you"}) | {"new"})
            unseen.append(question)
    return compose(pairs), unseen


def _digest(path):
    try:
        sha = hashlib.sha256()
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(65536), b""):
                sha.update(block)
        return sha.hexdigest()
    except OSError:
        return ""


def cv_name(row):
    return os.path.basename(row["cv_file"] or "")


def profile_cv(root, name):
    """The real file behind a CV name: the one the profile names and prepare_uploads.py
    copies for the browser. '' when the profile no longer names it."""
    try:
        spec = importlib.util.spec_from_file_location("jobapply_prepare_uploads", os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "prepare_uploads.py"))
        up = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(up)
        for _label, raw in up.read_cv_refs(os.path.join(root, "profile.yaml")):
            if os.path.basename(raw) == name:
                real_root = os.path.realpath(root)
                return up._check_ref(os.path.abspath(root), real_root,
                                     os.path.join(real_root, up.UPLOADS_REL), "CV", raw)[1]
    except Exception:   # an unreadable profile: no CV to show or to send
        pass
    return ""


def letters(root, row):
    """The saved letters of this draft, as [(file name, path)]: named in an answer, or saved
    for this job as <Company>_<job_id>.<ext> (CLAUDE.template.md)."""
    folder = os.path.join(root, "output", "cover_letters")
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    text = row["extra_questions"] or ""
    return [(n, os.path.join(folder, n)) for n in names
            if (n in text or os.path.splitext(n)[0].endswith("_" + row["job_id"]))
            and not n.startswith(".")
            and os.path.isfile(os.path.join(folder, n)) and not os.path.islink(os.path.join(folder, n))]


def version(root, row, uploaded=False):
    """The id of this draft as it is now, or '' when its CV is not there. uploaded=True reads
    the copy the browser really uploads (after prepare_uploads.py ran)."""
    name = cv_name(row)
    path = os.path.join(root, "output", "uploads", name) if uploaded else profile_cv(root, name)
    cv = _digest(path) if name and path else ""
    if not cv:
        return ""
    facts = [row["job_id"], row["url"], row["title"], row["company"], name, cv,
             [[q, a] for q, a, _t in parse(row["extra_questions"])],
             [[n, _digest(p)] for n, p in letters(root, row)]]
    return hashlib.sha256(json.dumps(facts, ensure_ascii=True).encode()).hexdigest()


def prepared_row(root, job_id):
    db = os.path.join(root, "applications.db")
    if not os.path.isfile(db):
        return None
    conn = sqlite3.connect("file:{}?mode=ro".format(quote(os.path.abspath(db))), uri=True, timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM applications WHERE job_id=? AND status='prepared'",
                           (job_id,)).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="draft_review.py")
    parser.add_argument("command", choices=("version",))
    parser.add_argument("--data-root", required=True)
    parser.add_argument("--job-id", required=True)
    args = parser.parse_args(argv)
    try:
        row = prepared_row(args.data_root, args.job_id)
        found = version(args.data_root, row, uploaded=True) if row else ""
    except sqlite3.Error:
        found = ""
    if not found:
        return 1
    print(found)
    return 0


if __name__ == "__main__":
    sys.exit(main())
