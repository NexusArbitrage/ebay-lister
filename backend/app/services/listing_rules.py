"""Deterministic listing-copy guardrails (PLAN.md §5.3, P4).

The model is told the rules, but this module is what makes them true. It is deliberately
free of FastAPI, SQLAlchemy and provider imports so the same functions can run in the AI
pipeline, a ``PATCH`` handler and the approval gate.

The split is:

* **Sanitising** — :func:`sanitize_listing_copy` rewrites model output (US spellings to
  British English, markdown and emoji to plain text, banned words, condition claims,
  packaging promises, a Condition section nobody asked for, and the bare product-code
  footer).
* **Validation** — :func:`listing_copy_errors` returns ``{field: message}`` for a human edit.
  A manual edit is never silently rewritten: the operator is told which term to remove.
* **Facts** — :func:`notes_report_flaw` decides whether the optional flaw section may exist,
  using the seller's own notes (the only flaw source a draft actually has).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

#: ``app_settings`` key holding the structured SEO rules.
SEO_RULES_KEY = "listing.seo_rules"

#: eBay's title ceiling. ``title_max_chars`` may lower it but never raise it.
TITLE_HARD_LIMIT: Final = 80

DEFAULT_TITLE_MAX_CHARS: Final = TITLE_HARD_LIMIT

#: Never removable through Settings: these are the legal/trust floor, not a preference.
HARD_BANNED_WORDS: Final = ("rep", "reps", "replica", "replicas")
#: Condition claims. ``used`` is handled separately so "used for storage" survives.
CONDITION_WORDS: Final = (
    "brand new",
    "new with tags",
    "new without tags",
    "like new",
    "pre-owned",
    "preowned",
    "pre-loved",
    "preloved",
    "excellent condition",
    "great condition",
    "good condition",
    "very good condition",
    "mint condition",
    "flawless",
    "gently used",
    "barely used",
    "bnib",
    "bnwt",
)

#: Packaging promises. Whole-word matching protects ``gearbox``/``toolbox``/``soundbox``;
#: ``box set`` is a product type, not packaging, so it is excluded explicitly.
PACKAGING_WORDS: Final = (
    "box",
    "boxes",
    "boxed",
    "unboxed",
    "packaging",
    "polybag",
    "polybags",
    "shrinkwrap",
    "shrink-wrap",
    "blister pack",
    "blister packs",
)

#: Notes are free text. These are the words that mean "there is a real flaw here".
FLAW_TERMS: Final = (
    "flaw",
    "flaws",
    "scratch",
    "scratches",
    "scratched",
    "scuff",
    "scuffs",
    "scuffed",
    "stain",
    "stains",
    "stained",
    "mark",
    "marks",
    "marked",
    "wear",
    "worn",
    "hole",
    "holes",
    "tear",
    "tears",
    "ripped",
    "rip",
    "rips",
    "crack",
    "cracks",
    "cracked",
    "chip",
    "chips",
    "chipped",
    "dent",
    "dents",
    "dented",
    "missing",
    "repair",
    "repairs",
    "repaired",
    "faded",
    "fading",
    "discoloured",
    "discolored",
    "discoloration",
    "discolouration",
    "damage",
    "damaged",
    "broken",
    "loose",
    "frayed",
    "fraying",
    "pilling",
    "odour",
    "odor",
    "smoke",
    "rust",
    "rusty",
    "bent",
    "crease",
    "creases",
    "creased",
)

#: American spellings the model still reaches for, mapped to British English. Whole-word
#: matching with case kept, so "Color" becomes "Colour" and "COLOR" becomes "COLOUR".
UK_SPELLING: Final[dict[str, str]] = {
    "airplane": "aeroplane",
    "aluminum": "aluminium",
    "artifact": "artefact",
    "artifacts": "artefacts",
    "catalog": "catalogue",
    "catalogs": "catalogues",
    "center": "centre",
    "centers": "centres",
    "centered": "centred",
    "centimeter": "centimetre",
    "centimeters": "centimetres",
    "color": "colour",
    "colors": "colours",
    "colored": "coloured",
    "coloring": "colouring",
    "cozy": "cosy",
    "defense": "defence",
    "favorite": "favourite",
    "favorites": "favourites",
    "fiber": "fibre",
    "fibers": "fibres",
    "fiberglass": "fibreglass",
    "gray": "grey",
    "grays": "greys",
    "jewelry": "jewellery",
    "labeled": "labelled",
    "labeling": "labelling",
    "liter": "litre",
    "liters": "litres",
    "millimeter": "millimetre",
    "millimeters": "millimetres",
    "modeled": "modelled",
    "modeling": "modelling",
    "mold": "mould",
    "molds": "moulds",
    "molded": "moulded",
    "mustache": "moustache",
    "neighbor": "neighbour",
    "neighbors": "neighbours",
    "organize": "organise",
    "organized": "organised",
    "organizing": "organising",
    "pajama": "pyjama",
    "pajamas": "pyjamas",
    "plow": "plough",
    "smolder": "smoulder",
    "specialty": "speciality",
    "theater": "theatre",
    "tire": "tyre",
    "tires": "tyres",
    "traveled": "travelled",
    "traveling": "travelling",
    "woolen": "woollen",
}

#: Canonical rule set. A missing/partial ``listing.seo_rules`` row falls back here.
DEFAULT_SEO_RULES: dict[str, Any] = {
    "title_max_chars": DEFAULT_TITLE_MAX_CHARS,
    "seo_optimize": True,
    "forbid_box_mentions": True,
    "forbid_condition_words_in_description": True,
    "omit_condition_section_unless_flawed": True,
    "banned_words": ["rep", "replica"],
    "append_bare_product_code": True,
}

_BOOL_RULES: Final = (
    "seo_optimize",
    "forbid_box_mentions",
    "forbid_condition_words_in_description",
    "omit_condition_section_unless_flawed",
    "append_bare_product_code",
)

#: Error code for a manual edit that would publish copy the guardrails forbid.
LISTING_COPY_INVALID_CODE: Final = "LISTING_COPY_INVALID"

MSG_BANNED: Final = 'Remove the banned term "{term}" from the {label}.'
MSG_CONDITION: Final = 'Remove the condition wording "{term}" — the condition is chosen separately.'
MSG_PACKAGING: Final = (
    'Remove the packaging reference "{term}" — never promise the box or packaging.'
)
MSG_SECTION: Final = (
    "Remove the Condition/Flaw section; it is only allowed when the seller notes describe a "
    "real flaw."
)
MSG_DESCRIPTION_MISSING: Final = "A description is required."
MSG_PRODUCT_CODE_FOOTER: Final = 'The description must end with the bare product code "{code}".'

#: Schema-safe stand-ins when every word of a model draft was removed by a guardrail. They are
#: deliberately neutral: better a clearly incomplete draft than smuggling the removed copy back.
FALLBACK_TITLE: Final = "Item"
FALLBACK_DESCRIPTION: Final = "See photos for details."

_SPACE_TIDY_RE = re.compile(r"[ \t]{2,}")
_SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([,.;:!?])")
_MULTI_BLANK_RE = re.compile(r"\n{3,}")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")

_UK_SPELLING_RE = re.compile(
    r"\b(?:" + "|".join(sorted(UK_SPELLING, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)
#: Emoji, pictographs, dingbats, arrows, variation selectors and keycap joiners.
_EMOJI_RE = re.compile(
    "["
    "\U0001f000-\U0001faff"
    "\U00002600-\U000027bf"
    "\U00002190-\U000021ff"
    "\U00002b00-\U00002bff"
    "\U0000fe00-\U0000fe0f"
    "\u200d\u20e3"
    "]"
)
_MD_HEADING_RE = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]*", re.MULTILINE)
_MD_BULLET_RE = re.compile(r"^[ \t]*[*+\u2022][ \t]+", re.MULTILINE)
_MD_EMPHASIS_RE = re.compile(r"\*\*|__|~~|`+")
_MD_UNDERSCORE_EDGE_RE = re.compile(r"(?<![A-Za-z0-9])_+|_+(?![A-Za-z0-9])")

_FLAW_NOUN = (
    r"(?:flaws?|defects?|damage|marks?|scratches?|stains?|wear|tears?|holes?|cracks?|"
    r"repairs?|signs?\s+of\s+wear)"
)
_NEGATED_FLAW_RE = re.compile(
    r"\b(?:no|without|zero|free of|none of(?: the)?)\s+"
    r"(?:any\s+|obvious\s+|visible\s+|real\s+|major\s+)?"
    + _FLAW_NOUN
    + r"(?:\s*(?:,|or|and)\s*"
    + _FLAW_NOUN
    + r")*",
    re.IGNORECASE,
)
_FLAW_RE = re.compile(
    r"\b(?:"
    + "|".join(re.escape(term) for term in sorted(FLAW_TERMS, key=len, reverse=True))
    + r")\b",
    re.IGNORECASE,
)

_CONDITION_ALTERNATIVES = [
    re.escape(word) + r"\b"
    for word in sorted(CONDITION_WORDS, key=len, reverse=True)
    if word != "used"
]
#: ``used`` as a condition claim, but not "used for storage" / "used by the previous owner".
_CONDITION_ALTERNATIVES.append(r"used\b(?!\s+(?:for|to|as|by|in|on|with)\b)")
_CONDITION_RE = re.compile(r"\b(?:" + "|".join(_CONDITION_ALTERNATIVES) + r")", re.IGNORECASE)

#: ``box set`` is a product type (a boxed DVD set), not a packaging promise.
_PACKAGING_RE = re.compile(
    r"\b(?:box(?:es)?\b(?!\s+sets?\b)|boxed\b(?!\s+sets?\b)|unboxed\b|packaging\b|polybags?\b|"
    r"shrinkwrap\b|shrink-wrap\b|blister\s+packs?\b)",
    re.IGNORECASE,
)

_SECTION_HEADING_RE = re.compile(
    r"^\s*(?:[-*]\s*)?"
    r"(?P<name>condition(?:\s+(?:notes?|details?))?|flaws?|imperfections?|defects?|wear|"
    r"signs?\s+of\s+wear)"
    r"\s*(?::\s*(?P<inline>.*))?$",
    re.IGNORECASE,
)

_STOPWORDS: Final = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "but",
        "by",
        "for",
        "from",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "some",
        "that",
        "the",
        "this",
        "to",
        "very",
        "was",
        "were",
        "with",
    }
)

def normalise_seo_rules(value: Any) -> dict[str, Any]:
    """Merge a stored ``listing.seo_rules`` value over :data:`DEFAULT_SEO_RULES`.

    Stored JSON is user-editable, so every field is coerced defensively: a missing or
    malformed key falls back to its default instead of breaking a generation.
    """
    rules = dict(DEFAULT_SEO_RULES)
    if not isinstance(value, dict):
        return rules

    title_max = value.get("title_max_chars", rules["title_max_chars"])
    if isinstance(title_max, int) and not isinstance(title_max, bool):
        rules["title_max_chars"] = max(20, min(title_max, TITLE_HARD_LIMIT))

    for key in _BOOL_RULES:
        raw = value.get(key)
        if isinstance(raw, bool):
            rules[key] = raw

    banned = value.get("banned_words")
    if isinstance(banned, list):
        rules["banned_words"] = [str(word).strip().lower() for word in banned if str(word).strip()]

    return rules


def effective_banned_words(rules: Mapping[str, Any]) -> list[str]:
    """Stored banned words plus the non-negotiable ones, de-duplicated and ordered.

    Custom words come first so the prompt/settings shows what the owner added, followed by the
    canonical hard floor. The hard floor is always last but never absent.
    """
    stored = rules.get("banned_words")
    extras: list[str] = []
    if isinstance(stored, (list, tuple, set)):
        hard = set(HARD_BANNED_WORDS)
        extras.extend(
            str(word).strip().lower()
            for word in stored
            if str(word).strip() and str(word).strip().lower() not in hard
        )
    words = extras + list(HARD_BANNED_WORDS)
    return list(dict.fromkeys(word for word in words if word))


@dataclass(frozen=True, slots=True)
class ListingCopy:
    """One sanitised copy payload."""

    title: str
    description: str
    brand: str | None
    item_specifics: dict[str, str]


def notes_report_flaw(notes: str | None) -> bool:
    """``True`` when the seller's notes name a real flaw (negations excluded)."""
    if not notes or not notes.strip():
        return False
    without_negations = _NEGATED_FLAW_RE.sub("", notes)
    return _FLAW_RE.search(without_negations) is not None


