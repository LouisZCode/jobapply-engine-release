#!/usr/bin/env python3
"""job_language.py — LANG-001 (2026-12-13): the routine's language gate.

Reads ONE job-description text file and prints ONE JSON line on stdout:

  {"post_language": "en", "confidence": 0.93, "post_language_secondary": "de"?,
   "required_languages": ["de"], "required_any": [["de", "en"]],
   "optional_languages": ["es"], "allowed": ["en"],
   "verdict": "skip"|"pass"|"unclear", "reason": "..."}

LANG-001 fix round (2026-12-13, branch lang-001; tested on 73 real posts: 2 false
skips): (1) markers are scoped to the CLAUSE the language name sits in — "required"
from the previous sentence/bullet can no longer leak across ";", ".", "!", "?" or a
bullet (● • ‣ ◦ ▪ ■ · |) onto the next language ("Fluent English required; German is
a strong advantage" → German optional). "." guards abbreviations (min., z.B., e.g.)
and initials, so "(min. B2)" keeps its clause; newlines are deliberately NOT
boundaries (LinkedIn hard-wraps would shred mid-sentence markers). (2) alternatives
joined by "or / oder / o / ou / bzw" (and "and/or") between language names form ONE
requirement group reported in `required_any` — verdict pass when every group has at
least one allowed member; "and / und / y" (and comma-only lists) keep every language
individually required in `required_languages`.

The owner's rule (LANG-001): PASS only if (1) the post is written in a language on
`job_search.posting_languages` AND (2) every language the job REQUIRES is on the
list. A language that is only "a plus / nice to have / von Vorteil / wünschenswert /
deseable / valorable" is OPTIONAL and never gates. Unset or empty list = NO filter
(verdict pass, reason says so — today's behavior).

`post_language` is the dominant language by stopword/function-word frequency
(en, de, es, fr, it, pt, nl); a strong second language in a bilingual post is
reported as `post_language_secondary`. Required languages are language names
(English/Deutsch/inglés/… compounds included) whose context carries a REQUIRED
marker (fluent, verhandlungssicher, imprescindible, C1, native, required, …) —
never "German market" or "our Berlin office" (no marker → neutral, not counted).
Low confidence or a language judged required AND nice-to-have → verdict
`unclear`, reason says which signal was ambiguous.

Deterministic, stdlib-only: NO YAML library — when `--allowed` is not passed,
the setting is read from profile.yaml with a small regex (flow
`posting_languages: [en, de]` and block style both), resolved like the other
engine helpers: --profile > $JOBAPPLY_DATA/profile.yaml > <this script's
dir>/profile.yaml (the bind_user.sh shadow link). System python3 runs it.

Exit 0 on any readable file (even empty), 2 on a missing/unreadable file (or
a usage error such as --decide without --job-id), 1 when the --job-id stamp
could not be written.
"""
import argparse
import json
import os
import re
import sys
import unicodedata

# --- post-language detection: function-word frequency over the scored set ------

SCORED_LANGS = ("en", "de", "es", "fr", "it", "pt", "nl")

