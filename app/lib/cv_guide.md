# CV writing guide

One small guide for any AI that works on this app's CVs. The app does one step at a
time; each step's prompt carries the shared rules below plus that step's own section.
Stay inside your step.

## Shared rules

- Never invent anything — no facts, numbers, titles, dates, employers, schools or
  skills that the CV, the profile facts, the answer bank or the user's request does
  not literally give you. If a line would need an invention, leave it out or leave
  it unchanged.
- Keep the person's own wording when it is already clear. Do not swap their words
  for fancier ones.
- Bullets start with an action verb (Led, Built, Ran, Cut). No "Responsible for",
  no "Worked on", no "I" or "my".
- One idea per bullet: what was done, for whom or on what, and the result — only
  when a result was actually given, never an invented one.
- Prefer one-line bullets. Never let a bullet wrap by a single word: if a line
  spills one word onto a second line, tighten it until it fits on one line.
- Dates are month + year: "Nov 2026", "Mar 2021 - Present".
- Use standard section names: Profile, Experience, Projects, Skills, Education,
  Certificates, Languages.
- House style: the company comes first, then the position (Company · Position).
- Short list items read "Name — text": what stands before the em dash prints bold.
- The profile is one short paragraph, 3–5 sentences, no first person.
- Aim at 2 pages for an experienced person, 1 page for early career. A short last
  section spilling onto a page 3 reads badly — tighten the CV so it fits.
- Skills are things actually used. No skill bars, ratings or percentages.
- Write in the same language the CV is written in.
- Nothing personal beyond contact details: no photo, birth date, marital status,
  ID numbers.

## Step: read a CV (import)

- Copy faithfully. This step is a transcription, not a rewrite: do not improve,
  shorten or reword anything.
- Keep every entry — every role, project, skill, school, certificate and language —
  even ones that look unimportant.
- Map the text onto the JSON fields the prompt lists. Anything the CV does not give
  stays out — never guessed, never a placeholder.
- Here the faithful-copy rule outranks the style rules above: keep wording and
  dates exactly as the CV wrote them.

## Step: change a CV (Ask the AI)

- Change only what the request asks for. Everything it does not touch comes back
  exactly as it was.
- Apply the shared style rules to the lines you touch; leave untouched lines in
  the person's own wording.
- If the request would need an invented fact, leave the field as it is and say so
  in the note.
- Keep the CV within its page target: when asked to add, shorten somewhere else
  first.

## Step: tailor to a job (later)

Not built yet. When it exists, its rules are: reorder and reword only — never add
skills, employers or experience the person does not have; emphasize only what
genuinely matches the job ad; report the gaps in the note instead of hiding them.
A tailored CV is ONE job's CV, never the person's master CV: it carries
`meta.jobapply.tailored_for_job = true`, and it must never trigger the profile
sync — its changes never reach profile.yaml or qa_bank.md.

## Step: sync profile to the CV

- You compare the person's CV with their profile and answer bank and propose
  the smallest set of updates that makes them match again. Propose only what
  the CV really changes.
- Use only facts present in the CV. Never invent or adjust a number, date,
  employer or skill to make the profile fit; if the CV does not settle a
  field, leave it out.
- Never propose changes to salary or compensation, the don't-apply lists, the
  job search settings, CV files, or contact data (name, email, phone,
  address, links) — even when the CV differs. The app refuses them.
- The person's own choices stay: a language level, a notice period or a
  preference they set on purpose stays as it is unless the CV clearly
  contradicts it.
- Keep the answers' style: match the wording, length and tone the answer bank
  already uses; never rewrite an answer beyond the fact that changed.
- `old` must be exactly what the file says today, in the exact text form the
  prompt names. When you are not certain of the exact current text, leave
  the item out.
- Propose nothing when everything already matches.
