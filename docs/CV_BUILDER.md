# CV builder — how we are building it (CV-001)

> Owner decision 2026-12-11: Proposal-1, "the CV is data, the PDF is a printout".
> Branch `cv-001` (not merged; the owner checks each phase before the next).
> Test log: TL-036 (Phase A), TL-037 (window width), TL-038 (blank start + live preview),
> TL-039 (Phase B, first real import), TL-040 (the Update button bug), TL-041 (Phase C
> browser check — found the autosave's missing `via=js`, see LEARNINGS 2026-12-11).
> Owner UI round (approved 2026-12-12, "go"): timing lines, click-to-preview on the CVs
> tab, the save bar at the top of the preview column. Tests: `app/tests/test_cv_owner_round.py`.
> Page contract (routes, error table, exact behaviour): `docs/cm/web/contracts/profile.md`.

## 1. The idea in one paragraph

A PDF is a printout, not a document you can reliably edit: it stores positioned letters, not
paragraphs. So the app never edits a PDF. Each CV the app makes is kept as **data** (a small
JSON file next to the PDF); the user edits the data in a form, sees a live preview, and
**Save as PDF** prints the data through one house-style template with the headless Chrome the
app already needs. Later, the AI also edits the data (never the PDF), so it needs no PDF skill.

## 2. What the user sees (Profile → CVs)

| Where | What |
|---|---|
| "Your CVs" card | every PDF in the CV pool; "Default" / "Set as default"; × removes; a **pencil** (or a double-click on the name) renames inline. Owner round 2026-12-12: the card sits LEFT of a preview card on a wide window (`.cv-browse`); a single click on a row (not its buttons) SELECTS it — the row gets the neutral 1.5px "viewing" outline — and the right card swaps to that CV's PDF, no reload (the `<object>`'s data points at `GET /profile/cv/file?name=<pool filename>`; if the browser cannot show PDFs, one plain line stands in). The first CV is selected by default; narrow window: the preview drops below the list. |
| "Create or update a CV" card | **Start a new CV** (blank); **Pick a CV to update** + **Update** — the select lists EVERY pool CV: a CV with a `<stem>.cv.json` opens the editor directly; an uploaded PDF (no sidecar yet) is read into data by the saved AI (`POST /profile/cv/import`, the `cv_import` job, panel "Reading <title> with <provider>…"). Under the select a muted "Reads with <provider>" line names the one saved AI — or, with none saved, "Connect an AI first — it helps with everything else." (owner kept "click Update → it reads → the editor opens"; the preview is view-only, it changes no flow) |
| The editor | full window width. Left: the **"Ask the AI to change something"** card at the top (one instruction to the saved AI → a list of changes to accept/reject, Phase C), then the form by section (basics, profiles, experience, projects, skills, education, certificates, languages; add/remove entries). Right: the SAVE BAR at the top (owner 2026-12-12: "at the bottom it's kind of hidden" — CV name + **Save draft** + autosave state + **Save as PDF**, sticky with the column so it stays above the paper while the form scrolls), then an A4 sheet scaled to its column, updated on every keystroke. A draft born from an import carries one muted line above the form: "Read from <file> by <provider>. Check every line before saving — the AI can misread a PDF." |
| Timing (owner round 2026-12-12) | while the ask runs, the waiting card counts live seconds next to "Asking <provider>…" — computed from the job's REAL start (server-provided `started_at`, epoch), so a reload keeps the right number and a hidden tab only delays the repaint; when it answers, the review carries one quiet line "<provider> answered in N s" (stored WITH the suggestion, so reloads keep it); when an import opens the editor, one quiet line "<provider> read your CV in N s" — shown ONCE (the first render pops the timing from the draft), never on later visits; failures keep their existing plain sentences |

A new CV starts **blank**: the preview shows grey placeholders ("YOUR NAME", "Headline",
"City, Country · email · phone · website", "Company · Role", …) and the user's text replaces
each one as it is typed. Placeholders exist only in the preview — they are never printed.

## 3. How it works

```
form (cv_edit.html)
  │ every input, ~120 ms ─► POST /profile/cv/preview-live ─► render_html(preview=True) ─► swap the iframe <body>   (nothing written)
  │ every input, ~700 ms ─► POST /profile/cv/draft        ─► cv_drafts/<id>.cv.json  + page count               (autosave of the draft)
  └ Save as PDF ─────────► POST /profile/cv/save          ─► render_html(preview=False) ─► headless Chrome ─► <name>.pdf + <name>.cv.json

CVs tab preview (owner round 2026-12-12):
  click a row ─► JS marks it .cv-selected ─► the <object>'s data swaps to GET /profile/cv/file?name=<pool filename>
             └ the route serves ONLY names in state.cv_pdfs() (read-only, inline, no Content-Disposition) —
               ../, absolute paths and anything outside the pool are a plain 404
```