# High-precision function words, raw lowercase (umlauts/ñ kept). Words that collide
# harmfully are deliberately left out: en "a" vs pt/es "a", en "will" vs de "will",
# en "plus" vs fr/es "plus" — their stopword value is smaller than the noise.
STOPWORDS = {
    "en": {
        "the", "and", "to", "of", "in", "that", "is", "was", "for", "it", "with", "as",
        "on", "at", "by", "this", "from", "or", "be", "have", "has", "had", "they",
        "you", "we", "will", "your", "our", "are", "their", "not", "but", "can", "an",
        "if", "must", "should", "would", "may", "might", "do", "does", "did", "been",
        "being", "who", "which", "what", "when", "where", "how", "all", "any", "each",
        "more", "most", "some", "such", "only", "other", "than", "too", "very",
        "also", "into", "over", "under", "about", "after", "before", "between", "out",
        "up", "down", "there", "here", "both", "via", "us", "them", "i", "me",
        "my", "its", "he", "she", "his", "her", "while", "because", "until",  # no "per": it leaks Italian
    },
    "de": {
        "der", "die", "das", "den", "dem", "des", "ein", "eine", "einen", "einem",
        "einer", "eines", "und", "ist", "sind", "war", "waren", "sein", "hat",
        "haben", "hatte", "hatten", "wird", "werden", "wurde", "wurden", "nicht",
        "auch", "mit", "für", "auf", "aus", "bei", "nach", "von", "an", "im", "um",
        "zu", "zum", "zur", "als", "wie", "dass", "diese", "dieser", "dieses",
        "diesen", "sie", "er", "wir", "ihr", "ihre", "ihnen", "uns", "sich", "oder",
        "aber", "wenn", "dann", "noch", "bereits", "über", "unter", "vor", "durch",
        "gegen", "ohne", "bis", "sowie", "sowohl", "mehr", "sehr", "nur", "schon",
        "alle", "allen", "jedes", "kann", "kannst", "können", "könnte", "sollte",
        "soll", "muss", "müssen", "doch", "hier", "dort", "immer", "beim", "am",
        "ans", "ins", "seine", "seinen", "ihrem", "unser", "eure", "damit", "dafür",
        "dazu", "bzw", "hab", "seid", "bist", "sind",
    },
    "es": {
        "el", "la", "los", "las", "un", "una", "unos", "unas", "y", "o", "es", "son",
        "era", "eran", "ser", "estar", "está", "están", "estoy", "estamos", "fue",
        "fueron", "ha", "han", "he", "has", "hemos", "había", "habia", "tiene",
        "tienen", "tenía", "tenia", "será", "sera", "serán", "seran", "puede",
        "pueden", "debe", "deben", "no", "ni", "pero", "sino", "con", "por", "para",
        "en", "del", "al", "como", "que", "se", "su", "sus", "le", "les", "lo", "me",
        "te", "nos", "os", "este", "esta", "estos", "estas", "ese", "esa", "esos",
        "esas", "aquel", "aquella", "más", "mas", "muy", "ya", "todo", "todos",
        "toda", "todas", "otro", "otra", "otros", "otras", "sobre", "entre",
        "desde", "hasta", "cuando", "donde", "porque", "si", "también", "tambien",
        "además", "ademas", "incluso", "aún", "aun", "así", "asi", "cada", "sin",
        "tras", "mi", "tu", "él", "ellos", "ellas", "usted", "ustedes", "nosotros",
        "vosotros", "quien", "quienes", "hay", "sido", "sea", "sean", "somos",
        "través", "hacia",  # uniquely Spanish — keep es clear of fr/it/nl neighbors
    },
    "fr": {
        # no "de"/"en": Spanish uses both constantly and they dragged Spanish
        # posts below the decisive-confidence line (LANG-001 calibration)
        "le", "la", "les", "un", "une", "des", "du", "au", "aux", "et", "ou",
        "est", "sont", "était", "etaient", "être", "etre", "ont", "avait",
        "avaient", "aura", "auront", "sera", "seront", "serait", "peut", "peuvent",
        "pouvait", "doit", "doivent", "devront", "ne", "pas", "ni", "mais", "avec",
        "par", "pour", "dans", "sur", "sous", "chez", "comme", "que", "qui", "ce",
        "cet", "cette", "ces", "son", "sa", "ses", "leur", "leurs", "nous", "vous",
        "ils", "elles", "il", "elle", "on", "y", "je", "tu", "plus", "très",
        "tres", "déjà", "deja", "tout", "tous", "toute", "toutes", "autre",
        "autres", "même", "meme", "entre", "depuis", "quand", "lorsque", "si",
        "aussi", "où", "en", "avez", "avons", "sommes", "êtes", "etes", "sont",
    },
    "it": {
        "il", "lo", "la", "i", "gli", "le", "un", "uno", "una", "e", "è", "sono",
        "di", "del", "come", "con",
        "era", "erano", "essere", "ha", "hanno", "aveva", "avevano", "avrà",
        "sara", "saranno", "può", "puo", "possono", "deve", "devono", "non", "ne",
        "ma", "con", "per", "nel", "nella", "nello", "nei", "negli", "della",
        "dallo", "dal", "dai", "dello", "sulla", "sul", "come", "che", "chi",
        "questo", "questa", "questi", "queste", "quello", "quella", "quelli",
        "quelle", "suo", "sua", "suoi", "loro", "nostro", "vostro", "si", "ci",
        "vi", "più", "piu", "molto", "già", "gia", "anche", "tra", "fra",
        "quando", "dove", "perché", "perche", "se", "ancora", "delle", "degli",  # no "como": Italian is "come"
    },
    "pt": {
        "o", "os", "as", "um", "uma", "uns", "umas", "e", "ou", "é", "são", "sao",
        "era", "eram", "ser", "estar", "está", "esta", "estão", "estao", "foi",
        "foram", "tem", "têm", "tinha", "tinham", "terá", "serão", "serao",
        "pode", "podem", "deve", "devem", "não", "nao", "nem", "mas", "com",
        "por", "para", "em", "no", "na", "nos", "nas", "do", "da", "dos", "das",
        "ao", "aos", "à", "às", "como", "que", "se", "seu", "sua", "seus",
        "suas", "nosso", "nossa", "isso", "isto", "esse", "essa", "aquele",
        "aquela", "mais", "muito", "já", "ja", "todo", "toda", "todos", "todas",
        "outro", "outra", "entre", "desde", "até", "ate", "quando", "onde",
        "porque", "também", "tambem", "sobre", "após", "apos", "pela", "pelo",
        "pelas", "pelos",
    },
    "nl": {
        "de", "het", "een", "en", "of", "is", "zijn", "was", "waren", "wordt",
        "worden", "werd", "werden", "heeft", "hebben", "had", "hadden", "kan",
        "kunnen", "kon", "moet", "moeten", "moest", "zal", "zullen", "niet",
        "geen", "ook", "met", "voor", "op", "uit", "bij", "naar", "van", "in",
        "om", "te", "tot", "als", "zoals", "dat", "die", "dit", "deze", "wij",
        "ons", "onze", "zij", "haar", "hij", "hem", "hun", "zich", "maar", "nog",
        "al", "heel", "meer", "meest", "tussen", "over", "onder", "door",
        "tegen", "zonder", "wanneer", "waar", "waarom", "hoe", "dan", "dus",
        "toch", "er", "je", "jij", "deze",
    },
}

