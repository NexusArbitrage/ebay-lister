"""The identify → resolve pre-pass: printed-code cache, grounded lookup and the guardrails.

Everything runs against the fake provider and the throwaway migrated SQLite file — no live
API call, no real database. The pure key/guardrail tests need no fixture at all; the pipeline
tests drive the real ``generate_for_product`` with a scripted ``FakeVisionProvider`` so the
caches, the warnings and the budget accounting are exercised exactly as production does them.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from app.core.config import get_settings
from app.db.base import get_session_factory, utcnow
from app.models.ai import AiIdentification, AiModelLookup
from app.services import ai_service, model_lookup
from app.services.vision import ModelIdentification, ResolvedFacts, VisionRequest
from app.services.vision.fake import FakeVisionProvider
from sqlalchemy import select

from ai_factory import seed_product

#: What the real SKU-0045 label reads: the model number plus its FCC ID.
FIRE_STICK_CODES = ["LY73PR", "2AE6S-0948"]

FIRE_STICK_IDENTIFY: dict[str, Any] = {
    "printed_codes": FIRE_STICK_CODES,
    "brand": "Amazon",
    "product_type": "streaming stick",
    "label_visible": True,
    "confidence": 0.88,
}

FIRE_STICK_LOOKUP: dict[str, Any] = {
    "matched": True,
    "matched_code": "LY73PR",
    "product_name": "Amazon Fire TV Stick 4K Max (1st generation)",
    "brand": "Amazon",
    "generation": "1st generation (2021)",
    "mpn": "LY73PR",
    "specs": [
        {"name": "Connectivity", "value": "Wi-Fi 6"},
        {"name": "Part Number", "value": "B08MQZXN1X"},
    ],
    "sources": ["https://www.amazon.co.uk/dp/B08MQZXN1X"],
    "confidence": 0.84,
}


def session():
    """A fresh session for one service call (the service never commits by itself)."""
    return get_session_factory()()


def generate(
    product_id: int,
    *,
    force: bool = False,
    provider: FakeVisionProvider | None = None,
    settings=None,
):
    """Run one generation in its own transaction, the way an endpoint would."""
    with session() as db:
        product = ai_service.get_product(db, product_id)
        outcome = ai_service.generate_for_product(
            db, product, force=force, provider=provider, settings=settings
        )
        db.commit()
        db.refresh(product)
        db.refresh(outcome.generation)
        db.expunge(product)
        db.expunge(outcome.generation)
        return outcome


def lookup_rows() -> list[AiModelLookup]:
    with session() as db:
        return list(db.scalars(select(AiModelLookup).order_by(AiModelLookup.id)))


def identification_rows() -> list[AiIdentification]:
    with session() as db:
        return list(db.scalars(select(AiIdentification).order_by(AiIdentification.id)))


class RecordingProvider(FakeVisionProvider):
    """The fake, plus the exact requests each stage was sent."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.draft_requests: list[VisionRequest] = []
        self.identify_requests: list[VisionRequest] = []
        self.lookup_requests: list[VisionRequest] = []

    def generate(self, request: VisionRequest):  # type: ignore[override]
        self.draft_requests.append(request)
        return super().generate(request)

    def identify(self, request: VisionRequest):  # type: ignore[override]
        self.identify_requests.append(request)
        return super().identify(request)

    def lookup(self, request: VisionRequest):  # type: ignore[override]
        self.lookup_requests.append(request)
        return super().lookup(request)


def fire_stick_provider(**overrides: Any) -> RecordingProvider:
    """A provider whose identify pass reads the Fire Stick label and whose lookup verifies it."""
    kwargs: dict[str, Any] = {
        "identify_payload": FIRE_STICK_IDENTIFY,
        "lookup_payload": FIRE_STICK_LOOKUP,
    }
    kwargs.update(overrides)
    return RecordingProvider(get_settings(), **kwargs)