Update an UPLOADED PDF (Phase B):
  Update ─► POST /profile/cv/import ─► cv_import job (worker_lib text, saved AI)
             the app reads the PDF's text locally (pypdf, ≤ 20 000 chars) — the AI never sees a file
           └ reply: ONE bare JSON object ─► harvest (top of GET /profile, ONCE): sidecar <stem>.cv.json
             + a new draft ─► the editor opens on it; the next Update on that CV opens instantly, no second AI call

Ask the AI to change something (Phase C):
  Ask ─► the draft autosaves first (JS) ─► POST /profile/cv/ai-change {draft, instruction} ─► cv_change job
        (worker_lib text, saved AI; the prompt carries the CV's JSON + the instruction + the profile facts
         + the answer bank, all read locally) ─► reply: ONE bare JSON {"cv": <full updated CV>, "note": ...}
       └ harvest (editor GET / status poll, ONCE): the APP diffs old vs new (cv_data.diff — the AI never
         supplies a change list) ─► cv_drafts/<id>.suggestion.json ─► the card shows "<provider> suggests
         N changes" with a checkbox per change ─► Apply selected (POST /profile/cv/ai-change/apply) merges
         only the checked units (cv_data.apply_changes) into the draft; Discard clears the suggestion
```

| Piece | File | Job |
|---|---|---|
| Data | `app/lib/cv_data.py` | `blank()`, `new_from_profile()` (kept for a later "Fill from About you"), `validate()` (known keys only, trimmed, capped; keeps a sane `meta.jobapply.read_seconds`), `set_import_meta()` (Phase B provenance + the once-only read timing), `pop_read_seconds()` (strip the timing — sidecar and first editor visit), drafts, sidecars, version names, form ⇄ data |
| Import | `app/lib/jobs.py` | `start_cv_import_job()` — the Phase B read: local pypdf text (a scan is the direct refusal), capped at ~20 000 chars, ONE bare-JSON prompt to the saved AI (the writing guide's shared rules + its own step ride above the JSON rules, CV-002 b); the thread validates the reply (fence tolerated) and writes it for the harvest (server.py) |
| Ask (Phase C) | `app/lib/jobs.py` + `app/lib/cv_data.py` | `start_cv_change_job()` — draft JSON + instruction + grounding (profile facts via `profile_io.load_profile`, answer bank capped ~15 000 chars) on stdin, ONE bare `{"cv", "note"}` object back (same guide block above the JSON rules); the thread validates the cv with `cv_data.validate()`; `cv_data.diff()` computes the change list in the APP, `cv_data.apply_changes()` merges the accepted subset |
| Render | `app/lib/cv_render.py` | `render_html(data, preview)`, `render_pdf()` (Chrome, throwaway profile, `--no-pdf-header-footer`, 20 s watchdog), `page_count()` (pypdf) |
| House style | `app/templates/cv/house.html` | THE one house style. CV-001 ported the cv-builder skill template verbatim; CV-002 (a) reworked it (owner pick Proposal-1, 2026-12-13) on research rules for recruiters and ATS/AI filters — see §6 rule 2. A `@media screen` block draws the sheet for the preview only |
| Editor | `app/templates/cv_edit.html` | the form, live preview JS (debounce, sequence number against out-of-order replies, zoom 0.4–1.5× to fit, scroll kept) |
| List + rename | `app/templates/cvs.html`, `server.py` `/profile/cv/rename` | inline rename; also renames the sidecar and every `profile.yaml` reference (`resume_file`, `search_queries[].resume`, `cv_by_title[].resume`) |
| Preview | `app/templates/cvs.html`, `server.py` `GET /profile/cv/file` | owner round 2026-12-12: the two-column `.cv-browse` list + PDF preview; the route is pool-membership-only (read-only, inline `application/pdf`) |
| Errors | `app/lib/friendly.py` `friendly_cv_error()` | "Google Chrome is not installed…" / "The PDF could not be made…", raw text only under Details |

## 4. The data format

The open **JSON Resume** schema (MIT, jsonresume.org), the subset we use:
`basics{name,label,email,phone,url,summary,location{city,region,countryCode},profiles[]}`,
`work[]`, `projects[]`, `skills[]`, `education[]`, `certificates[]`, `languages[]`,
`meta.jobapply{version,title,source?,imported?,read_seconds?}` (`title` = the save-as name the editor
keeps; `version` is always 1; an imported CV also carries `source` = the pool PDF's file
name and `imported: true` — provenance the editor shows and every save carries back;
the DRAFT of a fresh import may carry `read_seconds` — whole seconds, the read's own wall
clock — which the editor's first render consumes for the once-only "read your CV in N s"
line; the sidecar and every later copy are timing-free).
A standard format means other tools (themes, importers, an AI told "edit this JSON Resume")
understand it without our explanation.

## 5. Files on disk (per user, in the CV pool `paths.CV_DATA_DIR`)

| File | Meaning |
|---|---|
| `<name>.pdf` | the CV the job round uploads (unchanged contract with the engine) |
| `<name>.cv.json` | its data — for CVs made in the app AND for uploaded PDFs the saved AI has read (Phase B import); the next Update opens it with no AI call |
| `cv_drafts/<id>.cv.json` | a CV being edited; deleted when it is saved as a PDF |
| `app/jobs/cv_import_output.json` | a running/finished import's raw reply (the AI's JSON), validated + written by the job thread; deleted by the harvest |
| `app/jobs/cv_change_output.json` | a running/finished ask's reply (`{"cv", "note"}`), validated + written by the job thread; deleted by the harvest |
| `app/jobs/cv_sync_output.json` | a running/finished sync's raw reply (the proposals array), validated + written by the job thread; deleted by the harvest (CVSYNC) |
| `app/jobs/cv_sync_proposals.json` | a finished sync's stored review — the validated proposals (ids, labels), the dropped rows' reasons, the CV's name, the AI's name + seconds — kept until Apply/Discard; a new sync replaces it (CVSYNC) |
| `cv_drafts/<id>.suggestion.json` | a finished ask's stored review — the APP-computed changes, the AI's note, the ask's own seconds (the review's quiet "answered in N s" line) and the full updated CV — kept until applied or discarded; a new Ask replaces it |

## 6. Rules we keep

1. **Never overwrite.** Saving an existing name makes `<name> v2.pdf` (then v3 …); the user
   deletes old versions. (Owner, 2026-12-11.)
2. **One house style**, reworked CV-002 (a) (owner pick Proposal-1, 2026-12-13) on research rules
   for recruiters (the 6-second scan: name, current title/company, dates) and ATS/AI filters:
   ONE column; standard section headings with a thin rule; text-based PDF where copy-paste keeps
   clean reading order; contact info in the body (never a page header/footer); no tables, icons,
   skill bars or columns for body content. The single accent `#1F4E79` is reserved for STRUCTURE
   (name, headline, headings, rules, the small bullet marks); body content is ink. Real bullet
   lists: the mark is generated text (`li::before "•"`), so every bullet extracts as one item
   with its mark, and a hanging indent aligns wrapped lines with the text. Experience line:
   Company (bold, ink) · Position, location · dates right-aligned — COMPANY FIRST (owner: "we
   also have Microsoft, Honeywell"). A highlight "Name — rest" (em dash with spaces, name ≤ 40
   chars, no sentence punctuation in it) prints the name bold; the split happens in
   `cv_render._split_leadin` on escaped fields, never `|safe` on user text. Heading
   letter-spacing stays ≤ 0.06em — wider tracking makes pdftotext split the long headings into
   letters (ATS hazard). A4, 2-page target; `page-break-inside: avoid` on entries;
   `break-after: avoid` on headings. An updated CV may change look. (Owner.)
