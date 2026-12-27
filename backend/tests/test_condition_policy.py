"""The condition policy (PLAN.md §5 / D17): the notes decide, everything else defaults to Used.

Pure functions on purpose: no database, no network, no FastAPI — the same discipline as
:mod:`tests.test_vision_prompts`. The service-level wiring (warnings, cached reuse, category
reconciliation) is exercised in :mod:`tests.test_ai_service`.
"""

from __future__ import annotations

import pytest
from app.services import condition_policy as policy
from app.services.ebay import metadata


def options(*codes: str) -> list[metadata.ConditionOption]:
    """A category condition list in the order given, with eBay's real ids and labels."""
    return [
        metadata.ConditionOption(
            condition_id=metadata.CONDITION_ID_BY_ENUM[code],
            condition_code=code,
            label=metadata.DEFAULT_LABELS[code],
        )
        for code in codes
    ]


# --------------------------------------------------------------------------- #
# The default: eBay's plain "Used" (3000), never a granular grade
# --------------------------------------------------------------------------- #
def test_the_default_condition_is_eBay_plain_used() -> None:
    assert policy.DEFAULT_CONDITION_CODE == "USED_EXCELLENT"
    assert metadata.CONDITION_ID_BY_ENUM[policy.DEFAULT_CONDITION_CODE] == 3000
    assert policy.DEFAULT_CONDITION_CODE not in policy.NEW_TIER_ENUMS
    assert policy.DEFAULT_CONDITION_CODE not in policy.GRANULAR_USED_ENUMS


def test_a_configured_new_tier_default_is_ignored() -> None:
    """Photos can never make an item new — even if the env var asks for NEW."""
    decision = policy.choose_condition(
        "small repair at the left cuff", "USED_GOOD", default_code="NEW"
    )

    assert decision.code == "USED_EXCELLENT"
    assert decision.source == "default"


# --------------------------------------------------------------------------- #
# What the notes say
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("notes", "expected"),
    [
        # A brand-new item, stated plainly or with the usual reseller shorthand.
        ("new", "NEW"),
        ("New", "NEW"),
        ("  NEW. ", "NEW"),
        ("condition: new", "NEW"),
        ("Condition - New", "NEW"),
        ("item is new", "NEW"),
        ("it's new", "NEW"),
        ("brand new", "NEW"),
        ("brand-new in sealed box", "NEW"),
        ("new in box", "NEW"),
        ("factory sealed", "NEW"),
        ("sealed", "NEW"),
        ("unused", "NEW"),
        ("unworn", "NEW"),
        ("never used", "NEW"),
        ("not used", "NEW"),
        ("BNIB", "NEW"),
        ("NWT", "NEW"),
        ("still in the box", "NEW"),
        ("new with tags", "NEW"),
        # New other / open box.
        ("new other (see details)", "NEW_OTHER"),
        ("open box", "NEW_OTHER"),
        ("box opened but unused", "NEW_OTHER"),
        ("box is damaged, contents sealed", "NEW_OTHER"),
        ("new without tags", "NEW_OTHER"),
        ("nwot", "NEW_OTHER"),
        # Explicit used grades.
        ("used", "USED_EXCELLENT"),
        ("used condition, light wear", "USED_EXCELLENT"),
        ("excellent condition", "USED_EXCELLENT"),
        ("like new", "USED_EXCELLENT"),
        ("as new", "USED_EXCELLENT"),
        ("mint condition", "USED_EXCELLENT"),
        ("used - excellent", "USED_EXCELLENT"),
        ("very good condition", "USED_VERY_GOOD"),
        ("good condition", "USED_GOOD"),
        ("used - good", "USED_GOOD"),
        ("acceptable", "USED_ACCEPTABLE"),
        ("fair condition", "USED_ACCEPTABLE"),
        ("used - acceptable", "USED_ACCEPTABLE"),
        # For parts.
        ("for parts", "FOR_PARTS_OR_NOT_WORKING"),
        ("for parts or not working", "FOR_PARTS_OR_NOT_WORKING"),
        ("spares or repair", "FOR_PARTS_OR_NOT_WORKING"),
        ("not working", "FOR_PARTS_OR_NOT_WORKING"),
        ("faulty charging port", "FOR_PARTS_OR_NOT_WORKING"),
        ("broken zip", "FOR_PARTS_OR_NOT_WORKING"),
        # Negated or silent notes state nothing: the policy falls back to the used default.
        ("not new", None),
        ("not brand new", None),
        ("never been new", None),
        ("not in good condition", None),
        ("", None),
        ("   ", None),
        (None, None),
        ("vintage band tee", None),
        ("small repair at the left cuff", None),
    ],
)
def test_the_notes_are_the_only_source_of_a_condition(
    notes: str | None, expected: str | None
) -> None:
    assert policy.condition_from_notes(notes) == expected


