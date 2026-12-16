"""app/lib/dbschema.py — automatic schema work on applications.db (DATA-001).

The product's `applications` table lost three columns the old engine had: `worker`,
`model` (which AI ran the application) and `ats_host` (which application system
received it). Databases created before those columns were restored get them added
here at server start-up, one `ALTER TABLE ... ADD COLUMN` per missing column. Old
rows keep NULL (= unknown), so the migration never rewrites history — it only widens
the table. Idempotent: a DB that already has every expected column is untouched, and
a DB without the table (or a missing DB file) is not an error.

PAGES-001 step 3 (2026-12-10): the same at-start-up style also creates the
`ai_usage` table (one row per AI run, the Connections page's "AI usage" source),
with CREATE TABLE IF NOT EXISTS — an existing table is never touched.
"""
import os
import sqlite3

# table -> columns the app expects to find there (all TEXT, all nullable).
EXPECTED = {"applications": ("worker", "model", "ats_host")}

# One row per finished AI run, keyed by the trace file it came from (PRIMARY KEY,
# so syncing the same trace twice inserts it once). `at` is the run's end time as
# ISO local time ("YYYY-MM-DDTHH:MM:SS") — lexicographically sortable, compared
# with the same shape in SQL. `part` is which part of JobApply ran (round / mail /
# app job), `worker` the harness (pi / claude), `model` the model id when the trace
# carries one. Token columns and cost_usd are the trace's own totals.
AI_USAGE_DDL = """
CREATE TABLE IF NOT EXISTS ai_usage (
    source TEXT PRIMARY KEY,
    at TEXT NOT NULL,
    part TEXT,
    worker TEXT,
    model TEXT,
    input INTEGER DEFAULT 0,
    output INTEGER DEFAULT 0,
    cache_read INTEGER DEFAULT 0,
    cache_create INTEGER DEFAULT 0,
    cost_usd REAL DEFAULT 0
)
"""


def ensure_usage_table(db_path):
    """Create the ai_usage table when it is missing (CREATE TABLE IF NOT EXISTS).
    Same idempotent at-start-up contract as ensure_columns: a missing DB file is not
    an error (the DB appears with the first run's setup; nothing is created here),
    and any sqlite error (e.g. the DB locked by a running apply) only costs a printed
    note — the table is created on the next start instead."""
    if not os.path.isfile(db_path):
        return
    con = sqlite3.connect(db_path, timeout=5)
    try:
        try:
            con.execute(AI_USAGE_DDL)
            con.commit()
        except sqlite3.Error as exc:
            print("[db] {}: could not create ai_usage ({}); retrying on next start".format(
                db_path, exc))
    finally:
        con.close()


def ensure_columns(db_path):
    """Add every EXPECTED column missing from its table (ALTER TABLE ADD COLUMN).

    Opens the DB read-write (ALTER needs it), adds each missing column as TEXT, and
    logs one line per added column. Never raises on a missing table or a missing DB
    file — a DB that doesn't exist yet was not created before this change, so there
    is nothing to migrate (and nothing to create here either).
    """
    if not os.path.isfile(db_path):
        return
    con = sqlite3.connect(db_path, timeout=5)
    try:
        for table, columns in EXPECTED.items():
            # PRAGMA table_info returns zero rows — without raising — when the table
            # does not exist; a real table always has at least one column. Either way
            # (missing table or a wonky DB file), there is nothing to migrate here.
            try:
                rows = con.execute("PRAGMA table_info({})".format(table)).fetchall()
            except sqlite3.Error:
                continue
            if not rows:
                continue
            present = {row[1] for row in rows}
            for col in columns:
                if col in present:
                    continue
                try:
                    con.execute("ALTER TABLE {} ADD COLUMN {} TEXT".format(table, col))
                except sqlite3.Error as exc:
                    # e.g. the DB is locked by a running apply — never a reason to stop the
                    # app; the column is added on the next start instead.
                    print("[db] {}: could not add column {} ({}); retrying on next start".format(
                        table, col, exc))
                    continue
                print("[db] {}: added column {}".format(table, col))
        con.commit()
    finally:
        con.close()