3. **Placeholders never print.** The printed HTML for filled data is pinned byte-for-byte by a
   test fixture (`app/tests/fixtures/cv_house_print_sample.html`; re-rendered after the CV-002
   rework).
4. **The live preview writes nothing.** Only the draft autosave and Save write files.
5. **Slow work off the event loop:** the Chrome print runs in `asyncio.to_thread`, one save at
   a time, a second one is refused with a sentence, never blocked (DEADLOCK-001).
6. **No new dependencies:** Jinja2, pypdf and the Chrome the engine already needs.
7. **The AI only edits data, grounded in the user's own facts** (Phases B–C): the CV, the
   profile and the answer bank — never invented employers, dates, numbers or tools. Every AI
   change is shown as a list the user accepts before it applies. The Phase B import prompt
   states the grounding rules HARD: only facts literally in the CV text; bullets kept as
   written (line-break joins and bullet-glyph removal only); dates exactly as written;
   nothing invented, no placeholders (no "N/A", no "your name"); a key left out when the CV
   has no data for it; skills grouped as the CV groups them (else one group without a name);
   `basics.summary` = the CV's own profile/summary paragraph, never an invented one.
   Phase C's ask prompt restates the law for edits: **the instruction itself counts as a fact
   the user gave** ("Add my new role at Acme since March 2026" — Acme, March 2026 and the
   title come from the instruction); everything else must be literally in the current CV, the
   profile facts or the answer bank; rephrase/shorten/reorder only when asked; nothing the
   instruction does not touch may change; the reply carries the FULL updated CV plus a note
   only when something asked could not be done. The APP — never the AI — computes the changes
   (units: each basics field incl. location parts + summary, each profile link, each entry of
   work/projects/skills/education/certificates/languages as a whole, matched old↔new by a key:
   work name+position, projects name, skills name, education institution+area, certificates
   name, languages language; unmatched = added/removed — so a renamed role reads as one role
   out, one in; a reorder alone matches every entry = no changes). Accept is per checkbox,
   all on by default; apply merges only the accepted units, accepted entries following the
   new CV's order.