def _banned_pattern(banned_words: list[str]) -> re.Pattern[str] | None:
    words = [word for word in banned_words if word]
    if not words:
        return None
    alternation = "|".join(re.escape(word) for word in sorted(words, key=len, reverse=True))
    return re.compile(rf"\b(?:{alternation})\b", re.IGNORECASE)


def _first_match(pattern: re.Pattern[str] | None, text: str) -> str | None:
    if not pattern or not text:
        return None
    match = pattern.search(text)
    return match.group(0) if match else None


def _strip_banned(text: str, pattern: re.Pattern[str] | None) -> str:
    """Remove whole-word matches, then repair the whitespace the removal left behind."""
    if not pattern or not text:
        return text
    cleaned = pattern.sub("", text)
    cleaned = _SPACE_TIDY_RE.sub(" ", cleaned)
    cleaned = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", cleaned)
    return cleaned.strip()


def _clamp_title(title: str, limit: int) -> str:
    """Trim to ``limit`` on a word boundary so the title never ends mid-word."""
    collapsed = " ".join(title.split())
    if len(collapsed) <= limit:
        return collapsed
    cut = collapsed[:limit]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" -,:;.!?")


def _tidy(text: str) -> str:
    text = _MULTI_BLANK_RE.sub("\n\n", text)
    lines = [line.rstrip() for line in text.splitlines()]
    return "\n".join(lines).strip()