# Words that betray a LANGUAGE-name hit as really being about the country/company.
# Not used to gate — only to make the reason string honest when we still judge.
_COUNTRY_HINTS = (
    "market", "markt", "mercado", "marché", "marche", "customers", "kunden",
    "clientes", "clients", "office", "büro", "oficina", "bureau", "headquarters",
    "hq", "based in", "sitz", "sedes", "siege",
)

# --- required/optional language extraction --------------------------------------
# All matching happens on the FOLDED text (ß→ss, NFD diacritics stripped, lower),
# so the patterns below are written folded (inglés→ingles, français→francais,
# fließend→fliessend, wünschenswert→wunschenswert).

_LANG_NAME_PATTERNS = {
    # scored languages
    "en": r"\b(?:englisch|english|ingles|anglais|inglese|engels)"
          r"(?:[\s-]*(?:sprachige?n?|sprachkenntnissen|kenntnissen|kenntnisse|speaking))?\b",
    "de": r"\b(?:deutsch|german|allemand|aleman|tedesco|alemao|duits)"
          r"(?:[\s-]*(?:sprachige?n?|sprachkenntnissen|kenntnissen|kenntnisse|speaking))?\b",
    "es": r"\b(?:spanish|spanisch|espanol|castellano|espagnol|spagnolo|espanhol|spaans)"
          r"(?:[\s-]*(?:speaking))?\b",
    "fr": r"\b(?:french|franzosisch|francais|francese|frances|frans)"
          r"(?:[\s-]*(?:speaking))?\b",
    "it": r"\b(?:italian|italienisch|italiano|italien)"
          r"(?:[\s-]*(?:speaking))?\b",
    "pt": r"\b(?:portuguese|portugiesisch|portugais|portugues|portoghese|portugees)"
          r"(?:[\s-]*(?:speaking))?\b",
    "nl": r"\b(?:dutch|niederlandisch|hollandisch|neerlandais|neerlandes|neerlandese|"
          r"nederlands|flamand|flamisch|flemish)(?:[\s-]*(?:speaking))?\b",
    # extra languages: required/optional detection only (no stopword model)
    "pl": r"\b(?:polish|polnisch|polonais|polaco|polacco|pools)\b",
    "ru": r"\b(?:russian|russisch|russe|russo|ruso)\b",
    "tr": r"\b(?:turkish|turkisch|turc|turco)\b",
    "zh": r"\b(?:chinese|chinesisch|chinois|chino|cinese)\b",
    "ja": r"\b(?:japanese|japanisch|japonais|japones|giapponese)\b",
    "ar": r"\b(?:arabic|arabisch|arabe|arabo)\b",
    "sv": r"\b(?:swedish|schwedisch|suedois|sueco|svedese)\b",
    "da": r"\b(?:danish|daenisch|danois|danes|danese)\b",
    "cs": r"\b(?:czech|tschechisch|tcheque|checo|ceco)\b",
    "el": r"\b(?:greek|griechisch|grec|griego|greco)\b",
    "hu": r"\b(?:hungarian|ungarisch|hongrois|hungaro|ungherese)\b",
    "ro": r"\b(?:romanian|roumain|rumano|romeno)\b",
}

_LANG_NAMES = {
    "en": "English", "de": "German", "es": "Spanish", "fr": "French",
    "it": "Italian", "pt": "Portuguese", "nl": "Dutch", "pl": "Polish",
    "ru": "Russian", "tr": "Turkish", "zh": "Chinese", "ja": "Japanese",
    "ar": "Arabic", "sv": "Swedish", "da": "Danish", "cs": "Czech",
    "el": "Greek", "hu": "Hungarian", "ro": "Romanian",
}