## The CV guide every AI step reads (CV-002 b, 2026-12-13)

`app/lib/cv_guide.md` — ONE small file (84 lines, plain English, no provider names: the
same guide reads for Claude, GLM, GPT, any AI). Owner pick 2026-12-13: "a quick, small
guide for any LLM to read when they are working on this, with each one doing their own
step, so it's normalized across each of the LLMs".

- **Which step reads what.** The loader in `app/lib/jobs.py` (`_cv_guide_sections`,
  cached by mtime — an edited guide needs no restart) parses the file on its `## `
  headings. `_cv_import_prompt` carries **Shared rules + "Step: read a CV (import)"**;
  `_cv_change_prompt` carries **Shared rules + "Step: change a CV (Ask the AI)"**; the
  CVSYNC sync prompt carries **Shared rules + "Step: sync profile to the CV"**. The
  block (under a `===== WRITING GUIDE =====` banner) sits ABOVE the JSON-output
  instructions, which stay last and unchanged in meaning: shapes, the escaped-quotes
  rule, "ONE bare JSON object/array" — the guide never changes the reply format. The
  tailor step is a "later" placeholder; no prompt carries it yet (and when it exists,
  its CVs carry `meta.jobapply.tailored_for_job` and never trigger the sync).
- **The law in one line:** never invent anything; during a read, copy faithfully (the
  faithful-copy rule outranks the style rules); during a change, touch only what the
  request asks and apply the style rules to the lines you touch. The owner-learned
  specifics of today's CV work live in the shared rules: never let a bullet wrap by a
  single word, a short last section must not spill onto page 3, company first then
  position.
- **Missing/unreadable file:** prompts still build (empty guide block, one stderr warn)
  — a broken guide never crashes a job. Tests: `app/tests/test_cv_guide.py` (existence,
  ≤ 100 lines, provider-free, per-prompt sections, JSON rules after the guide, the
  missing-file case).
- **How to add a step:** write it as a new `## Step: …` section in the guide, then pass
  its exact heading to `_cv_guide_block("<heading>")` in the prompt builder, keeping the
  JSON-output instructions after the block. The headings are load-bearing keys —
  renaming one silently empties the block (only the warn fires); the tests pin all five.
- **Sources** (research only, nothing vendored): dabydat/resume-builder-skill,
  akarsh16reddy/resume-bullet-skills, criblab/ats-resume-builder,
  NoahMustafa/open-resume-agent, career-ops-hq/career-ops.

## CVSYNC — the profile sync after a CV save (2026-12-13)

The CV (`.cv.json`), `profile.yaml` and `qa_bank.md` are separate files; nothing kept
them aligned (the owner updated his CV by hand and every other file needed a manual
pass). Owner pick (Proposal-1): after the right save the app ASKS, the AI proposes,
the user approves each change — nothing is ever written without an accept.

