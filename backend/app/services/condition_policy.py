"""Which eBay condition grade a draft gets: the notes decide, everything else defaults to Used.

PLAN.md §5 / D17. The Vision model reads photos and a camera cannot prove an item is new, so the
condition is *policy*, not a suggestion:

* the **seller's notes** are the only source allowed to say the item is new — ``new``, ``brand
  new``, ``sealed``, ``new other``, ``open box`` … — or to name an explicit used grade (``for
  parts``, ``good condition``, ``excellent condition``);
* with nothing in the notes the draft gets eBay's plain **Used** (``USED_EXCELLENT``, condition
  id 3000), the one used grade nearly every leaf category publishes — a granular grade guessed
  blind is what turned an unwarmed condition cache into ``25021``/``25002`` at publish time;
* a model suggestion survives only when it is *more conservative* than that default: a
  ``FOR_PARTS_OR_NOT_WORKING`` answer stands, a granular used grade is normalised to plain Used
  and a new-tier guess is dropped;
* a human pick is never touched here — the policy only runs for a draft whose ``condition_code``
  is still blank.

:func:`reconcile_order` is the companion used by
:func:`app.services.ai_service.reconcile_condition`: it maps a grade onto a leaf category's
allowed list and, when the asked-for grade is not on it, prefers a used grade over ``options[0]``
(the old tail picked ``NEW`` for every category that publishes New first, which is how a used
item ended up listed as new).

Pure functions — no session, no provider, no network: the same discipline as
:mod:`app.services.listing_rules`, which owns the *copy* guardrails and is deliberately untouched
by this module.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from app.services.ebay import metadata

#: The grade a draft gets when the notes state none: eBay's plain "Used" (condition id 3000).
#: ``USED_GOOD`` (5000) is only accepted by categories that publish granular used grades, so
#: defaulting to it is how a draft fails with ``25021``/``25002`` the first time it is published.
DEFAULT_CONDITION_CODE = metadata.USED_EXCELLENT_ENUM

#: Grades a photo can never justify on its own — only the seller's notes can.
NEW_TIER_ENUMS: tuple[str, ...] = ("NEW", "NEW_OTHER")

#: Grades that describe *part* of an item ("new battery", "like new") rather than the item.
GRANULAR_USED_ENUMS: tuple[str, ...] = metadata.COLLAPSIBLE_USED_ENUMS

#: The one grade kept from the model when the notes say nothing: strictly more conservative than
#: the default, and no category publishes it by accident.
FOR_PARTS_ENUM = "FOR_PARTS_OR_NOT_WORKING"

#: Used grades, plain Used first: the fallback order below walks them in this sequence.
USED_TIER_ENUMS: tuple[str, ...] = (
    metadata.USED_EXCELLENT_ENUM,
    *metadata.COLLAPSIBLE_USED_ENUMS,
    FOR_PARTS_ENUM,
)

#: Vision-prompt spellings that differ from eBay's Inventory ``ConditionEnum``.
CONDITION_ALIASES: dict[str, str] = {
    "NEW_WITH_DEFECTS": "NEW_OTHER",
    "FOR_PARTS": FOR_PARTS_ENUM,
}

#: Order a category's allowed grades are preferred in when the asked-for grade is not published:
#: plain Used first, then the granular used grades, then for-parts — and never New while any used
#: grade is available.
FALLBACK_ORDER: tuple[str, ...] = (
    metadata.USED_EXCELLENT_ENUM,
    "USED_VERY_GOOD",
    "USED_GOOD",
    "USED_ACCEPTABLE",
    FOR_PARTS_ENUM,
    "NEW_OTHER",
    "NEW",
)


# --------------------------------------------------------------------------- #
# Normalisation helpers
# --------------------------------------------------------------------------- #
_WHITESPACE = re.compile(r"\s+")
_CLAUSE_SPLIT = re.compile(r"[.;!,|\n\r]+")

#: Filler a note may put in front of the condition itself: "condition: new", "item is new".
_CLAUSE_LEAD = re.compile(
    r"^(?:condition|cond|item|product|listing|state|status|this|that|it's|its|it|is|the|a|an)"
    r"\b[\s:=\-–—]*"
)

#: "new" as a whole clause — never "new battery", "like new" or "not new".
_STANDALONE_NEW = re.compile(r"new(?:\s*\([^)]*\))?\s*[!.]*")

#: A negation *immediately* before a phrase flips its meaning ("not brand new", "not in good
#: condition"): only the 32 characters before a match are inspected, anchored at the match.
_NEGATION_BEFORE = re.compile(
    r"\b(?:not|no|never|isn't|isnt|aren't|wasn't|weren't|no\s+longer|hardly|barely)"
    r"\s+(?:\w+\s+){0,2}$"
)

#: A new-sounding phrase in front of a part noun describes the part, not the item
#: ("brand new battery", "new cable", "new strap").
_PART_NOUNS: tuple[str, ...] = (
    "battery", "batteries", "cable", "cables", "charger", "chargers", "strap", "straps",
    "band", "bands", "screen", "screens", "display", "displays", "lens", "lenses", "bulb",
    "bulbs", "tube", "tubes", "tyre", "tyres", "tire", "tires", "pad", "pads", "key", "keys",
    "remote", "remotes", "cover", "covers", "pouch", "part", "parts", "replacement",
    "replacements", "wheel", "wheels", "blade", "blades", "filter", "filters", "belt",
    "belts", "plug", "plugs", "adapter", "adapters", "lead", "leads", "hose", "hoses",
    "fuse", "fuses", "bearing", "bearings", "bush", "bushes", "gasket", "gaskets", "mirror",
    "mirrors", "stand", "stands", "mount", "mounts", "screw", "screws", "bolt", "bolts",
    "zip", "zips", "manual", "manuals", "instructions", "seal", "seals", "cushion",
    "cushions", "lining", "sponge", "foam",
)
_PART_NOUN_TAIL = re.compile(r"\s+(?:" + "|".join(_PART_NOUNS) + r")\b")

#: New-tier phrasing. ``NEW_OTHER`` is tested before ``NEW`` so "new other (see details)" cannot
#: be read as plain New.
_NEW_OTHER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bnew[\s-]+other\b"),
    re.compile(r"\bopen[\s-]+box\b"),
    re.compile(r"\bopened[\s-]+box\b"),
    re.compile(r"\bbox\s+(?:is\s+|was\s+)?(?:opened|open|damaged|dented)\b"),
    re.compile(r"\bnew[\s-]+without[\s-]+(?:tags|box)\b"),
    re.compile(r"\b(?:nwot|nwob)\b"),
)

_NEW_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bbrand[\s-]+new\b"),
    re.compile(r"\bnew[\s-]+in[\s-]+(?:box|packaging|sealed[\s-]+box)\b"),
    re.compile(r"\bnew[\s-]+with[\s-]+(?:tags|labels?|box)\b"),
    re.compile(r"\bnever[\s-]+(?:been[\s-]+)?used\b"),
    re.compile(r"\bnot[\s-]+(?:been[\s-]+)?used\b"),
    re.compile(r"\b(?:unused|unopened|unworn)\b"),
    re.compile(r"\b(?:factory[\s-]+)?sealed\b"),
    re.compile(r"\b(?:bnib|bnwt|nwt|nib)\b"),
    re.compile(r"\bstill[\s-]+in[\s-]+(?:the\s+)?(?:box|packaging|wrapper|bag)\b"),
)

#: Used / for-parts phrasing, most specific first: "for parts" before "acceptable" before "very
#: good" before "good", so "very good condition" can never be read as a plain good.
_USED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        FOR_PARTS_ENUM,
        re.compile(
            r"\b(?:for\s+parts(?:\s+or\s+not\s+working)?|spares?\s+or\s+repair|for\s+spares|"
            r"not\s+working|non[\s-]?working|does\s*n[o']?t\s+work|does\s+not\s+work|"
            r"faulty|broken)\b"
        ),
    ),
    ("USED_ACCEPTABLE", re.compile(r"\b(?:acceptable|fair\s+condition|heavy\s+wear)\b")),
    (
        "USED_VERY_GOOD",
        re.compile(r"\b(?:very\s+good(?:\s+condition)?|used\s*[-–—(]?\s*very\s+good)\b"),
    ),
    (
        "USED_GOOD",
        re.compile(r"\b(?:good\s+condition|used\s*[-–—(]?\s*(?:good|acceptable))\b"),
    ),
    (
        "USED_EXCELLENT",
        re.compile(
            r"\b(?:excellent(?:\s+condition)?|like\s+new|as\s+new|mint(?:\s+condition)?|"
            r"pristine|immaculate|used\s*[-–—(]?\s*excellent)\b"
        ),
    ),
    ("USED_EXCELLENT", re.compile(r"\b(?:used|pre[\s-]?owned|second[\s-]?hand)\b")),
)


def _normalise(notes: str | None) -> str:
    """Lower-case, collapse whitespace and straighten curly apostrophes for phrase matching."""
    text = str(notes or "").replace("’", "'").replace("‘", "'")
    return _WHITESPACE.sub(" ", text).strip().lower()


def _alias(code: str | None) -> str | None:
    """The Inventory ``ConditionEnum`` spelling of a code (``None`` when blank)."""
    text = str(code or "").strip().upper()
    if not text:
        return None
    return CONDITION_ALIASES.get(text, text)


def _guarded_match(patterns: Sequence[re.Pattern[str]], text: str) -> bool:
    """Whether any phrase matches somewhere it is neither negated nor describing a part."""
    for pattern in patterns:
        for match in pattern.finditer(text):
            before = text[max(0, match.start() - 32) : match.start()]
            if _NEGATION_BEFORE.search(before):
                continue
            if _PART_NOUN_TAIL.match(text, match.end()):
                continue
            return True
    return False


def _standalone_new(text: str) -> bool:
    """``new`` on its own — the whole note, or after a label such as ``condition:``.

    Deliberately narrow: "like new", "as new", "not new" and "new battery" say nothing about the
    *item*, so only a clause that is nothing but "new" counts.
    """
    for clause in _CLAUSE_SPLIT.split(text):
        candidate = clause.strip()
        while candidate:
            match = _CLAUSE_LEAD.match(candidate)
            if match is None or match.end() == 0:
                break
            candidate = candidate[match.end() :].strip()
        if candidate and _STANDALONE_NEW.fullmatch(candidate):
            return True
    return False


# --------------------------------------------------------------------------- #
# What the notes say
# --------------------------------------------------------------------------- #
def used_condition_from_notes(notes: str | None) -> str | None:
    """The used / for-parts grade the notes state, or ``None`` when they state none.

    "never used" and "not used" are *new* claims, so the negation guard keeps them out of here;
    "like new" and "as new" land on plain Used, never on New.
    """
    text = _normalise(notes)
    if not text:
        return None
    for code, pattern in _USED_PATTERNS:
        for match in pattern.finditer(text):
            before = text[max(0, match.start() - 32) : match.start()]
            if _NEGATION_BEFORE.search(before):
                continue
            return code
    return None


def new_tier_condition(notes: str | None) -> str | None:
    """The new-tier grade the notes state — ``NEW``, ``NEW_OTHER`` or ``None``.

    A note that also carries a used or flaw signal never answers new-tier: an ambiguous note
    falls back to the used default rather than gambling on New.
    """
    text = _normalise(notes)
    if not text:
        return None
    if used_condition_from_notes(text) is not None:
        return None
    if _guarded_match(_NEW_OTHER_PATTERNS, text):
        return "NEW_OTHER"
    if _guarded_match(_NEW_PATTERNS, text) or _standalone_new(text):
        return "NEW"
    return None


def condition_from_notes(notes: str | None) -> str | None:
    """The condition the notes state, new-tier or used, or ``None`` when they state none."""
    text = _normalise(notes)
    if not text:
        return None
    return new_tier_condition(text) or used_condition_from_notes(text)


# --------------------------------------------------------------------------- #
# Choosing the grade for a draft
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class ConditionDecision:
    """The grade a draft gets, who chose it and why — the audit trail behind the warning."""

    code: str
    #: ``"notes"`` (the seller said so), ``"ai"`` (the model's grade was kept) or ``"default"``.
    source: str
    reason: str
    #: What the model proposed, normalised to an Inventory ``ConditionEnum`` (``None`` if blank).
    suggested: str | None = None

    @property
    def overrode_suggestion(self) -> bool:
        """Whether the model proposed a different grade than the one that was applied."""
        return bool(self.suggested) and self.suggested != self.code


def _used_default(default_code: str | None) -> str:
    """The grade a notes-less draft gets: the configured default when it is a used grade.

    A configured *new-tier* default is ignored — photos cannot make an item new, and a draft
    silently stamped ``NEW`` is the failure this module exists to stop.
    """
    code = _alias(default_code)
    if code in USED_TIER_ENUMS:
        return code
    return DEFAULT_CONDITION_CODE


def choose_condition(
    notes: str | None = None,
    suggested: str | None = None,
    *,
    default_code: str | None = DEFAULT_CONDITION_CODE,
) -> ConditionDecision:
    """Pick the grade for a draft from the notes, the model's suggestion and the default.

    Fixed and deterministic, so a re-run, a cached generation or a second provider model can
    never change the answer:

    1. the notes state a condition → that grade;
    2. the model's ``FOR_PARTS_OR_NOT_WORKING`` stands (more conservative than the default);
    3. the model's new-tier guess is dropped for the used default;
    4. the model's granular used grade is normalised to the used default (plain Used);
    5. nothing at all → the used default.
    """
    stated = condition_from_notes(notes)
    suggestion = _alias(suggested)
    if stated is not None:
        return ConditionDecision(
            stated, "notes", "the seller's notes state the condition", suggestion
        )

    fallback = _used_default(default_code)
    if suggestion == FOR_PARTS_ENUM:
        return ConditionDecision(
            FOR_PARTS_ENUM,
            "ai",
            "the notes state no condition, so the model's for-parts grade stands",
            suggestion,
        )
    if suggestion in NEW_TIER_ENUMS:
        return ConditionDecision(
            fallback,
            "default",
            f"the notes do not state a new-tier condition, so {suggestion} became {fallback}",
            suggestion,
        )
    if suggestion in GRANULAR_USED_ENUMS and suggestion != fallback:
        return ConditionDecision(
            fallback,
            "default",
            f"the notes state no condition, so {suggestion} was normalised to {fallback}",
            suggestion,
        )
    if suggestion == fallback:
        return ConditionDecision(
            fallback,
            "ai",
            "the notes state no condition; the model's used grade is the default",
            suggestion,
        )
    return ConditionDecision(
        fallback,
        "default",
        f"the notes state no condition, so the default {fallback} was used",
        suggestion,
    )


def reconcile_order(
    requested: str | None, options: Sequence[metadata.ConditionOption]
) -> tuple[str | None, bool]:
    """Map a grade onto a leaf category's allowed grades → ``(code, changed)``.

    An empty option list (unwarmed cache / eBay unreachable) returns the code untouched. A grade
    the category publishes keeps its spelling; otherwise the first entry of :data:`FALLBACK_ORDER`
    the category does publish wins — plain Used first, so a granular used grade collapses to
    "Used" and a used item is never promoted to ``NEW`` just because New is listed first. Never
    raises: the publish path's ``resolve_condition`` remains the hard gate.
    """
    code = str(requested or "").strip()
    if not code or not options:
        return (code or None), False
    allowed = [option.condition_code for option in options]
    aliased = _alias(code) or code
    if aliased in allowed:
        return aliased, aliased != code
    for candidate in FALLBACK_ORDER:
        if candidate in allowed:
            return candidate, True
    chosen = allowed[0]
    return chosen, chosen != code


__all__ = [
    "CONDITION_ALIASES",
    "DEFAULT_CONDITION_CODE",
    "FALLBACK_ORDER",
    "FOR_PARTS_ENUM",
    "GRANULAR_USED_ENUMS",
    "NEW_TIER_ENUMS",
    "USED_TIER_ENUMS",
    "ConditionDecision",
    "choose_condition",
    "condition_from_notes",
    "new_tier_condition",
    "reconcile_order",
    "used_condition_from_notes",
]