def apply_uk_spelling(text: str) -> str:
    """Rewrite American spellings in *text* to British English, keeping the original case."""
    if not text:
        return text

    def replace(match: re.Match[str]) -> str:
        source = match.group(0)
        british = UK_SPELLING[source.lower()]
        if source.isupper():
            return british.upper()
        if source[0].isupper():
            return british[0].upper() + british[1:]
        return british

    return _UK_SPELLING_RE.sub(replace, text)


def strip_markdown_and_emoji(text: str) -> str:
    """Turn light markdown and emoji into the plain text eBay renders literally.

    ``- `` bullet lines are kept (they are plain text); headings lose their ``#``, emphasis
    loses its ``**``/``__``/backticks, ``*``/``+``/``•`` bullets become ``- `` and emoji are
    dropped.
    """
    if not text:
        return text
    cleaned = _MD_HEADING_RE.sub("", text)
    cleaned = _MD_BULLET_RE.sub("- ", cleaned)
    cleaned = _MD_EMPHASIS_RE.sub("", cleaned)
    cleaned = cleaned.replace("*", "")
    cleaned = _MD_UNDERSCORE_EDGE_RE.sub("", cleaned)
    cleaned = _EMOJI_RE.sub("", cleaned)
    # Stripping symbols and emoji can leave double spaces or a space before punctuation.
    cleaned = _SPACE_TIDY_RE.sub(" ", cleaned)
    cleaned = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", cleaned)
    return _tidy(cleaned)