# --------------------------------------------------------------------------- #
# Keys and normalisation (no database, no provider)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("LY73PR", "LY73PR"),
        ("ly73pr", "LY73PR"),
        ("2AE6S-0948", "2AE6S0948"),
        (" 2ae6s 0948 ", "2AE6S0948"),
        (None, ""),
    ],
)
def test_normalise_code_strips_separators_and_case(raw: str | None, expected: str) -> None:
    assert model_lookup.normalise_code(raw) == expected


def test_candidate_codes_keep_the_printed_form_and_drop_noise() -> None:
    identification = ModelIdentification.model_validate(
        {
            "printed_codes": ["LY73PR", "2AE6S-0948", "ly73pr", "none", "N/A", "x", "  12 "],
            "label_visible": True,
        }
    )

    # Duplicates collapse on the normalised key, "none"/"N/A"/one-character noise disappear,
    # and the surviving codes keep the dashes the label printed.
    assert model_lookup.candidate_codes(identification) == ("LY73PR", "2AE6S-0948", "12")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # The wording a rating plate prints in front of a code is not part of the code.
        ("FCC ID: 2A4DH-6392", "2A4DH-6392"),
        ("FCC ID 2A4DH-6392", "2A4DH-6392"),
        ("IC ID: 24273-6392", "24273-6392"),
        ("IC ID 24273-6392", "24273-6392"),
        ("MODEL NO: M3N6RA", "M3N6RA"),
        ("MODEL NO. M3N6RA", "M3N6RA"),
        ("PART NO: LY73PR", "LY73PR"),
        ("PART NO. LY73PR", "LY73PR"),
        ("FCC: AUQI-7436", "AUQI-7436"),
        ("IC: 1849A-7436", "1849A-7436"),
        ("MODEL: M3N6RA", "M3N6RA"),
        ("MPN: LY73PR", "LY73PR"),
        ("P/N: LY73PR", "LY73PR"),
        # A code that merely starts like a keyword has no separator after it and is left alone.
        ("IC2000", "IC2000"),
        ("PN50", "PN50"),
        ("MPN500", "MPN500"),
        ("MODEL2000", "MODEL2000"),
        ("LY73PR", "LY73PR"),
        ("S3L46N", "S3L46N"),
    ],
)
def test_the_label_wording_is_stripped_but_a_bare_code_is_not(raw: str, expected: str) -> None:
    stripped = model_lookup.strip_code_prefix(raw)

    assert stripped == expected
    assert model_lookup.normalise_code(stripped) == model_lookup.normalise_code(expected)


def test_candidate_codes_drop_the_label_wording_from_a_real_transcript() -> None:
    """SKU-0044's label as the identify pass actually transcribed it."""
    identification = ModelIdentification.model_validate(
        {
            "printed_codes": [
                "M3N6RRA",
                "FCC ID: 2A4DH-6392",
                "IC ID: 24273-6392",
                "MODEL NO: M3N6RA",
                "P/N: LY73PR",
                "IC2000",
            ],
            "label_visible": True,
        }
    )

    # The regulator IDs and the model number survive as the codes a lookup answers with; the
    # bare code that only looks like a keyword keeps all of its characters.
    assert model_lookup.candidate_codes(identification) == (
        "M3N6RRA",
        "2A4DH-6392",
        "24273-6392",
        "M3N6RA",
        "LY73PR",
        "IC2000",
    )


def test_a_transcript_with_the_label_wording_keys_the_same_lookup() -> None:
    """The same label read with or without its wording is one paid search, not two."""
    plain = model_lookup.compute_lookup_key("Amazon", FIRE_STICK_CODES)
    prefixed = model_lookup.compute_lookup_key("Amazon", ["MODEL NO: LY73PR", "FCC ID: 2AE6S-0948"])

    assert prefixed == plain


def test_an_identification_accepts_a_comma_separated_string_and_clamps_confidence() -> None:
    identification = ModelIdentification.model_validate(
        {"printed_codes": "S3L46N, 2A4DH-6392", "label_visible": True, "confidence": 4.2}
    )

    assert identification.printed_codes == ["S3L46N", "2A4DH-6392"]
    assert identification.confidence == 1.0