# Unambiguous REQUIRED markers — a hit near a language name means required.
_REQ_STRONG = (
    r"\bfluen\w*\b",                       # fluent, fluency
    r"\bverhandlungssicher\w*\b",
    r"\bmuttersprach\w*\b",                # Muttersprache, muttersprachlich, -niveau
    r"\bbilingual\w*\b", r"\bbilingue\b", r"\bzweisprachig\w*\b",
    r"\bfliessend\w*\b",                   # fließend (folded)
    r"\bfluido\w*\b", r"\bfluida\w*\b",
    r"\bnativ\w*\b",                       # native, nativo, nativa, Muttersprachler
    r"\bb(?:1|2)\b", r"\bc(?:1|2)\b",      # CEFR levels stated as a requirement
    r"\brequired\b", r"\brequir\w*\b",     # requires / required
    r"\bessential\b", r"\bmandatory\b",
    r"\bobligator\w*\b",                   # obligatorio, obligatoire
    r"\bimprescindible\b", r"\bindispensable\b",
    r"\brequerid\w*\b",                    # requerido, requerida
    r"\bexig\w*\b",                        # exige, exigido, exigé, exiger
    r"\bnecesar\w*\b",                     # necesario, necesaria, nécessaire
    r"\berforderlich\b",
    r"\bvorausgesetzt\b", r"\bvoraussetzung\w*\b",
    r"\bzwingend\w*\b",
    r"\bgesetzt\b",
    r"\bse requiere\b", r"\bsetzt voraus\b",
    r"\bmust[- ]have\b", r"\ba must\b",
    r"\bproficien\w*\b",                   # proficient, proficiency
    r"\bworking (?:proficiency|knowledge|proficient)\b",
    r"\bavanzad\w*\b",                     # avanzado, avanzada (nivel avanzado)
    r"\bcourant\w*\b",                     # fr: allemand courant
    r"\bmaitris\w*\b",                     # fr: maîtrise / maîtriser
    r"\bparfait\w*\b",                     # fr: allemand parfait
    r"\bdominio\b",                        # es: dominio del inglés
    r"\bconversacional\w*\b",
    r"\bnivel (?:alto|avanzado|nativo|bilingüe|bilingue)\b",
    r"\bbusiness (?:fluent|level)\b",
)

# WEAK required markers — only count when a knowledge noun sits in the window
# too ("strong German skills", "gute Deutschkenntnisse"), so "strong AI
# background" two lines below "German market" never invents a requirement.
_REQ_WEAK = (
    r"\bstrong\b", r"\bexcellent\w*\b", r"\bgood\b",
    r"\bgut(?:e|en|es|er)?\b",             # gute Deutschkenntnisse
    r"\bbuen[oa]s?\b",
    r"\bkenntniss\w*\b",                   # Kenntnisse alone (level words arbitrate)
    r"\bconocimiento\w*\b",
)

_KNOWLEDGE_NOUN = re.compile(
    r"\b(skill|skills|kenntniss\w*|sprachkenntnisse|level|niveau|proficien\w*|"
    r"conocimiento\w*|dominio|knowledge|competen\w*)\b"
)

# OPTIONAL markers — "a plus"-class phrases only; bare "plus"/"bonus"/"welcome"
# are deliberately absent (false optionals would mute real requirements).
_OPT_STRONG = (
    r"\ba plus\b", r"\bun plus\b",
    r"\bnice to have\b", r"\bnice-to-have\b",
    r"\bvon vorteil\b",
    r"\bvorteil\w*\b",                     # Vorteil, vorteilhaft (fix round)
    r"\bgern gesehen\b",                   # fix round
    r"\bidealerweise\b",                   # fix round
    r"\badvantage\w*\b",                   # advantage, advantageous (fix round)
    r"\ban asset\b",                        # fix round
    r"\bpreferred\b",                       # fix round
    r"\bwould be great\b",                  # fix round
    r"\bwunschenswert\w*\b",
    r"\berwuenscht\w*\b",
    r"\bdeseable\w*\b",
    r"\bvalorable\w*\b",
    r"\bse valor\w*\b",                    # se valora / se valorará
    r"\bsera valorad\w*\b",
    r"\bagradece\w*\b",                    # se agradece
    r"\bmerito\b",
    r"\batout\b",                          # fr: un atout
    r"\bsouhaitable\b",
    r"\bapprecie\w*\b",                    # fr: apprécié(e)
    r"\bvaloris\w*\b",                     # fr: valorisé(e)
    r"\bbeneficial\b",
    r"\bhelpful\b",
    r"\bdesirable\b",
    r"\bideally\b",
    r"\brunden?\b",                        # de: runden Ihr Profil ab
)

# Negated requirements are optional signals and outrank everything nearby.
_OPT_NEGATION = (
    r"\bnot (?:required|necessary|needed|mandatory|essential)\b",
    r"\bno (?:son|es|está|estan|están)?\s*(?:requerid|necesari|obligator|imprescind)\w*\b",
    r"\bnot a (?:hard |strict |formal )?requirement\b",
    r"\bno (?:hard |strict |formal )?requirement\b",
    r"\bnicht erforderlich\b",
    r"\bnot a must\b",
)

_CEFR = re.compile(r"\bb(?:1|2)\b|\bc(?:1|2)\b")

# "would be"-class optionals (fix round): a courteous predicate that marks its
# language optional EVEN when a strength word sits closer to the name —
# "fluency in Portuguese would be a plus" is a plus, not a requirement.
_OPT_WOULD_BE_RE = re.compile(
    r"\bwould be (?:an? )?(?:plus|great|asset|beneficial|helpful|desirable|nice)\b")
_WOULD_BE_LIMIT = 60  # chars after the language-name hit

_WINDOW = 90  # chars of context on each side of a language-name hit