def tidy_listing_copy(text: str) -> str:
    """Plain-text and British-English tidy for model-written copy (never for manual edits)."""
    return apply_uk_spelling(strip_markdown_and_emoji(text or ""))


def _meaningful_words(text: str) -> int:
    return sum(
        1
        for word in re.findall(r"[A-Za-z0-9']+", text)
        if word.lower() not in _STOPWORDS
    )


def _section_heading(line: str) -> re.Match[str] | None:
    probe = line.strip().replace("**", "").strip()
    return _SECTION_HEADING_RE.match(probe)


def has_condition_section(description: str) -> bool:
    """``True`` when the description contains a Condition/Flaw heading."""
    return any(_section_heading(line) is not None for line in (description or "").splitlines())


def strip_condition_sections(description: str) -> str:
    """Drop a Condition/Flaw heading and the paragraph that follows it."""
    lines = (description or "").splitlines()
    kept: list[str] = []
    index = 0
    while index < len(lines):
        if _section_heading(lines[index]) is None:
            kept.append(lines[index])
            index += 1
            continue

        index += 1
        while index < len(lines) and not lines[index].strip():
            index += 1
        while index < len(lines) and lines[index].strip():
            index += 1
        # Collapse the hole, but never merge two paragraphs that were already separated.
        if kept and kept[-1].strip():
            kept.append("")
    return _tidy("\n".join(kept))