def test_lookup_key_is_stable_and_tracks_the_brand_and_the_codes() -> None:
    key = model_lookup.compute_lookup_key("Amazon", FIRE_STICK_CODES)

    assert key == model_lookup.compute_lookup_key(" amazon ", ["ly73pr", "2AE6S0948"])
    assert key != model_lookup.compute_lookup_key("Amazon", ["LY73PR"])
    assert key != model_lookup.compute_lookup_key("Roku", FIRE_STICK_CODES)
    assert len(key) == 64


def test_photo_digest_tracks_order() -> None:
    assert model_lookup.photo_digest(["a", "b"]) == model_lookup.photo_digest(["a", "b"])
    assert model_lookup.photo_digest(["a", "b"]) != model_lookup.photo_digest(["b", "a"])


# --------------------------------------------------------------------------- #
# The facts guardrail: only a matched candidate code with a source may be trusted
# --------------------------------------------------------------------------- #
def verified_facts(**overrides: Any) -> ResolvedFacts:
    payload: dict[str, Any] = {
        "matched": True,
        "matched_code": FIRE_STICK_LOOKUP["matched_code"],
        "product_name": FIRE_STICK_LOOKUP["product_name"],
        "brand": "Amazon",
        "generation": FIRE_STICK_LOOKUP["generation"],
        "mpn": FIRE_STICK_LOOKUP["mpn"],
        "specs": FIRE_STICK_LOOKUP["specs"],
        "sources": FIRE_STICK_LOOKUP["sources"],
        "confidence": 0.84,
    }
    payload.update(overrides)
    return ResolvedFacts.model_validate(payload)


def guard(facts: ResolvedFacts, *, brand: str | None = "Amazon") -> str | None:
    return model_lookup.validate_facts(
        facts, candidates=FIRE_STICK_CODES, brand=brand, min_confidence=0.6
    )


def test_a_matched_candidate_code_with_a_source_is_accepted() -> None:
    assert guard(verified_facts()) is None


def test_an_fcc_id_match_passes_the_code_guardrail() -> None:
    """The OCR-slip recovery: the FCC ID is a candidate, so matching on it is accepted."""
    facts = verified_facts(matched_code="2AE6S-0948", mpn="M3N5RA")

    assert guard(facts) is None


@pytest.mark.parametrize(
    ("overrides", "brand", "expected"),
    [
        ({"matched": False}, "Amazon", "no published match"),
        ({"matched_code": None}, "Amazon", "named no code"),
        ({"matched_code": "M3N5RA"}, "Amazon", "not one of the codes read from the label"),
        ({"confidence": 0.4}, "Amazon", "confidence 0.40 is below 0.60"),
        ({"sources": []}, "Amazon", "cited no source URL"),
        ({"product_name": None}, "Amazon", "named no product"),
        ({"product_name": "Roku Streaming Stick 4K", "brand": "Roku"}, "Amazon", "Amazon"),
    ],
)
def test_untrustworthy_facts_are_refused_with_a_reason(
    overrides: dict[str, Any], brand: str, expected: str
) -> None:
    reason = guard(verified_facts(**overrides), brand=brand)

    assert reason is not None
    assert expected in reason


def test_a_source_must_be_a_real_url() -> None:
    """A citation that is not http(s) is not a source the reviewer could check."""
    facts = ResolvedFacts.model_validate(
        {**FIRE_STICK_LOOKUP, "sources": ["a shop page", "https://www.amazon.co.uk/dp/B08MQZXN1X"]}
    )

    assert facts.sources == ["https://www.amazon.co.uk/dp/B08MQZXN1X"]