# --- clause scoping (LANG-001 fix round) ----------------------------------------
# A language-name hit is classified ONLY against the clause it sits in, so a
# requirement word from the previous sentence/bullet ("Fluent English required;")
# never lands on the next language ("German is a strong advantage").
_BOUNDARY_CHARS = ".!?;|•●◦‣▪■·"
_PERIOD_ABBREV = frozenset((
    "z.b", "zb", "e.g", "eg", "i.e", "ie", "d.h", "dh", "u.a", "ua", "etc",
    "min", "max", "ca", "inkl", "ggf", "evtl", "bspw", "vgl", "approx",
    "nr", "no", "tel", "abs", "str", "zzgl",
))


def _prev_token(text, i):
    """The word ending right before position i (periods included, so 'z.B.' stays
    one token for the abbreviation check)."""
    j = i
    while j > 0 and (text[j - 1].isalnum() or text[j - 1] == "."):
        j -= 1
    return text[j:i]


def _ends_clause(text, i):
    """True when the character at i terminates the clause around it. Newlines are
    deliberately NOT boundaries (hard-wrapped JDs would shred mid-sentence
    markers); bullets and sentence punctuation are."""
    ch = text[i]
    if ch not in _BOUNDARY_CHARS:
        return False
    if ch != ".":
        return True
    if i + 1 < len(text) and not text[i + 1].isspace():
        return False  # "3.5", "z.B." — no whitespace after the period
    prev = _prev_token(text, i)
    if prev.isdigit():
        return True       # numbered list: "1. Fluent German"
    if len(prev) == 1:
        return False      # initials: "John D. Smith"
    return prev not in _PERIOD_ABBREV


def _clause_window(folded_text, start, end):
    """(a, b) = the hit's clause, clipped to ±_WINDOW on each side."""
    a = max(0, start - _WINDOW)
    b = min(len(folded_text), end + _WINDOW)
    for i in range(start - 1, a - 1, -1):
        if _ends_clause(folded_text, i):
            a = i + 1
            break
    for j in range(end, b):
        if _ends_clause(folded_text, j):
            b = j
            break
    return a, b


# --- or-groups (LANG-001 fix round) ---------------------------------------------
# "Fluent German or English" is ONE requirement, satisfied when ANY member is on
# the allowed list. Connector words between language names whose gaps hold nothing
# but commas/whitespace build a run; an or-class connector anywhere in the run
# makes the whole run one any-of group ("A, B or C"), an and-class-only run
# ("A and B", "A, B and C") keeps every member individually required.
_OR_CONJ_WORDS = frozenset(("or", "oder", "o", "ou", "bzw"))
_CONNECTOR = r"(?:and|or|und|oder|o|ou|bzw|y|e|et)"
_GAP_RE = re.compile(
    r"^[\s,]*(?:%s(?:\s*/\s*%s)*[\s,]*)*$" % (_CONNECTOR, _CONNECTOR))


def _find_or_runs(folded_text):
    """Runs of adjacent language names joined only by commas/whitespace and
    connector words. Returns [(hits, conjs)]: hits = [(start, code)] in text
    order, conjs = the connector words seen between them ([] for comma-only)."""
    hits = []
    for code, pat in _LANG_NAME_PATTERNS.items():
        for m in re.finditer(pat, folded_text):
            hits.append((m.start(), m.end(), code))
    hits.sort()
    runs = []
    i, n = 0, len(hits)
    while i < n:
        j = i
        conjs = []
        while j + 1 < n and hits[j + 1][0] >= hits[j][1]:
            gap = folded_text[hits[j][1]:hits[j + 1][0]]
            if len(gap) > 40 or not _GAP_RE.match(gap):
                break
            conjs.extend(re.findall(r"[a-z]+", gap))
            j += 1
        if j > i and conjs:
            runs.append(([(s, c) for s, e, c in hits[i:j + 1]], conjs))
        i = j + 1
    return runs


def _fmt_group(codes):
    """["de", "en"] -> "German or English" (three+: "A, B or C")."""
    names = [_name(c) for c in codes]
    if not names:
        return ""
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " or " + names[-1]


_WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)


def fold(text):
    """Folded form for pattern matching: ß→ss, NFD, diacritics stripped, lower."""
    return "".join(
        c for c in unicodedata.normalize("NFD", text.replace("ß", "ss").lower())
        if not unicodedata.combining(c)
    )


def tokenize(text):
    return _WORD_RE.findall(text.lower())