def strip_condition_words(text: str) -> str:
    """Remove condition claims while keeping any useful flaw detail in the sentence."""
    if not text or not _CONDITION_RE.search(text):
        return text

    lines: list[str] = []
    for line in text.splitlines():
        if not line.strip():
            lines.append("")
            continue

        kept: list[str] = []
        for sentence in _SENTENCE_SPLIT_RE.split(line):
            if _CONDITION_RE.search(sentence) is None:
                kept.append(sentence)
                continue
            candidate = _strip_banned(sentence, _CONDITION_RE)
            candidate = re.sub(
                r"^(?:[\s,;:.\-]|\b(?:and|but|with|in|the|a|an)\b)+", "", candidate
            ).strip()
            # "This is brand new." becomes "This is." — drop it. A real flaw detail survives.
            if _meaningful_words(candidate) >= 2:
                kept.append(candidate)
        lines.append(" ".join(kept))
    return _tidy("\n".join(lines))


def strip_packaging_sentences(text: str) -> str:
    """Drop sentences that promise a box, packaging, bag or similar."""
    if not text or not _PACKAGING_RE.search(text):
        return text

    lines: list[str] = []
    for line in text.splitlines():
        if not line.strip():
            lines.append("")
            continue
        kept = [
            sentence
            for sentence in _SENTENCE_SPLIT_RE.split(line)
            if _PACKAGING_RE.search(sentence) is None
        ]
        lines.append(" ".join(kept))
    return _tidy("\n".join(lines))


def _code_mention_re(code: str) -> re.Pattern[str]:
    return re.compile(rf"(?<!\w){re.escape(code)}(?!\w)", re.IGNORECASE)


def _labelled_code_line_re(code: str) -> re.Pattern[str]:
    """A labelled line (``Product code: X``) that contains *this* code, not any code."""
    return re.compile(
        rf"(?im)^[^\n]*\b(?:product|item|model|mpn|part)\s*(?:code|number|no\.?)\b"
        rf"[^\n]*{re.escape(code)}[^\n]*$"
    )


def _drop_trailing_code(description: str, code: str) -> str:
    lines = description.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and lines[-1].strip().lower() == code.lower():
        lines.pop()
    return "\n".join(lines).strip()


