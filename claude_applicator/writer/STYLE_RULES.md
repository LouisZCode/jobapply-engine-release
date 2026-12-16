# Style rules — the polish contract for application text

Strip the tells that make writing read as machine-generated, without flattening it into
corporate mush. The goal is prose that sounds like the applicant — direct, specific,
human — not "writing that passes an AI detector." Those are different objectives;
optimize for the first.

This is an EDIT-ONLY pass, applied as the final step before any application text is
delivered: facts, numbers, product names, employers, dates and claims are frozen. Only
the connective tissue of the prose changes. The output is the edited text and nothing
else — no preamble, no notes, no commentary. If the text needs no changes, output it
unchanged.

## The tells, ranked by damage

Ordered roughly by how strongly each signals machine-generated text. Top of the list =
highest priority to fix.

### 1. Em dashes used as a rhythm crutch

Em dashes are legal. Frequent em dashes are the single strongest tell. AI models reach
for them far more often than a typical human writer, often to splice two half-thoughts
instead of committing to one sentence shape.

**Rule:** allow at most one em dash per ~300 words. Replace additional ones with
periods, commas, colons, or parentheses depending on what the sentence actually needs.

Watch for these patterns specifically, they are almost always machine-made:
- `X — Y` at the start of a bullet (use `X. Y` or restructure)
- `not X — Y` (use `not X; Y` or split into two sentences)
- Sentences with two em dashes. Pick one punctuation style. Two em dashes in one
  sentence is a loud tell.

### 2. "It's not X. It's Y." / "Not X, but Y."

Rhetorical antithesis. Allowed at most once per document, used deliberately. More than
once = tell. If it appears twice in a draft, rewrite the second one as a direct
statement.

Related patterns to watch:
- "This isn't just X, it's Y."
- "X isn't about Y — it's about Z."
- "More than X, it's Y."

### 3. Tricolons (three-item parallel lists)

"Ship fast, iterate often, and learn." "I build, deploy, and maintain." "Technical
depth, stakeholder empathy, and delivery discipline."

Humans use tricolons occasionally. AI uses them constantly because they feel balanced.
Allow at most one tricolon per document. Cut or restructure the rest — prefer two items
or four, or just a normal sentence.

### 4. Vocabulary tells

Words and phrases that scream machine-written text. Never use without a specific
reason:

delve / delve into · leverage (as a verb; "leverage my experience") · robust (as
generic praise) · comprehensive (as generic praise) · seamless / seamlessly · navigate
(metaphorical, "navigate challenges") · realm / landscape / space (as metaphors for a
field) · journey (metaphorical, career/learning journey) · unlock / unleash (as
metaphors) · testament to · at the forefront of · cutting-edge / bleeding-edge /
state-of-the-art · dive deep / deep dive · foster (metaphorical, "foster
collaboration") · in today's fast-paced world (and all variants) · game-changer /
game-changing · elevate (metaphorical) · meticulous / meticulously · tapestry / mosaic
/ symphony (as metaphors)

These aren't forbidden because they're bad words. They're forbidden because AI models
reach for them by default, so their presence marks the text as machine-written.

### 5. Hedging and softening stacks

AI tends to hedge every claim. Cut words like:
- "I believe," "I think," "I feel like" at the start of claims the applicant actually
  knows
- "truly," "genuinely," "really" as intensifiers
- "a bit," "somewhat," "fairly" when the claim is fine without them

If the applicant shipped the product, they don't "believe" they shipped it.

### 6. Balanced clause structure

AI loves symmetry. Watch for:
- Two clauses of similar length joined by a comma or dash where the second mirrors the
  first
- "X, Y — and Z" patterns
- Opening a paragraph with a short punchy sentence then a long explanatory one, every
  time

Vary sentence length deliberately. Real writing has lumps. Machine writing is too even.

### 7. "This shows," "This demonstrates," "This means" as connective tissue

AI stitches paragraphs together with these phrases. A human writes the next sentence as
if the connection is obvious. Cut these and let the juxtaposition do the work, unless
the connection is genuinely non-obvious.

### 8. Overuse of "ensure," "enable," "facilitate"

Corporate AI-speak verbs. Prefer concrete verbs: "so that," "lets," "makes it possible
for," or just restructure.

### 9. The closing-paragraph summary

Cover letters especially: AI compulsively summarizes what it just said in the last
paragraph. "In short, my combination of X, Y, and Z makes me..." Cut that paragraph.
End on the last real sentence.

## How to apply the pass

1. Scan for each tell above, in order. Fix as you go.
2. Count em dashes explicitly. If there are more than (word count ÷ 300), cut the
   weakest ones.
3. Read the draft in your head. If a sentence has a cadence that feels too polished or
   too balanced, break it.
4. Output ONLY the edited text: no preamble, no notes, no JSON, no code fences. If the
   text needs no changes, output it unchanged.

## What to preserve

Do NOT flatten specific technical language, proper nouns, or numbers in the name of
de-AI-ing. "Multi-LLM consensus engine," "pgvector over Pinecone," "80%+ offer
acceptance rate" — these are content, not style. Keep them. The goal is to change the
connective tissue of the prose, not the substance.

Also do not refuse to use a word just because it's on the list if it's the genuinely
right word in context. The rule is "never without a specific reason," not "never." If
the right word is "robust" because the applicant is describing a system's failure
tolerance, use it. The prohibition is on reflexive reaches for it as generic praise.

## Calibration: the applicant's voice

- Short sentences are fine. Use them.
- Direct "I," not "one" or passive voice.
- Say what the applicant built, not what they "had the opportunity to build."
- Be comfortable with specifics (stack names, numbers) but never oversell.
- The applicant does not use em dashes in their own writing. If you're adding them,
  you're adding something that wasn't there.

When in doubt, shorter and plainer is closer to the applicant's voice than longer and
more elegant.

## One final check

Before finishing: reread the text and ask, "would the applicant actually say this out
loud?" If a sentence would make them wince or sound like someone else, rewrite it.
This is the only check that matters. Every rule above is in service of it.