- **Which saves count.** A save counts when the CV it wrote is THE profile's own CV:
  `resume_file`, any `job_search.search_queries[].resume` or
  `job_search.cv_by_title[].resume` names it exactly, or names its version family
  ("Ana_CV v2-4.pdf" updating "Ana_CV.pdf" — saving never overwrites, so an update of
  the profile's CV always lands on a new file name; the family base strips the
  " vN" version and the "-N" collision suffix). Counted saves: the editor's **Save as
  PDF** (`POST /profile/cv/save` — the Ask-the-AI flow's destination too, which only
  edits the draft) and a **cv_import** read whose pool PDF the profile references
  (the modal then waits on the CVs tab — the flash survives the harvest's editor
  redirect). Any other pool CV never asks. A CV carrying
  `meta.jobapply.tailored_for_job = true` (the later tailor feature; `validate()`
  keeps the flag, the editor form rides it back as `cv_tailored`) NEVER asks — a
  one-job CV is never the master (cv_guide.md's tailor section says the same to the
  AI). The rule lives in `cv_sync.should_prompt` / `family_base` — ONE door.
- **The pop-up.** A server-rendered modal on the CVs tab (plain forms, works with JS
  off): "You changed your CV. Update your profile and answers so they match?" —
  "Yes, show me" starts ONE `cv_sync` job (the same text-job machinery as the CV
  change job: the saved AI, one slot, prompt on stdin); "Not now" clears it. The
  muted line says WHICH CV is checked ("the CV your profile uses") — the prompt only
  fires for that CV.
- **The job.** `jobs.start_cv_sync_job(filename)` reads the saved CV data, the
  SCREENED profile facts (screening years incl. skill/tech years, notice, earliest
  start, `experience.most_recent` + `prior_companies`, `languages` — contact data and
  search settings never leave the profile file) and `qa_bank.md` locally; the prompt
  (guide's sync section above the instructions) asks for ONE bare JSON array of
  proposals `{file, where, old, new, why}` — `where` from the field table the APP
  owns (`app/lib/cv_sync.py`: years, skill years per key, notice, earliest start,
  current-employer fields, prior companies, languages; `qa_bank` rows address a
  section heading). Reply parsing tolerates a fence, a sentence or a
  `{"proposals": [...]}` wrap; an unusable reply fails the job with the friendly
  sentence. Files: `app/jobs/cv_sync_output.json` (the raw reply, deleted by the
  harvest) and `app/jobs/cv_sync_proposals.json` (the stored review, consumed by
  Apply/Discard, replaced by a new sync).
- **The harvest + review.** `GET /profile` resolves the job ONCE (the job's own
  `harvested` flag, like every CV job) and `cv_sync.clean_proposals` re-validates
  every row against the CURRENT files: forbidden fields (salary/compensation, the
  don't-apply lists, job search settings, CV pointers, contact data — anything off
  the field table), unknown files, misquoted `old`s (profile rows must match the
  current value's exact text form: numbers bare, lists comma-joined, languages as
  "Language: level" lines) and not-found bank quotes are DROPPED with a reason the
  review page shows. Zero kept rows is a quiet ok banner ("already match"). The
  review page (`GET /profile/cv/sync`) lists the kept rows as a row-list — old → new
  plus why, a checkbox per row (ticked = accept, unticked = skip) — with "Apply
  accepted" and "Discard".
- **Apply.** Profile rows go through profile_io's writer (load → mutate the
  whitelisted key → `save_profile_yaml` — every other key, the per-search
  `enabled/max_pages/lang` flags included, survives); a list field written empty
  removes the key. Answer-bank rows are exact-text replaces of `old` in
  `qa_bank.md` (first occurrence); the cv-builder mirror `answer_bank.md` is
  rewritten with the same text, exactly as the Background tab's Save keeps the two
  in step. A row whose `old` is no longer found exactly fails BY ITSELF with a
  plain sentence and stays on the review (no checkbox); the other rows still apply.
  Backups land before the FIRST write of a batch: a dated
  `<file>.before-cvsync-YYYYMMDD-HHMMSS` copy NEXT TO each of `profile.yaml`,
  `qa_bank.md` and the mirror (each only when it exists; the LIVE-002 cleanup
  precedent).
- Tests: `app/tests/test_cv_sync.py` (the trigger rule + counted saves end to end,
  the prompt's guide/table/inputs via the fake worker, validation drops, apply with
  backups/flags/stale rows, discard, the APP_TEST canned flow); the guide's sync
  section is pinned by `test_cv_guide.py`.

## 7. Phases