def detect_post_language(text):
    """(best, second, confidence, word_count) by function-word frequency.

    Deterministic: SCORED_LANGS order breaks ties. confidence = best's share of
    all stopword hits; `second` is reported only when it is at least half the
    winner (a genuinely bilingual post)."""
    words = tokenize(text)
    scores = {}
    for lang in SCORED_LANGS:
        sw = STOPWORDS[lang]
        scores[lang] = sum(1 for w in words if w in sw)
    total = sum(scores.values())
    best = max(SCORED_LANGS, key=lambda l: (scores[l], -SCORED_LANGS.index(l)))
    rest = sorted((s for l, s in scores.items() if l != best), reverse=True)
    second_best = rest[0] if rest else 0
    # best vs runner-up — overlap double-counting (de/fr/pt share "de", es/fr
    # share "la"/"un") must not drag a clean post below the decisive line.
    if second_best:
        confidence = round(scores[best] / (scores[best] + second_best), 2)
    elif scores[best]:
        confidence = 1.0
    else:
        confidence = 0.0
    second = ""
    # report a second language only for a genuinely bilingual post (runner-up
    # within ~2/3 of the winner); weaker ratios are just neighbor-list noise
    if total and second_best and scores[best] and second_best / scores[best] >= 0.65:
        seconds = [l for l in SCORED_LANGS if scores[l] == second_best]
        second = seconds[0] if seconds else ""
    return best, second, confidence, len(words)


def _closest(patterns, window):
    """Smallest match position of any pattern in the window, or None."""
    best = None
    for pat in patterns:
        m = re.search(pat, window)
        if m and (best is None or m.start() < best):
            best = m.start()
    return best


def classify_languages(folded_text):
    """Per-occurrence context classification of every language-name hit.

    Window = the hit's CLAUSE (see _clause_window), clipped to ±_WINDOW chars.
    Negated requirements win first; then the CLOSEST of (required-marker,
    optional-marker) decides — so "fluent German" is required while "German is a
    plus" is optional, and a bare "German market" / "our Berlin office" (no
    marker) stays neutral. A requirement marker can no longer leak across a
    clause boundary onto the next language (LANG-001 fix round).
    Returns (required, optional, conflicts, evidence, required_at) — dicts
    code → snippet, conflicts = sorted codes, required_at = {(code, start)} for
    every occurrence judged required (the or-group logic reads it)."""
    required, optional = {}, {}
    conflicts = []
    evidence = {}
    required_at = set()
    for code, pat in _LANG_NAME_PATTERNS.items():
        for m in re.finditer(pat, folded_text):
            a, b = _clause_window(folded_text, m.start(), m.end())
            window = folded_text[a:b]
            center = m.start() - a

            def dist(pos):
                return abs(pos - center)

            neg = _closest(_OPT_NEGATION, window)
            req_pos = _closest(_REQ_STRONG, window)
            if req_pos is None:
                weak_pos = _closest(_REQ_WEAK, window)
                if weak_pos is not None and _KNOWLEDGE_NOUN.search(window):
                    req_pos = weak_pos
            opt_pos = _closest(_OPT_STRONG, window)

            kind = None
            if neg is not None:
                kind = "optional"
            else:
                would_be = _OPT_WOULD_BE_RE.search(window, center)
                if would_be is not None and would_be.start() - center <= _WOULD_BE_LIMIT:
                    kind = "optional"
                elif req_pos is not None and opt_pos is not None:
                    kind = "required" if dist(req_pos) <= dist(opt_pos) else "optional"
                elif req_pos is not None:
                    kind = "required"
                elif opt_pos is not None:
                    kind = "optional"

            raw_a = max(0, m.start() - 30)
            raw_b = min(len(folded_text), m.end() + 60)
            snippet = re.sub(r"\s+", " ", folded_text[raw_a:raw_b]).strip()
            if snippet and len(snippet) > 80:
                snippet = snippet[:77] + "..."

            if kind and code not in evidence:
                evidence[code] = snippet
            if kind == "required":
                required_at.add((code, m.start()))
                if code in optional and code not in required:
                    conflicts.append(code)
                required[code] = snippet
            elif kind == "optional":
                if code in required:
                    conflicts.append(code)
                optional[code] = snippet
    return required, optional, sorted(set(conflicts)), evidence, required_at


def _name(code):
    return _LANG_NAMES.get(code, code)


def _quote(snippet):
    return '"{}"'.format(snippet) if snippet else ""