# --------------------------------------------------------------------------- #
# The caches (migrated SQLite, no provider)
# --------------------------------------------------------------------------- #
def test_the_identification_cache_round_trips(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    identification = ModelIdentification.model_validate(FIRE_STICK_IDENTIFY)

    with session() as db:
        assert (
            model_lookup.find_cached_identification(
                db, product_id=seeded.product_id, digest="d" * 64, prompt_version="v1"
            )
            is None
        )
        model_lookup.store_identification(
            db,
            product_id=seeded.product_id,
            digest="d" * 64,
            prompt_version="v1",
            identification=identification,
        )
        db.commit()

    with session() as db:
        found = model_lookup.find_cached_identification(
            db, product_id=seeded.product_id, digest="d" * 64, prompt_version="v1"
        )
        # A different photo set (or a bumped identify prompt) is a miss, never a stale hit.
        other_digest = model_lookup.find_cached_identification(
            db, product_id=seeded.product_id, digest="e" * 64, prompt_version="v1"
        )
        other_version = model_lookup.find_cached_identification(
            db, product_id=seeded.product_id, digest="d" * 64, prompt_version="v2"
        )

    assert found is not None
    assert found.printed_codes == FIRE_STICK_CODES
    assert other_digest is None
    assert other_version is None
    assert len(identification_rows()) == 1


def test_a_positive_lookup_never_expires_but_a_negative_one_does(client) -> None:
    facts = verified_facts()
    long_after = utcnow() + timedelta(days=3650)

    with session() as db:
        model_lookup.store_lookup(
            db, brand="Amazon", codes=FIRE_STICK_CODES, facts=facts, ttl_days=30
        )
        db.commit()

    with session() as db:
        hit = model_lookup.find_cached_lookup(
            db, brand="Amazon", codes=FIRE_STICK_CODES, now=long_after
        )

    assert hit is not None and hit.facts is not None
    assert hit.facts.product_name == "Amazon Fire TV Stick 4K Max (1st generation)"
    assert hit.facts.generation == "1st generation (2021)"
    assert hit.partial is False
    assert lookup_rows()[0].expires_at is None

    other_codes = ["S3L46N"]
    with session() as db:
        model_lookup.store_lookup(
            db,
            brand="Amazon",
            codes=other_codes,
            facts=ResolvedFacts.model_validate({"matched": False}),
            ttl_days=30,
        )
        db.commit()
        fresh = model_lookup.find_cached_lookup(db, brand="Amazon", codes=other_codes)
        expired = model_lookup.find_cached_lookup(
            db, brand="Amazon", codes=other_codes, now=utcnow() + timedelta(days=31)
        )

    assert fresh is not None and fresh.matched is False
    assert expired is None


def test_a_partial_label_reuses_the_positive_row(client) -> None:
    """SKU-0045's label shows LY73PR *and* its FCC ID; a later unit shows only LY73PR."""
    with session() as db:
        model_lookup.store_lookup(
            db, brand="Amazon", codes=FIRE_STICK_CODES, facts=verified_facts(), ttl_days=30
        )
        db.commit()

    with session() as db:
        partial = model_lookup.find_cached_lookup(db, brand="Amazon", codes=["LY73PR"])
        # A brand that does not agree does not inherit someone else's verification.
        other_brand = model_lookup.find_cached_lookup(db, brand="Roku", codes=["LY73PR"])
        unknown_codes = model_lookup.find_cached_lookup(db, brand="Amazon", codes=["ZZZZZZ"])

    assert partial is not None and partial.facts is not None
    assert partial.partial is True
    assert partial.facts.mpn == "LY73PR"
    assert other_brand is None
    assert unknown_codes is None


# --------------------------------------------------------------------------- #
# The pipeline: identify → resolve → draft
# --------------------------------------------------------------------------- #
def test_a_verified_code_reaches_the_draft_and_the_generation(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    provider = fire_stick_provider()

    outcome = generate(seeded.product_id, provider=provider)

    assert outcome.succeeded is True
    # identify + lookup + draft: every one of them a paid call, all charged to one row.
    assert outcome.provider_calls == 3
    assert outcome.generation.aux_provider_calls == 2
    assert model_lookup.MSG_NO_PRINTED_CODE not in outcome.warnings
    facts = outcome.generation.resolved_facts
    assert facts is not None
    assert facts["product_name"] == "Amazon Fire TV Stick 4K Max (1st generation)"
    assert facts["generation"] == "1st generation (2021)"
    assert facts["mpn"] == "LY73PR"
    assert facts["matched_code"] == "LY73PR"
    assert facts["specs"] == {"Connectivity": "Wi-Fi 6", "Part Number": "B08MQZXN1X"}
    assert facts["sources"] == ["https://www.amazon.co.uk/dp/B08MQZXN1X"]

    # The draft was written from the facts, and told that the photos still own what's included.
    draft_prompt = provider.draft_requests[0].user_prompt
    assert "Verified product facts" in draft_prompt
    assert "- Product: Amazon Fire TV Stick 4K Max (1st generation)" in draft_prompt
    assert "- MPN: LY73PR" in draft_prompt
    assert "verified strictly from the photos" in draft_prompt
    # The identify pass saw the photos; the lookup saw only the codes.
    assert len(provider.identify_requests[0].images) == 1
    assert "LY73PR, 2AE6S-0948" in provider.lookup_requests[0].user_prompt
    assert provider.lookup_requests[0].images == ()

    # One positive cache row for the code set, none expiring.
    rows = lookup_rows()
    assert len(rows) == 1
    assert rows[0].matched is True
    assert rows[0].matched_code == "LY73PR"
    assert rows[0].expires_at is None
    assert rows[0].product_name == "Amazon Fire TV Stick 4K Max (1st generation)"


def test_the_second_generation_reuses_both_caches(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    provider = fire_stick_provider()

    first = generate(seeded.product_id, provider=provider)
    second = generate(seeded.product_id, provider=provider)

    assert second.cached is True
    assert second.provider_calls == 0
    assert second.generation.id == first.generation.id
    assert provider.identify_calls == 1
    assert provider.lookup_calls == 1
    assert provider.calls == 1


def test_a_second_unit_with_a_partial_label_skips_the_lookup(client, inbox: Path) -> None:
    """Two Fire Sticks, one label without its FCC ID: the verified facts come from the cache."""
    full = seed_product(client, inbox)
    partial = seed_product(client, inbox)
    provider = fire_stick_provider()
    generate(full.product_id, provider=provider)

    provider.identify_payload = {
        **FIRE_STICK_IDENTIFY,
        "printed_codes": ["LY73PR"],  # the FCC ID is out of frame on this unit
    }
    outcome = generate(partial.product_id, provider=provider)

    assert outcome.succeeded is True
    # identify + draft only: the lookup was answered by the cached positive row.
    assert outcome.provider_calls == 2
    assert provider.lookup_calls == 1
    assert outcome.generation.resolved_facts is not None
    assert outcome.generation.resolved_facts["mpn"] == "LY73PR"
    assert outcome.generation.resolved_facts["product_name"] == (
        "Amazon Fire TV Stick 4K Max (1st generation)"
    )
    assert len(lookup_rows()) == 1


def test_an_ocr_slipped_model_number_is_recovered_through_its_fcc_id(client, inbox: Path) -> None:
    """SKU-0044: the model number was misread (M3N6RA), the FCC ID was not."""
    seeded = seed_product(client, inbox)
    provider = fire_stick_provider(
        identify_payload={
            **FIRE_STICK_IDENTIFY,
            # The label as the identify pass really transcribed it: the wording in front of each
            # code, and a doubled R in the model number.
            "printed_codes": ["M3N6RRA", "FCC ID: 2A4DH-6392", "IC ID: 24273-6392"],
        },
        lookup_payload={
            **FIRE_STICK_LOOKUP,
            "matched_code": "2A4DH-6392",
            "product_name": "Amazon Fire TV Stick 4K (3rd generation)",
            "generation": "3rd generation (2023)",
            "mpn": "M3N5RA",
        },
    )

    outcome = generate(seeded.product_id, provider=provider)

    assert outcome.succeeded is True
    facts = outcome.generation.resolved_facts
    assert facts is not None
    # The verified truth replaces the misread code, and the matched FCC ID is kept on record.
    assert facts["mpn"] == "M3N5RA"
    assert facts["matched_code"] == "2A4DH-6392"
    assert facts["product_name"] == "Amazon Fire TV Stick 4K (3rd generation)"
    assert "- MPN: M3N5RA" in provider.draft_requests[0].user_prompt
    assert lookup_rows()[0].matched_code == "2A4DH6392"  # stored normalised for partial hits
    # The lookup was asked about codes, never about the label wording in front of them.
    assert (
        "Candidate codes read from the label: M3N6RRA, 2A4DH-6392, 24273-6392"
        in provider.lookup_requests[0].user_prompt
    )


def test_an_unverified_code_is_a_warning_and_is_remembered_as_a_negative(
    client, inbox: Path
) -> None:
    seeded = seed_product(client, inbox)
    provider = fire_stick_provider(lookup_payload={**FIRE_STICK_LOOKUP, "matched": False})

    first = generate(seeded.product_id, provider=provider)

    assert first.succeeded is True
    assert first.generation.resolved_facts is None
    assert any("LY73PR could not be verified" in warning for warning in first.warnings)
    rows = lookup_rows()
    assert len(rows) == 1 and rows[0].matched is False
    assert rows[0].expires_at is not None  # a negative answer expires
    assert provider.lookup_calls == 1

    # Re-drafting the same code set reads the negative row: no second paid lookup.
    second = generate(seeded.product_id, provider=provider, force=True)
    assert second.succeeded is True
    assert provider.lookup_calls == 1
    assert any("LY73PR could not be verified" in warning for warning in second.warnings)
    assert len(lookup_rows()) == 1


def test_a_match_outside_the_candidate_codes_is_discarded(client, inbox: Path) -> None:
    """A plausible-looking model number the label never showed is not a verification."""
    seeded = seed_product(client, inbox)
    provider = fire_stick_provider(
        lookup_payload={
            **FIRE_STICK_LOOKUP,
            "matched_code": "M3N5RA",  # not on this label: candidates are LY73PR / 2AE6S-0948
        }
    )

    outcome = generate(seeded.product_id, provider=provider)

    assert outcome.succeeded is True
    assert outcome.generation.resolved_facts is None
    assert any(
        "A web match for LY73PR was discarded" in warning
        and "not one of the codes read from the label" in warning
        for warning in outcome.warnings
    )
    assert "Verified product facts" not in provider.draft_requests[0].user_prompt
    # A rejection blames the transcript, not the product: nothing is cached for it.
    assert lookup_rows() == []


def test_a_rejected_match_does_not_poison_the_code_set_for_a_month(client, inbox: Path) -> None:
    """SKU-0044: a garbled transcript must not block the code set from being verified later."""
    seeded = seed_product(client, inbox)
    provider = fire_stick_provider(
        lookup_payload={**FIRE_STICK_LOOKUP, "matched_code": "M3N5RA"},  # not on this label
    )

    rejected = generate(seeded.product_id, provider=provider)

    assert rejected.succeeded is True
    assert rejected.generation.resolved_facts is None
    assert lookup_rows() == []  # no negative row, so no 30-day TTL to wait out
    assert provider.lookup_calls == 1

    # The same code set looked up again answers properly: the facts land and the row is positive.
    provider.lookup_payload = {**FIRE_STICK_LOOKUP}
    recovered = generate(seeded.product_id, provider=provider, force=True)

    assert recovered.succeeded is True
    facts = recovered.generation.resolved_facts
    assert facts is not None
    assert facts["mpn"] == "LY73PR"
    assert provider.lookup_calls == 2  # the retry really was a second paid lookup
    rows = lookup_rows()
    assert len(rows) == 1 and rows[0].matched is True and rows[0].expires_at is None


def test_unsupported_grounding_degrades_to_the_photo_only_draft(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    provider = fire_stick_provider(lookup_unsupported_attempts=99)

    outcome = generate(seeded.product_id, provider=provider)

    assert outcome.succeeded is True
    assert outcome.generation.resolved_facts is None
    assert any("Grounded model lookup is unavailable" in warning for warning in outcome.warnings)
    # One identify + one refused lookup + the draft: the refusal is permanent, so no retries.
    assert provider.lookup_calls == 1
    assert outcome.provider_calls == 3
    assert lookup_rows() == []  # a refusal is a provider limit, not a "no match"


def test_an_identify_failure_is_a_warning_and_nothing_is_cached(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    provider = fire_stick_provider(identify_error_attempts=99)

    outcome = generate(seeded.product_id, provider=provider)

    assert outcome.succeeded is True
    assert outcome.generation.resolved_facts is None
    assert any("Model code identification failed" in warning for warning in outcome.warnings)
    assert provider.identify_calls == get_settings().gemini_max_retries + 1
    assert provider.lookup_calls == 0
    assert identification_rows() == []


def test_no_printed_code_warns_and_costs_no_lookup(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    provider = RecordingProvider(get_settings())  # the default label read: no codes

    outcome = generate(seeded.product_id, provider=provider)

    assert outcome.succeeded is True
    assert outcome.generation.resolved_facts is None
    assert model_lookup.MSG_NO_PRINTED_CODE in outcome.warnings
    assert any("photograph the label for verified specifics" in w for w in outcome.warnings)
    assert provider.lookup_calls == 0
    assert outcome.provider_calls == 2  # identify + draft


def test_the_pre_pass_can_be_switched_off(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    provider = fire_stick_provider()
    settings = get_settings().model_copy(update={"gemini_model_lookup_enabled": False})

    outcome = generate(seeded.product_id, provider=provider, settings=settings)

    assert outcome.succeeded is True
    assert outcome.provider_calls == 1
    assert provider.identify_calls == 0
    assert provider.lookup_calls == 0
    assert identification_rows() == []
    assert lookup_rows() == []
    assert outcome.generation.resolved_facts is None
    assert "Verified product facts" not in provider.draft_requests[0].user_prompt


def test_the_pre_pass_leaves_the_days_last_call_for_the_draft(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    provider = fire_stick_provider()
    limited = get_settings().model_copy(update={"gemini_daily_call_budget": 1})

    outcome = generate(seeded.product_id, provider=provider, settings=limited)

    assert outcome.succeeded is True
    assert outcome.provider_calls == 1
    assert provider.identify_calls == 0
    assert provider.lookup_calls == 0
    assert outcome.generation.aux_provider_calls == 0
    assert model_lookup.MSG_LOOKUP_BUDGET in outcome.warnings
    with session() as db:
        assert ai_service.calls_today(db) == 1


def test_the_api_schema_carries_the_verified_facts(client, inbox: Path) -> None:
    from app.schemas.ai import GenerateResponse

    seeded = seed_product(client, inbox)
    outcome = generate(seeded.product_id, provider=fire_stick_provider())

    body = GenerateResponse.from_outcome(outcome)

    assert body.resolved_facts is not None
    assert body.resolved_facts.mpn == "LY73PR"
    assert body.resolved_facts.generation == "1st generation (2021)"
    assert body.resolved_facts.sources == ["https://www.amazon.co.uk/dp/B08MQZXN1X"]
    assert body.generation.resolved_facts is not None
    assert body.generation.resolved_facts.product_name == (
        "Amazon Fire TV Stick 4K Max (1st generation)"
    )


def test_the_prompt_preview_shows_the_verified_facts_without_calling_anything(
    client, inbox: Path
) -> None:
    seeded = seed_product(client, inbox)
    generate(seeded.product_id, provider=fire_stick_provider())

    with session() as db:
        product = ai_service.get_product(db, seeded.product_id)
        preview = ai_service.preview_prompt(db, product)

    assert "Verified product facts" in preview.rendered.user_prompt
    assert "- MPN: LY73PR" in preview.rendered.user_prompt


def test_the_aspect_fill_prompt_receives_the_verified_facts() -> None:
    from app.services.vision.prompts import render_aspect_fill_prompt

    prompt = render_aspect_fill_prompt(
        title="Amazon Fire TV Stick 4K Max",
        description="Streaming stick.",
        brand="Amazon",
        resolved_facts=verified_facts(),
        aspect_hints=(),
    )

    assert "Verified product: Amazon Fire TV Stick 4K Max (1st generation)" in prompt.user_prompt
    assert "Verified generation: 1st generation (2021)" in prompt.user_prompt
    assert "Verified MPN: LY73PR" in prompt.user_prompt
    assert "- Connectivity: Wi-Fi 6" in prompt.user_prompt
