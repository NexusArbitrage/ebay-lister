"""Printed-code identification cache, grounded-lookup cache and the facts guardrail.

Three jobs, all free of the network and of FastAPI so they can be tested on their own:

* **Keys** — :func:`strip_code_prefix`, :func:`normalise_code`, :func:`candidate_codes` and
  :func:`compute_lookup_key` turn "what the identify pass read off the label" into the
  canonical cache key, so the same Fire Stick label photographed on two SKUs is one paid
  search. The label wording (``FCC ID:``, ``MODEL NO:``) is dropped first, so a transcript can
  never key a code differently from the value a lookup answers with.
* **Cache** — one row per product photo set in ``ai_identifications`` and one row per code set
  in ``ai_model_lookups``. A positive lookup never expires; a negative one expires after
  ``GEMINI_LOOKUP_NO_MATCH_TTL_DAYS``. :func:`find_cached_lookup` also honours a **partial
  label**: a unit showing only ``LY73PR`` (its FCC ID out of frame) still finds the row
  verified for ``LY73PR`` + ``2AE6S-0948``. A partial hit never answers a *wider* label than
  the row was verified for, and the key carries the pack signature, so a row verified for one
  cartridge can never answer a multipack of three.
* **Guardrail** — :func:`validate_facts` is the only door facts can enter a prompt through. It
  refuses anything that is not a matched candidate code with a source, the minimum confidence
  and a brand/name overlap, so the draft can never be told a model name the sources did not
  confirm. When the identify pass counted a pack it also refuses a single-unit answer, one
  that misses a code the photos showed, or one that miscounts the units.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.db.base import utcnow
from app.models.ai import AiGeneration, AiIdentification, AiModelLookup
from app.services.vision.base import ModelIdentification, ResolvedFacts
from app.services.vision.prompts import LOOKUP_PROMPT_VERSION

logger = get_logger("ai.lookup")

#: Warning when the identify pass found no printed code to look up.
MSG_NO_PRINTED_CODE = (
    "No printed model number found — photograph the label for verified specifics."
)

#: Warning when the identify pass itself failed (the draft still succeeds).
MSG_IDENTIFY_FAILED = (
    "Model code identification failed ({error}); the draft uses the photos and notes only."
)

#: Warning when the code was read but no published source matched it.
MSG_LOOKUP_UNMATCHED = (
    "The printed code {code} could not be verified against a published product; the draft "
    "uses the photos and notes only."
)

#: Warning when a matched lookup failed the guardrail (code, source, confidence, brand).
MSG_LOOKUP_REJECTED = (
    "A web match for {code} was discarded ({reason}); the draft uses the photos and notes only."
)

#: Warning when the facts came from a partial-label cache hit (the label showed fewer codes
#: than the row was verified for): the facts are real, but the pack may not be what the photos
#: show, so the reviewer is told to check.
MSG_PARTIAL_LOOKUP = (
    "Verified facts for {code} came from a partial label match (this label showed {codes} of "
    "{stored}); check the pack size against the photos."
)

#: Warning when the configured model cannot run a grounded search at all.
MSG_LOOKUP_UNSUPPORTED = (
    "Grounded model lookup is unavailable for {model}; the draft uses the photos and notes only."
)

#: Warning when the lookup call failed in transit.
MSG_LOOKUP_FAILED = "Model lookup failed ({error}); the draft uses the photos and notes only."

#: Warning when the pre-pass was skipped to leave room in today's call budget for the draft.
MSG_LOOKUP_BUDGET = (
    "Model identification was skipped: today's AI call budget has no room for it and the draft."
)

#: Warning when the code was read but the lookup had to be skipped to afford the draft.
MSG_LOOKUP_SKIPPED_BUDGET = (
    "The grounded model lookup was skipped: today's AI call budget has no room for it and the "
    "draft."
)

#: Words too common to prove two names describe the same product.
_STOPWORDS = frozenset(
    {"the", "and", "with", "for", "series", "model", "gen", "generation", "edition"}
)

#: Separators that carry no meaning in a printed code (``2AE6S-0948`` == ``2AE6S0948``).
_CODE_NOISE = re.compile(r"[^A-Z0-9]")

#: Label keywords that *name* a code instead of being part of it. They are only removed when an
#: explicit separator follows (``FCC: X``, ``P/N: X``), or — for the multi-word forms a rating
#: plate actually prints — when whitespace does (``FCC ID X``, ``MODEL NO. X``, ``PART NO. X``).
#: A bare code therefore survives untouched: ``IC2000``, ``PN50`` and ``MPN500`` are not keywords
#: followed by a separator, so they are never cut down to ``2000`` / ``50`` / ``500``.
_CODE_PREFIX = re.compile(
    r"^(?:"
    r"(?:FCC\s*ID|IC\s*ID|MODEL\s*NO|PART\s*NO)\s*\.?\s*[:#\-]\s*"
    r"|(?:FCC\s*ID|IC\s*ID|MODEL\s*NO|PART\s*NO)\s*\.?\s+"
    r"|(?:FCC|IC|MODEL|PART|MPN|P/N)\s*[:#\-]\s*"
    r")",
    re.IGNORECASE,
)


def normalise_code(value: str | None) -> str:
    """Comparison/key form of a printed code: upper-case ``A-Z0-9`` only."""
    return _CODE_NOISE.sub("", str(value or "").upper())


def strip_code_prefix(value: str | None) -> str:
    """A printed code without the label wording that introduced it.

    ``"FCC ID: 2A4DH-6392"`` → ``"2A4DH-6392"`` and ``"MODEL NO. M3N6RA"`` → ``"M3N6RA"``, so a
    transcript with the label wording still yields the code the lookup answers with. A code that
    merely *starts* like a keyword (``IC2000``, ``PN50``) has no separator or space after it and
    is returned unchanged.
    """
    cleaned = " ".join(str(value or "").split())
    return _CODE_PREFIX.sub("", cleaned, count=1).strip(" .,;:-")


def normalise_brand(value: str | None) -> str:
    """Comparison/key form of a brand: collapsed lower-case, capped to the column length."""
    return " ".join(str(value or "").split()).lower()[:64]


def code_keys(codes: Sequence[str]) -> tuple[str, ...]:
    """The normalised, deduplicated, sorted keys of a candidate-code list.

    Label wording is dropped here too (:func:`strip_code_prefix`), so ``["MODEL NO: LY73PR"]``,
    ``["LY73PR"]`` and a lookup answer naming either form all key to the same code.
    """
    keys = {normalise_code(strip_code_prefix(code)) for code in codes}
    keys.discard("")
    return tuple(sorted(keys))


def candidate_codes(identification: ModelIdentification) -> tuple[str, ...]:
    """The codes worth searching for, as printed (model numbers and regulator IDs alike).

    The label wording in front of a code (``FCC ID:``, ``MODEL NO:``, ``P/N:``) is dropped, so
    ``FCC ID: 2A4DH-6392`` is searched for, keyed on and guarded as ``2A4DH-6392`` — the form a
    grounded lookup answers with when it matches on the regulator ID of an OCR-slipped label.
    """
    seen: set[str] = set()
    ordered: list[str] = []
    for code in identification.printed_codes:
        cleaned = strip_code_prefix(code).upper()
        key = normalise_code(cleaned)
        if not key or key in seen:
            continue
        seen.add(key)
        ordered.append(cleaned)
    return tuple(ordered)


def item_signature(items: Sequence[Any] | None) -> str:
    """A stable pack signature: ``"2xPG545XL+1xCL546XL"`` (empty when nothing was counted).

    Derived from the identify pass's ``items`` (or a facts row's ``items``), heaviest first so
    the same pack always signs the same way. It is what keeps a 2-pack and a 3-pack of the same
    cartridges from sharing one cache entry, and it retires any row written before the identify
    pass could count units at all.
    """
    counts: dict[str, int] = {}
    for item in items or ():
        key = normalise_code(strip_code_prefix(getattr(item, "code", None)))
        if not key:
            continue
        try:
            quantity = int(getattr(item, "quantity", 1) or 1)
        except (TypeError, ValueError):
            quantity = 1
        counts[key] = counts.get(key, 0) + max(quantity, 1)
    if not counts:
        return ""
    ordered = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
    return "+".join(f"{quantity}x{key}" for key, quantity in ordered)


def compute_lookup_key(
    brand: str | None,
    codes: Sequence[str],
    *,
    pack: str = "",
    prompt_version: str | None = None,
) -> str:
    """SHA-256 of the brand, the codes, the pack signature and the lookup prompt version.

    ``pack`` comes from :func:`item_signature`. ``prompt_version`` is part of the key on
    purpose: an answer produced by a prompt that could not count units is not an answer this
    code can trust, so bumping :data:`LOOKUP_PROMPT_VERSION` retires every row written under
    the old contract instead of replaying it forever.
    """
    payload = {
        "brand": normalise_brand(brand),
        "codes": list(code_keys(codes)),
        "pack": pack,
        "v": prompt_version or LOOKUP_PROMPT_VERSION,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class PackExpectation:
    """What the photos say the pack holds: which codes, and how many units in total."""

    #: Normalised codes of every item the identify pass listed.
    codes: tuple[str, ...]
    #: Total physical units across those items.
    quantity: int


def pack_expectation(identification: ModelIdentification | None) -> PackExpectation | None:
    """The pack the photos show, or ``None`` when they show one unit of one code.

    Only the identify pass's ``items`` create an expectation. Several *codes* on one label (a
    model number plus its FCC ID) are one unit, not a multipack, so a label that merely reads
    three codes is never held to a pack count.
    """
    if identification is None or not identification.items:
        return None
    codes = tuple(
        sorted(
            {
                normalise_code(strip_code_prefix(item.code))
                for item in identification.items
                if normalise_code(strip_code_prefix(item.code))
            }
        )
    )
    quantity = sum(item.quantity for item in identification.items)
    if quantity <= 1 and len(codes) <= 1:
        return None
    return PackExpectation(codes=codes, quantity=quantity)


def photo_digest(photo_hashes: Sequence[str]) -> str:
    """SHA-256 over the ordered ``sha256:revision`` list of the photos that were sent."""
    return hashlib.sha256("|".join(photo_hashes).encode("utf-8")).hexdigest()


def _tokens(value: str | None) -> set[str]:
    """Significant words of a name, used to prove a match describes the same product."""
    words = {word for word in re.split(r"[^a-z0-9]+", str(value or "").lower()) if len(word) >= 3}
    return words - _STOPWORDS


def validate_facts(
    facts: ResolvedFacts,
    *,
    candidates: Sequence[str],
    brand: str | None,
    min_confidence: float,
    identification: ModelIdentification | None = None,
) -> str | None:
    """Why a lookup answer cannot be trusted, or ``None`` when it can be.

    The checks, in the order they fail: the lookup said it matched; it named the code it
    matched and that code is one the label actually showed (the model number, or the FCC ID
    used to get past an OCR slip); it cleared the confidence floor; it cited at least one
    source URL; it named a product; and the product shares a word with the brand.

    ``identification`` adds the pack guardrail: when the identify pass counted several units in
    the photos, the answer must describe a pack, cover every code those units carry and count
    the same number of units. That is the check that stops "2 x PG-545XL + 1 x CL-546XL" being
    verified as the single ``PG-545`` cartridge whose MPN the sources name.
    """
    if not facts.matched:
        return "the lookup found no published match"
    matched = normalise_code(strip_code_prefix(facts.matched_code))
    if not matched:
        return "the lookup named no code it matched"
    if matched not in set(code_keys(candidates)):
        return f"{facts.matched_code!r} is not one of the codes read from the label"
    if facts.confidence < min_confidence:
        return f"confidence {facts.confidence:.2f} is below {min_confidence:.2f}"
    if not facts.sources:
        return "the lookup cited no source URL"
    if not facts.product_name:
        return "the lookup named no product"
    brand_tokens = _tokens(brand)
    if brand_tokens:
        haystack = _tokens(" ".join([facts.product_name, facts.brand or "", facts.mpn or ""]))
        if not (brand_tokens & haystack):
            return f"the matched product does not mention {brand}"
    return _pack_reason(facts, identification)


def _pack_reason(
    facts: ResolvedFacts, identification: ModelIdentification | None
) -> str | None:
    """Why the answer does not describe the pack the photos show, or ``None`` when it does."""
    expectation = pack_expectation(identification)
    if expectation is None:
        return None
    if not facts.is_multipack:
        return (
            f"the photos show {expectation.quantity} units; the answer describes a single unit"
        )
    covered = {
        normalise_code(strip_code_prefix(item.code)) for item in facts.items
    } - {""}
    missing = [code for code in expectation.codes if code not in covered]
    if missing:
        return "the answer does not cover " + ", ".join(missing) + " seen in the photos"
    counted = sum(item.quantity for item in facts.items)
    if counted != expectation.quantity:
        return f"the answer describes {counted} units but the photos show {expectation.quantity}"
    return None


@dataclass(frozen=True, slots=True)
class LookupCacheHit:
    """One cached lookup answer: verified facts, or the negative marker alone."""

    row: AiModelLookup
    #: ``None`` for a negative row (nothing published matched the code).
    facts: ResolvedFacts | None
    #: ``True`` when the hit came from a brand + matched-code match rather than the exact key
    #: (a label photographed without its second code still reuses the verified facts).
    partial: bool = False

    @property
    def matched(self) -> bool:
        return self.facts is not None


def _facts_from_row(row: AiModelLookup) -> ResolvedFacts | None:
    """The stored ``ResolvedFacts`` of a positive row, or ``None`` when unusable."""
    if not row.matched or not row.payload:
        return None
    try:
        facts = ResolvedFacts.model_validate(row.payload)
    except ValueError as exc:  # a hand-edited or truncated payload is a miss, never a crash
        logger.warning("Lookup row %s has an unusable payload: %s", row.id, exc)
        return None
    return facts if facts.matched else None


def find_cached_identification(
    db: Session,
    *,
    product_id: int,
    digest: str,
    prompt_version: str,
) -> ModelIdentification | None:
    """What the identify pass read for this exact photo set, if it has been read before."""
    row = db.scalar(
        select(AiIdentification).where(
            AiIdentification.product_id == product_id,
            AiIdentification.photo_digest == digest,
            AiIdentification.prompt_version == prompt_version,
        )
    )
    if row is None or not row.payload:
        return None
    try:
        return ModelIdentification.model_validate(row.payload)
    except ValueError as exc:
        logger.warning("Identification row %s has an unusable payload: %s", row.id, exc)
        return None


def store_identification(
    db: Session,
    *,
    product_id: int,
    digest: str,
    prompt_version: str,
    identification: ModelIdentification,
) -> AiIdentification:
    """Persist (or refresh) the identify answer for one product photo set."""
    row = db.scalar(
        select(AiIdentification).where(
            AiIdentification.product_id == product_id,
            AiIdentification.photo_digest == digest,
            AiIdentification.prompt_version == prompt_version,
        )
    )
    if row is None:
        row = AiIdentification(
            product_id=product_id,
            photo_digest=digest,
            prompt_version=prompt_version,
            payload=identification.model_dump(),
        )
        db.add(row)
    else:
        row.payload = identification.model_dump()
    db.flush()
    return row


def _brand_compatible(cached: str | None, brand: str | None) -> bool:
    """A partial hit needs the brands to agree, unless one side never named one."""
    left, right = normalise_brand(cached), normalise_brand(brand)
    return not left or not right or left == right


def find_cached_lookup(
    db: Session,
    *,
    brand: str | None,
    codes: Sequence[str],
    now: datetime | None = None,
    identification: ModelIdentification | None = None,
    min_confidence: float = 0.0,
) -> LookupCacheHit | None:
    """A cached answer for this code set: the exact key first, then a partial-label positive.

    1. the exact ``lookup_key`` row — a positive row answers for good, a negative row only
       while it has not expired;
    2. otherwise any **positive** row whose ``matched_code`` is one of the current candidates,
       whose brand agrees and which was verified for *at least* every code this label shows —
       so a second unit photographed without its FCC ID still gets the facts that were verified
       for the full label, while a row verified for ``PG545`` can never answer a label reading
       ``PG545XL``, ``CL546XL`` and ``PG545``.

    Every hit is re-checked with :func:`validate_facts` (the guardrail) on the way out: a row
    written before the pack rules existed — or by a prompt that could not count units — is
    treated as a miss instead of being replayed, so a poisoned row costs one fresh lookup rather
    than a wrong listing. A partial hit also needs the same pack shape and, when the identify
    pass could not count units at all, a label that shows only one code.
    """
    moment = now or utcnow()
    pack = item_signature(identification.items if identification is not None else None)
    key = compute_lookup_key(brand, codes, pack=pack)
    row = db.scalar(select(AiModelLookup).where(AiModelLookup.lookup_key == key))
    if row is not None and (row.expires_at is None or row.expires_at > moment):
        facts = _facts_from_row(row)
        if facts is not None:
            reason = validate_facts(
                facts,
                candidates=codes,
                brand=brand,
                min_confidence=min_confidence,
                identification=identification,
            )
            if reason is None:
                return LookupCacheHit(row=row, facts=facts)
            logger.info(
                "Cached lookup row %s no longer passes the guardrail (%s); re-verifying",
                row.id,
                reason,
            )
        elif not row.matched:
            return LookupCacheHit(row=row, facts=None)

    keys = code_keys(codes)
    if not keys:
        return None
    for candidate in db.scalars(
        select(AiModelLookup)
        .where(
            AiModelLookup.matched.is_(True),
            AiModelLookup.matched_code.in_(list(keys)),
        )
        .order_by(AiModelLookup.created_at.desc(), AiModelLookup.id.desc())
    ):
        if not _brand_compatible(candidate.brand, brand):
            continue
        if not _label_covers(candidate, keys):
            continue
        facts = _facts_from_row(candidate)
        if facts is None:
            continue
        # A partial hit only answers a *narrower* label, and only for the same pack shape: a
        # single-unit row (empty signature) never answers a multipack count.
        if item_signature(facts.items) != pack:
            continue
        if not facts.items and len(keys) > 1:
            # A single-unit answer cannot describe a label that printed several codes — it is
            # a multipack (or another product), not a partial read of one cartridge.
            continue
        reason = validate_facts(
            facts,
            candidates=codes,
            brand=brand,
            min_confidence=min_confidence,
            identification=identification,
        )
        if reason is not None:
            logger.info("Partial lookup row %s refused (%s)", candidate.id, reason)
            continue
        logger.info(
            "Model lookup cache hit on matched_code %s (partial label for key %s)",
            candidate.matched_code,
            key[:12],
        )
        return LookupCacheHit(row=candidate, facts=facts, partial=True)
    return None


def _label_covers(row: AiModelLookup, keys: Sequence[str]) -> bool:
    """Whether the row was verified for every code this label shows (a true partial read).

    ``[LY73PR, 2AE6S-0948]`` covers ``[LY73PR]`` — the FCC ID was simply out of frame.
    ``[PG545]`` does not cover ``[PG545XL, CL546XL, PG545]``: a subset is a partial read, a
    superset is a different product, and answering that hit is how a multipack collapsed into
    the one cartridge its MPN names.
    """
    stored = set(code_keys(row.codes or ()))
    return set(keys) <= stored


def store_lookup(
    db: Session,
    *,
    brand: str | None,
    codes: Sequence[str],
    facts: ResolvedFacts | None,
    ttl_days: int,
    now: datetime | None = None,
    identification: ModelIdentification | None = None,
) -> AiModelLookup:
    """Insert or refresh the cache row for one code set.

    A positive answer (``facts`` with ``matched=True``) is kept for good (``expires_at`` NULL).
    Anything else is stored as a negative row that expires after ``ttl_days``, so a code that
    was undocumented today is looked up again next month.

    ``identification`` supplies the pack signature for the key, so the 2-pack and the 3-pack of
    the same cartridges are two rows rather than one.
    """
    moment = now or utcnow()
    pack = item_signature(
        identification.items
        if identification is not None
        else (facts.items if facts is not None else None)
    )
    key = compute_lookup_key(brand, codes, pack=pack)
    verified = facts if (facts is not None and facts.matched) else None
    document = facts.model_dump() if facts is not None else None
    expires_at = None if verified else moment + timedelta(days=max(int(ttl_days), 0))
    row = db.scalar(select(AiModelLookup).where(AiModelLookup.lookup_key == key))
    if row is None:
        row = AiModelLookup(lookup_key=key, created_at=moment)
        db.add(row)
    row.brand = normalise_brand(brand)
    row.codes = list(codes)
    row.matched = verified is not None
    row.matched_code = (
        normalise_code(strip_code_prefix(verified.matched_code)) if verified else None
    )
    row.product_name = (verified.product_name or None) if verified else None
    row.generation = (verified.generation or None) if verified else None
    row.mpn = (verified.mpn or None) if verified else None
    row.confidence = verified.confidence if verified else None
    row.payload = document
    row.created_at = moment
    row.expires_at = expires_at
    db.flush()
    return row


def latest_facts(db: Session, product_id: int) -> ResolvedFacts | None:
    """The most recent verified facts recorded for a product (for the prompt preview)."""
    rows = db.scalars(
        select(AiGeneration)
        .where(
            AiGeneration.product_id == product_id,
            AiGeneration.resolved_facts.is_not(None),
        )
        .order_by(AiGeneration.created_at.desc(), AiGeneration.id.desc())
        .limit(5)
    )
    for row in rows:
        if not row.resolved_facts:
            continue
        try:
            facts = ResolvedFacts.model_validate(row.resolved_facts)
        except ValueError:
            continue
        if facts.matched:
            return facts
    return None


__all__ = [
    "MSG_IDENTIFY_FAILED",
    "MSG_LOOKUP_BUDGET",
    "MSG_LOOKUP_FAILED",
    "MSG_LOOKUP_REJECTED",
    "MSG_LOOKUP_SKIPPED_BUDGET",
    "MSG_LOOKUP_UNMATCHED",
    "MSG_LOOKUP_UNSUPPORTED",
    "MSG_NO_PRINTED_CODE",
    "MSG_PARTIAL_LOOKUP",
    "LookupCacheHit",
    "PackExpectation",
    "candidate_codes",
    "code_keys",
    "compute_lookup_key",
    "find_cached_identification",
    "find_cached_lookup",
    "item_signature",
    "latest_facts",
    "normalise_brand",
    "normalise_code",
    "pack_expectation",
    "photo_digest",
    "store_identification",
    "store_lookup",
    "strip_code_prefix",
    "validate_facts",
]