def evaluate(text, allowed):
    """The LANG-001 verdict for one job description."""
    allowed = [c for c in dict.fromkeys(a.strip().lower() for a in allowed) if c]
    post, second, confidence, n_words = detect_post_language(text)
    folded = fold(text)
    required, optional, conflicts, evidence, required_at = classify_languages(folded)

    # or-groups: any-of alternatives ("German or English") — one group, satisfied
    # when ANY member is allowed. Only occurrences judged required INSIDE the run
    # count, so a requirement stated elsewhere ("bilingual posting (English &
    # German)") stays a plain individual requirement. A code that is required
    # both inside a group and on its own stays in required_languages too.
    groups = []
    covered = set()
    for hits, conjs in _find_or_runs(folded):
        if not any(w in conjs for w in _OR_CONJ_WORDS):
            continue
        members, positions = [], []
        for start, code in hits:
            if (code, start) in required_at:
                if code not in members:
                    members.append(code)
                positions.append((code, start))
        if len(members) >= 2:
            groups.append(members)
            covered.update(positions)
    group_codes = set(c for g in groups for c in g)
    plain = [c for c in sorted(required)
             if any((c, s) not in covered for (cc, s) in required_at if cc == c)]

    result = {
        "post_language": post if n_words else None,
        "confidence": confidence,
    }
    if second:
        result["post_language_secondary"] = second
    result.update({
        "required_languages": plain,
        "required_any": groups,
        "optional_languages": sorted(optional),
        "allowed": list(allowed),
        "verdict": None,
        "reason": "",
    })

    post_name = _name(post) if post else "?"
    missing = [c for c in plain if c not in allowed]
    unsatisfied = [g for g in groups if not any(c in allowed for c in g)]

    if not allowed:
        result["verdict"] = "pass"
        result["reason"] = (
            "posting_languages not set - no language filter (post: {}, required: {})".format(
                post_name, ", ".join(_name(c) for c in plain) or "none")
        )
    elif n_words < 30:
        result["verdict"] = "unclear"
        result["reason"] = (
            "text too short to judge ({} words); best guess post in {}".format(
                n_words, post_name))
    elif total_hits_too_low(text):
        result["verdict"] = "unclear"
        result["reason"] = (
            "post language uncertain (best guess {} at {} - too few function words)".format(
                post_name, confidence))
    elif confidence < 0.55:
        result["verdict"] = "unclear"
        result["reason"] = (
            "post language uncertain (best guess {} at {}; second {})".format(
                post_name, confidence, _name(second) or "n/a"))
    elif conflicts:
        parts = []
        for c in conflicts:
            req_ev = _quote(required.get(c, ""))
            opt_ev = _quote(optional.get(c, ""))
            parts.append("{} (required {} / nice-to-have {})".format(
                _name(c), req_ev or "?", opt_ev or "?"))
        result["verdict"] = "unclear"
        result["reason"] = "conflicting signals: " + "; ".join(parts)
    elif post not in allowed:
        result["verdict"] = "skip"
        result["reason"] = "post in {} not in allowed [{}]".format(
            post_name, ", ".join(allowed))
    elif missing:
        ev = _quote(evidence.get(missing[0], ""))
        result["verdict"] = "skip"
        result["reason"] = (
            "post in {} requires {} ({}), which is not in allowed [{}]".format(
                post_name, _name(missing[0]), ev, ", ".join(allowed)))
    elif unsatisfied:
        result["verdict"] = "skip"
        result["reason"] = (
            "post in {} requires one of {}, but none of them is in allowed [{}]".format(
                post_name, _fmt_group(unsatisfied[0]), ", ".join(allowed)))
    elif groups:
        result["verdict"] = "pass"
        result["reason"] = (
            "post in {}; required languages {} all in allowed [{}]; "
            "any-of group {} satisfied".format(
                post_name,
                ", ".join(_name(c) for c in plain) or "none",
                ", ".join(allowed),
                "; ".join(_fmt_group(g) for g in groups)))
    else:
        result["verdict"] = "pass"
        result["reason"] = (
            "post in {}; required languages {} all in allowed [{}]".format(
                post_name,
                ", ".join(_name(c) for c in sorted(required)) or "none",
                ", ".join(allowed)))
    return result


def total_hits_too_low(text):
    """Too few stopword hits overall for any detection to mean anything."""
    words = tokenize(text)
    hits = sum(1 for w in words if any(w in STOPWORDS[l] for l in SCORED_LANGS))
    return hits < 5


# --- profile.yaml default (--allowed omitted): tiny regex, no YAML library ------

_JOB_SEARCH_RE = re.compile(r"^(\s*)job_search\s*:")
_POSTING_LANG_RE = re.compile(
    r"^(\s*)posting_languages\s*:\s*(?:\[([^\]]*)\])?\s*(?:#.*)?$")
_BLOCK_ITEM_RE = re.compile(r"^\s*-\s*(\S+)\s*(?:#.*)?$")