@pytest.mark.parametrize(
    ("notes", "expected"),
    [
        ("new", "NEW"),
        ("New", "NEW"),
        ("  new.  ", "NEW"),
        ("condition: new", "NEW"),
        ("item is new", "NEW"),
        ("brand new", "NEW"),
        ("sealed", "NEW"),
        ("never used", "NEW"),
        ("new other", "NEW_OTHER"),
        ("open box", "NEW_OTHER"),
    ],
)
def test_new_tier_condition_reads_standalone_new(notes: str, expected: str) -> None:
    assert policy.new_tier_condition(notes) == expected


@pytest.mark.parametrize(
    "notes",
    [
        "like new",
        "as new",
        "not new",
        "new battery",
        "new cable",
        "new strap",
        "brand new battery fitted",
        "new screen fitted",
        "new charger included",
        "replacement new lens",
        "used",
        "for parts",
    ],
)
def test_a_new_part_or_a_negation_is_never_a_new_item(notes: str) -> None:
    """A new battery/cable/strap is not a new item, and a used note never answers new-tier."""
    assert policy.new_tier_condition(notes) is None


def test_never_used_is_a_new_claim_not_a_used_one() -> None:
    assert policy.used_condition_from_notes("never used") is None
    assert policy.used_condition_from_notes("not used") is None
    assert policy.new_tier_condition("never used") == "NEW"
    # "like new" and "as new" are used grades, never new-tier claims.
    assert policy.used_condition_from_notes("like new") == "USED_EXCELLENT"
    assert policy.new_tier_condition("like new") is None
    assert policy.new_tier_condition("as new") is None


@pytest.mark.parametrize(
    ("notes", "expected"),
    [
        ("brand new, for parts", "FOR_PARTS_OR_NOT_WORKING"),
        ("sealed but faulty", "FOR_PARTS_OR_NOT_WORKING"),
        ("new with tags, faulty zip", "FOR_PARTS_OR_NOT_WORKING"),
    ],
)
def test_a_note_with_both_signals_falls_back_to_the_used_grade(
    notes: str, expected: str
) -> None:
    """An ambiguous note never gambles on New: the used signal wins."""
    assert policy.new_tier_condition(notes) is None
    assert policy.condition_from_notes(notes) == expected


# --------------------------------------------------------------------------- #
# choose_condition: notes → for-parts → plain Used
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("suggested", "expected_code", "expected_source", "overrode"),
    [
        # Silent notes: a granular guess is normalised to plain Used (and flagged to the user).
        ("USED_GOOD", "USED_EXCELLENT", "default", True),
        ("USED_VERY_GOOD", "USED_EXCELLENT", "default", True),
        ("USED_ACCEPTABLE", "USED_EXCELLENT", "default", True),
        # Silent notes: a new-tier guess is dropped — photos can never make an item new.
        ("NEW", "USED_EXCELLENT", "default", True),
        ("NEW_OTHER", "USED_EXCELLENT", "default", True),
        # The prompt's own spelling for new-other is still a new-tier guess.
        ("NEW_WITH_DEFECTS", "USED_EXCELLENT", "default", True),
        # Silent notes: for-parts is more conservative than the default, so it stands.
        ("FOR_PARTS", "FOR_PARTS_OR_NOT_WORKING", "ai", False),
        ("FOR_PARTS_OR_NOT_WORKING", "FOR_PARTS_OR_NOT_WORKING", "ai", False),
        # Silent notes: the model already said plain Used — nothing to override.
        ("USED_EXCELLENT", "USED_EXCELLENT", "ai", False),
        # Nothing at all.
        (None, "USED_EXCELLENT", "default", False),
        ("", "USED_EXCELLENT", "default", False),
        ("   ", "USED_EXCELLENT", "default", False),
    ],
)
def test_silent_notes_land_on_plain_used_unless_the_guess_is_for_parts(
    suggested: str | None, expected_code: str, expected_source: str, overrode: bool
) -> None:
    decision = policy.choose_condition("small repair at the left cuff", suggested)

    assert decision.code == expected_code
    assert decision.source == expected_source
    assert decision.overrode_suggestion is overrode
    assert decision.reason