| Phase | What | Status |
|---|---|---|
| A | create from a form, live preview, save as versioned PDF, rename | **done** (TL-036…038) |
| B | update an *uploaded* PDF: its text read locally, the one saved AI turns it into JSON Resume, then the same editor | **done** (owner said "Phase B" 2026-12-11; tests `test_cv_import.py`) |
| C | "Ask the AI to change something": instruction → changed data → list of changes to accept | **done** (owner said "phase C" 2026-12-11; tests `test_cv_change.py`, browser check done) |
| — | Owner UI round (2026-12-12): timing lines (waiting counter, "answered in N s", "read your CV in N s" once), the CVs tab's two-column click-to-preview (read-only `GET /profile/cv/file`), the save bar at the top of the preview column | **done** (tests `test_cv_owner_round.py`) |
| D | click-to-edit directly on the preview sheet | later |
| — | CV-002 (b): the CV writing guide (`app/lib/cv_guide.md`) — shared rules + one section per AI step, carried by the import and ask prompts above the JSON rules | **done** (owner pick 2026-12-13; tests `test_cv_guide.py`) |
| — | CVSYNC-001: after a counted save the app asks "Update your profile and answers so they match?" and ONE `cv_sync` job proposes profile + answer-bank updates the user accepts row by row (see § CVSYNC below) | **done** (owner pick 2026-12-13; tests `test_cv_sync.py`) |
| — | Tailor to a job (the guide's "tailor to a job" section is its placeholder: reorder/reword only, report gaps; a tailored CV carries `meta.jobapply.tailored_for_job = true` and NEVER triggers the profile sync) | later |
| — | "Fill from About you" button (uses `new_from_profile()`) | offered, not asked yet |

## 8. What we chose not to do, and why

| Option | Why not |
|---|---|
| Edit text inside the PDF (PyMuPDF) | fragile (fonts, line wrapping) and AGPL-licensed |
| Anthropic's `pdf` skill | source-available, not open source — not vendored |
| RenderCV / Typst | good, but a new toolchain; Chrome is already required |
| AI rewrites the whole CV, no form (Proposal-2) | the user could not fix one word themselves |

The old "AI CV build" job (`jobs.start_cv_generate_job`, Claude CLI + the `cv-builder` skill)
is hidden and breaks the one-AI rule (ONEAI-001); it is replaced by this builder.

## 9. How to check it

- Tests: `APP_TEST=1 app/.venv/bin/python3 -m pytest app/tests/test_cv_house_style.py app/tests/test_cv_editor.py app/tests/test_cv_import.py app/tests/test_cv_change.py app/tests/test_cv_owner_round.py -q -p no:randomly`
  (includes one real-Chrome render with a pdftotext reading-order check, skipped when Chrome or
  pdftotext is missing).
- In a browser: the UI-check procedure in `docs/MANAGER.md` (temporary copy, `APP_TEST=1`,
  port 8812). Open the editor with `form.submit()`, type with input events — no Playwright
  clicks (BROWSER-002). A hidden test tab slows timers; time `/profile/cv/preview-live` itself
  (4–7 ms) rather than the visible update. For the ask, press the button with its own
  `click()` in `browser_evaluate` (the JS autosaves first), wait for `#cv-review-form`, apply
  with the review form's `requestSubmit()`, then check the preview iframe's text.

## 10. Findings from the first real import (TL-039, 2026-12-11)

- One GLM call read a 2-page CV in 16 s into valid data (4 roles, 3 projects, skills, education,
  certificates, languages); bullets came back word for word.
- The local PDF text loses ligatures ("fi", "fl", "ff" → "work ow", "o er"); the AI repairs them,
  but a grounding check against the raw text must normalise for this. Same loss affects "Fill
  from my CV" — a clean-up in `jobs._pdf_text` is a small follow-up.
- Some models write a sentence around the JSON; `jobs._json_from_reply` accepts a code fence or the
  outermost `{…}`, nothing looser.
- **The Update button bug (TL-040):** the page's `<select name="source">` vs the route's `filename`;
  every test had posted `filename` by hand. Fixed (the route reads both) and the rule added to the
  UI-check procedure: at least one check per feature submits the page's own form.
- **Owner check 2026-12-11:** Update on his own uploaded CV in the real app — "seems to be working
  perfectly". Phases A and B are confirmed.

## 11. Open follow-ups

| Item | Why |
|---|---|
| Show a refusal next to the button that caused it | a red line at the top of a long page reads as "nothing happens" (TL-040) — Phase C's ask card already does this for its own errors |
| "Fill from About you" button | offered; uses the kept `new_from_profile()` |
| Placeholder punctuation in grey | cosmetic (TL-038) |