def read_posting_languages(path):
    """job_search.posting_languages from profile.yaml without a YAML library.

    Handles the two shapes render_templates.py / profile_io.py write — flow
    `posting_languages: [en, de]` and block style — plus comments; anything
    else (missing key, other shapes) = [] = no filter."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return []
    start, base = None, -1
    for i, ln in enumerate(lines):
        if ln.lstrip().startswith("#"):
            continue
        m = _JOB_SEARCH_RE.match(ln)
        if m:
            start, base = i, len(m.group(1))
            break
    if start is None:
        return []
    for i in range(start + 1, len(lines)):
        ln = lines[i]
        if not ln.strip() or ln.strip().startswith("#"):
            continue
        indent = len(ln) - len(ln.lstrip())
        if indent <= base:
            break  # left the job_search block
        m = _POSTING_LANG_RE.match(ln)
        if not m:
            continue
        if m.group(2) is not None:
            items = [x.strip().strip("\"'").lower() for x in m.group(2).split(",")]
            return [x for x in items if x]
        codes = []
        for l2 in lines[i + 1:]:
            if not l2.strip() or l2.strip().startswith("#"):
                continue
            ind2 = len(l2) - len(l2.lstrip())
            m2 = _BLOCK_ITEM_RE.match(l2)
            # A dash at the key's own indent is still an item: that is how the app
            # saves lists.
            if ind2 < len(m.group(1)) or (ind2 == len(m.group(1)) and not m2):
                break
            if m2:
                codes.append(m2.group(1).strip("\"'").lower())
        return codes
    return []


def resolve_profile_path(explicit):
    if explicit:
        return explicit
    data_root = os.environ.get("JOBAPPLY_DATA")
    if data_root:
        return os.path.join(data_root, "profile.yaml")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "profile.yaml")


def parse_allowed(raw):
    codes = []
    for chunk in raw:
        for tok in re.split(r"[,\s]+", chunk):
            tok = tok.strip().lower()
            if tok:
                codes.append(tok)
    return list(dict.fromkeys(codes))


# --- the per-job stamp (LIVE-001 shared contract routine<->rails, 2026-12-13) ---
# `--job-id <id>` writes the SAME JSON to <data root>/output/lang_checks/<id>.json
# (data root = $JOBAPPLY_DATA, else this script's dir = the engine folder — the same
# resolution every engine helper uses). rails' guard refuses an APPLY START / an
# applications INSERT for a job without this stamp when posting_languages is set, and
# denies on verdict=skip — so the wrapper exports the setting as JOBAPPLY_POSTING_LANGUAGES
# and the routine's language step MUST pass --job-id for every job it evaluates.


def sanitize_job_id(raw):
    """Keep digits/letters/-/_ only — a job_id is a filename stem; anything else
    (URL fragments, path separators) becomes an underscore."""
    return re.sub(r"[^A-Za-z0-9_-]+", "_", (raw or "").strip())


def lang_checks_dir():
    base = os.environ.get("JOBAPPLY_DATA") or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "output", "lang_checks")


def write_stamp(path, payload):
    """Atomic: write a sibling temp file, then os.replace over the target."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "{}.tmp.{}".format(path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="LANG-001 language gate: post language + required languages "
                    "vs job_search.posting_languages. Prints ONE JSON line.")
    ap.add_argument("--jd-file", default=None,
                    help="file holding the FULL job-description text (the same "
                         "temp-file convention as the writer's --jd-file; required "
                         "unless --print-allowed)")
    ap.add_argument("--allowed", default=None,
                    help="allowed language codes, comma/space separated "
                         "(default: profile.yaml job_search.posting_languages; "
                         "empty/unset = no filter)")
    ap.add_argument("--profile", default=None,
                    help="profile.yaml path for the --allowed default "
                         "(default: $JOBAPPLY_DATA/profile.yaml, else this "
                         "script's dir — the bind_user.sh shadow link)")
    ap.add_argument("--print-allowed", action="store_true",
                    help="print the resolved allowed codes (comma-separated) and "
                         "exit — the wrapper's reader for job_search.posting_languages "
                         "(no --jd-file needed)")
    ap.add_argument("--job-id", default=None,
                    help="write the SAME JSON as a stamp to "
                         "<data root>/output/lang_checks/<id>.json (the guard refuses "
                         "APPLY START without it); id sanitized to digits/letters/-/_")
    ap.add_argument("--decide", default=None, choices=("pass", "skip"),
                    help="record the worker's own decision on an UNCLEAR verdict: "
                         "rewrites the stamp with verdict_worker + why, keeping the "
                         "original verdict (needs --job-id and --why)")
    ap.add_argument("--why", default=None,
                    help="one-line reason that goes with --decide")
    args = ap.parse_args(argv)

    if args.print_allowed:
        print(",".join(read_posting_languages(resolve_profile_path(args.profile))))
        return 0
    if not args.jd_file:
        ap.error("--jd-file is required (unless --print-allowed)")
    if args.decide and not args.job_id:
        ap.error("--decide needs --job-id (it annotates that job's stamp)")
    if bool(args.decide) != bool(args.why):
        ap.error("--decide and --why go together")

    try:
        with open(args.jd_file, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as exc:
        sys.stderr.write("ERROR: cannot read --jd-file {}: {}\n".format(
            args.jd_file, exc))
        return 2

    if args.allowed is not None:
        allowed = parse_allowed([args.allowed])
    else:
        allowed = read_posting_languages(resolve_profile_path(args.profile))

    result = evaluate(text, allowed)
    if args.decide:
        # LIVE-001: the worker decided an unclear verdict itself — its decision rides
        # ALONGSIDE the helper's verdict (never replaces it), so the guard can still see
        # what the deterministic helper said.
        result["verdict_worker"] = args.decide
        result["why"] = args.why
    if args.job_id:
        job_id = sanitize_job_id(args.job_id)
        if not job_id:
            sys.stderr.write("ERROR: --job-id is empty after sanitization\n")
            return 2
        try:
            write_stamp(os.path.join(lang_checks_dir(), "{}.json".format(job_id)), result)
        except OSError as exc:
            sys.stderr.write("ERROR: cannot write the language stamp for {}: {}\n".format(
                job_id, exc))
            return 1

    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