def sync_product_code(
    description: str,
    previous_code: str | None,
    new_code: str | None,
    *,
    enabled: bool = True,
) -> str:
    """Keep exactly one bare copy of the current product code at the bottom.

    A labelled mention of a *different* code is an MPN the model found on the item, so it is
    left alone. The footer is removed when the code is cleared and replaced when it changes.
    """
    body = description or ""
    if not enabled:
        return body

    codes = [code.strip() for code in (previous_code, new_code) if code and code.strip()]
    for code in dict.fromkeys(codes):
        body = _labelled_code_line_re(code).sub("", body)
        body = _drop_trailing_code(body, code)
    body = _tidy(body)

    code = (new_code or "").strip()
    if not code:
        return body
    return f"{body}\n\n{code}" if body else code


def strip_product_code_from_title(title: str, product_code: str | None) -> str:
    code = (product_code or "").strip()
    if not code:
        return title
    return _tidy(_code_mention_re(code).sub("", title))


def sanitize_listing_copy(
    *,
    title: str,
    description: str,
    brand: str | None,
    item_specifics: Mapping[str, str] | None,
    seo_rules: Mapping[str, Any],
    notes: str | None,
    product_code: str | None,
    previous_code: str | None = None,
) -> ListingCopy:
    """Apply every deterministic guardrail to model output.

    This is the only place that silently rewrites copy. Manual edits go through
    :func:`listing_copy_errors` instead, so a human is never surprised by disappearing text.
    """
    rules = normalise_seo_rules(dict(seo_rules))
    banned = _banned_pattern(effective_banned_words(rules))
    has_flaw = notes_report_flaw(notes)
    code = (product_code or "").strip()

    # Tidy runs before the banned/condition/code passes so a bare product-code footer stays
    # the last line and no markdown characters hide a banned word.
    cleaned_description = _strip_banned(tidy_listing_copy(description or ""), banned)
    if rules["omit_condition_section_unless_flawed"] and not has_flaw:
        cleaned_description = strip_condition_sections(cleaned_description)
    if rules["forbid_condition_words_in_description"]:
        cleaned_description = strip_condition_words(cleaned_description)
    if rules["forbid_box_mentions"]:
        cleaned_description = strip_packaging_sentences(cleaned_description)
    if rules["append_bare_product_code"] and (code or (previous_code or "").strip()):
        cleaned_description = sync_product_code(
            cleaned_description, previous_code, code, enabled=True
        )

    cleaned_title = _strip_banned(tidy_listing_copy(title or ""), banned)
    if rules["append_bare_product_code"]:
        cleaned_title = strip_product_code_from_title(cleaned_title, code)
    # Never fall back to the original here: if every word was a guardrail violation, the neutral
    # FALLBACK_TITLE below is safer than smuggling the banned text through.
    cleaned_title = _clamp_title(cleaned_title, rules["title_max_chars"])

    cleaned_brand = brand
    if cleaned_brand is not None:
        cleaned_brand = _strip_banned(cleaned_brand, banned).strip(" -,") or None

    condition_pattern = _CONDITION_RE if rules["forbid_condition_words_in_description"] else None
    specifics: dict[str, str] = {}
    for name, value in (item_specifics or {}).items():
        aspect = str(name).strip()
        text = _strip_banned(str(value or ""), banned).strip()
        if condition_pattern is not None:
            text = _strip_banned(text, condition_pattern).strip()
        if aspect and text:
            specifics[aspect] = text

    return ListingCopy(
        # A fallback is only for the pathological "every word was removed" draft. It must never
        # be the original text, or the guardrails would put back exactly what they stripped.
        title=cleaned_title or FALLBACK_TITLE,
        description=cleaned_description.strip() or FALLBACK_DESCRIPTION,
        brand=cleaned_brand,
        item_specifics=specifics,
    )


def _merge_message(errors: dict[str, str], field: str, message: str) -> None:
    existing = errors.get(field)
    errors[field] = f"{existing} {message}" if existing else message