@pytest.mark.parametrize(
    ("notes", "suggested", "expected_code", "expected_source"),
    [
        ("condition: new", "USED_GOOD", "NEW", "notes"),
        ("brand new sealed", "USED_EXCELLENT", "NEW", "notes"),
        ("open box", "NEW", "NEW_OTHER", "notes"),
        ("for parts", "NEW", "FOR_PARTS_OR_NOT_WORKING", "notes"),
        ("good condition", "NEW", "USED_GOOD", "notes"),
        ("very good condition", None, "USED_VERY_GOOD", "notes"),
        ("acceptable", "USED_EXCELLENT", "USED_ACCEPTABLE", "notes"),
        ("like new", "NEW", "USED_EXCELLENT", "notes"),
        ("excellent condition", "USED_GOOD", "USED_EXCELLENT", "notes"),
    ],
)
def test_the_notes_beat_the_model(
    notes: str, suggested: str | None, expected_code: str, expected_source: str
) -> None:
    decision = policy.choose_condition(notes, suggested)

    assert decision.code == expected_code
    assert decision.source == expected_source


def test_a_granular_configured_default_is_honoured_when_the_notes_are_silent() -> None:
    """The env var may still pin a granular used grade; the policy keeps it when it is used."""
    decision = policy.choose_condition("vintage band tee", "USED_GOOD", default_code="USED_GOOD")

    assert decision.code == "USED_GOOD"
    assert decision.source == "ai"
    assert decision.overrode_suggestion is False


def test_the_model_suggestion_is_normalised_before_it_is_compared() -> None:
    decision = policy.choose_condition(None, " new_with_defects ")

    assert decision.suggested == "NEW_OTHER"
    assert decision.code == "USED_EXCELLENT"
    assert decision.overrode_suggestion is True


# --------------------------------------------------------------------------- #
# reconcile_order: a category only accepts what it publishes
# --------------------------------------------------------------------------- #
def test_an_empty_option_list_leaves_the_code_untouched() -> None:
    assert policy.reconcile_order("USED_EXCELLENT", []) == ("USED_EXCELLENT", False)
    assert policy.reconcile_order("NEW", []) == ("NEW", False)
    assert policy.reconcile_order("", options("NEW")) == (None, False)
    assert policy.reconcile_order(None, options("NEW")) == (None, False)


def test_a_grade_the_category_publishes_keeps_its_spelling() -> None:
    allowed = options("NEW", "USED_EXCELLENT", "USED_GOOD")

    assert policy.reconcile_order("USED_EXCELLENT", allowed) == ("USED_EXCELLENT", False)
    assert policy.reconcile_order("USED_GOOD", allowed) == ("USED_GOOD", False)
    # A prompt spelling is aliased even when the grade itself is permitted.
    assert policy.reconcile_order("NEW_WITH_DEFECTS", options("NEW", "NEW_OTHER")) == (
        "NEW_OTHER",
        True,
    )


@pytest.mark.parametrize(
    ("requested", "allowed", "expected"),
    [
        # A category with only New/Used collapses any granular grade to plain Used.
        ("USED_GOOD", ("NEW", "USED_EXCELLENT"), "USED_EXCELLENT"),
        ("USED_VERY_GOOD", ("NEW", "USED_EXCELLENT"), "USED_EXCELLENT"),
        ("USED_ACCEPTABLE", ("NEW", "USED_EXCELLENT"), "USED_EXCELLENT"),
        # For-parts is never promoted to a used grade when the category publishes for-parts.
        ("FOR_PARTS", ("NEW", "USED_GOOD", "FOR_PARTS_OR_NOT_WORKING"), "FOR_PARTS_OR_NOT_WORKING"),
        # New is only a last resort: a used grade further down the list beats options[0].
        ("NEW", ("NEW_OTHER", "USED_GOOD"), "USED_GOOD"),
        ("NEW", ("USED_ACCEPTABLE", "NEW_OTHER"), "USED_ACCEPTABLE"),
        # Nothing used is published at all, so the most conservative permitted grade wins.
        ("USED_EXCELLENT", ("NEW", "NEW_OTHER"), "NEW_OTHER"),
    ],
)
def test_an_unpublished_grade_falls_back_to_used_before_new(
    requested: str, allowed: tuple[str, ...], expected: str
) -> None:
    code, changed = policy.reconcile_order(requested, options(*allowed))

    assert code == expected
    assert changed is True