def listing_copy_errors(
    *,
    title: str,
    description: str,
    brand: str | None,
    item_specifics: Mapping[str, str] | None,
    seo_rules: Mapping[str, Any],
    notes: str | None,
    product_code: str | None = None,
    require_product_code_footer: bool = False,
    require_description: bool = True,
) -> dict[str, str]:
    """``{field: message}`` for copy a human edit must fix before it can be saved/approved.

    ``require_description=False`` is for a partial edit that does not write the description
    (notes, bin, cost…): a draft that has never carried copy stays saveable for its metadata.
    Approve and publishing keep the default and still demand a description. The rest of the
    record is validated either way, so a banned term or an unjustified Condition section is
    still refused on a metadata-only save.
    """
    rules = normalise_seo_rules(dict(seo_rules))
    banned = _banned_pattern(effective_banned_words(rules))
    errors: dict[str, str] = {}

    term = _first_match(banned, title or "")
    if term is not None:
        _merge_message(errors, "title", MSG_BANNED.format(term=term, label="title"))

    if not (description or "").strip():
        if require_description:
            errors["description"] = MSG_DESCRIPTION_MISSING
    else:
        term = _first_match(banned, description)
        if term is not None:
            _merge_message(
                errors, "description", MSG_BANNED.format(term=term, label="description")
            )
        if (
            rules["omit_condition_section_unless_flawed"]
            and not notes_report_flaw(notes)
            and has_condition_section(description)
        ):
            _merge_message(errors, "description", MSG_SECTION)
        if rules["forbid_condition_words_in_description"]:
            term = _first_match(_CONDITION_RE, description)
            if term is not None:
                _merge_message(errors, "description", MSG_CONDITION.format(term=term))
        if rules["forbid_box_mentions"]:
            term = _first_match(_PACKAGING_RE, description)
            if term is not None:
                _merge_message(errors, "description", MSG_PACKAGING.format(term=term))

    term = _first_match(banned, brand or "")
    if term is not None:
        _merge_message(errors, "brand", MSG_BANNED.format(term=term, label="brand"))

    condition_pattern = _CONDITION_RE if rules["forbid_condition_words_in_description"] else None
    for name, value in (item_specifics or {}).items():
        text = str(value or "")
        term = _first_match(banned, text) or _first_match(condition_pattern, text)
        if term is not None:
            _merge_message(
                errors,
                "item_specifics",
                MSG_BANNED.format(term=term, label=f'item specific "{name}"'),
            )

    code = (product_code or "").strip()
    if (
        require_product_code_footer
        and code
        and rules["append_bare_product_code"]
        and (description or "").strip()
    ):
        last_line = next(
            (line.strip() for line in reversed(description.splitlines()) if line.strip()), ""
        )
        if last_line.lower() != code.lower():
            _merge_message(errors, "description", MSG_PRODUCT_CODE_FOOTER.format(code=code))

    return errors


__all__ = [
    "CONDITION_WORDS",
    "DEFAULT_SEO_RULES",
    "DEFAULT_TITLE_MAX_CHARS",
    "HARD_BANNED_WORDS",
    "LISTING_COPY_INVALID_CODE",
    "ListingCopy",
    "MSG_BANNED",
    "MSG_CONDITION",
    "MSG_DESCRIPTION_MISSING",
    "MSG_PACKAGING",
    "MSG_PRODUCT_CODE_FOOTER",
    "MSG_SECTION",
    "PACKAGING_WORDS",
    "SEO_RULES_KEY",
    "TITLE_HARD_LIMIT",
    "UK_SPELLING",
    "apply_uk_spelling",
    "effective_banned_words",
    "has_condition_section",
    "listing_copy_errors",
    "normalise_seo_rules",
    "notes_report_flaw",
    "sanitize_listing_copy",
    "strip_condition_sections",
    "strip_condition_words",
    "strip_markdown_and_emoji",
    "strip_packaging_sentences",
    "strip_product_code_from_title",
    "sync_product_code",
    "tidy_listing_copy",
]

