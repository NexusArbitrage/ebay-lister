"""Postage presets — the parcel classes an item ships under (``ebay.postage_presets``).

eBay has no notion of a "postage preset": an offer carries exactly one
``fulfillmentPolicyId``, and the account's policies are named things like
*"Small Parcel — Royal Mail 48"*. The owner thinks in parcel classes, so this module gives
that vocabulary a home in ``app_settings['ebay.postage_presets']``: one row per preset,
mapping the name the review queue shows to the synced UK policy id.

The stored shape is deliberately one JSON document, so re-labelling a preset or pointing it at
a different policy is a Settings-page edit — no migration, no restart (the same rule Step 4's
``listing.seo_rules`` follows)::

    {
      "default": "small_parcel",
      "presets": {
        "large_letter":  {"label": "Large Letter",  "fulfillment_policy_id": "6000000000"},
        "small_parcel":  {"label": "Small Parcel",  "fulfillment_policy_id": "6000000001"},
        "medium_parcel": {"label": "Medium Parcel", "fulfillment_policy_id": "6000000002"},
        "tracked":       {"label": "Tracked",       "fulfillment_policy_id": ""}
      }
    }

A **blank** ``fulfillment_policy_id`` is not a broken preset, it is the inheritance rule: the
item ships under whatever ``ebay.default_policies['fulfillment']`` (then the cached policy,
then ``EBAY_FULFILLMENT_POLICY_ID``) resolves — exactly what every listing did before P3.
That keeps a fresh install publishable before a single policy id is pasted in.

The ``default`` name is the class an item that names **none** of them ships under — the radio on
the Settings card edits it. Pointing it at a policy means every unclassified item follows that
class; leaving its id blank is the seeded state, so publishing behaves exactly as it did pre-P3.

Everything here is pure: the mapper reads the stored document, normalises it with
:func:`normalise_postage_presets` and resolves one product's choice with :func:`find_preset`.
No session, no network, no eBay call.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: ``app_settings`` key holding the preset document.
POSTAGE_PRESETS_KEY = "ebay.postage_presets"

POSTAGE_PRESETS_DESCRIPTION = (
    "Parcel classes mapped to eBay fulfillment policy ids; a blank id inherits the default."
)

#: The four UK parcel classes priority P3 names, in the order the UI renders them.
DEFAULT_PRESET_LABELS: tuple[tuple[str, str], ...] = (
    ("large_letter", "Large Letter"),
    ("small_parcel", "Small Parcel"),
    ("medium_parcel", "Medium Parcel"),
    ("tracked", "Tracked"),
)

#: Every item inherits this preset until the operator picks another one.
DEFAULT_PRESET_NAME = "small_parcel"


@dataclass(frozen=True, slots=True)
class PostagePreset:
    """One parcel class: the stored name, the label the UI shows and the policy behind it."""

    name: str
    label: str
    #: Blank means "inherit ``ebay.default_policies``" rather than "no postage".
    fulfillment_policy_id: str = ""

    @property
    def inherits_default(self) -> bool:
        """``True`` when the preset points at no policy of its own."""
        return not self.fulfillment_policy_id


def default_postage_presets() -> dict[str, Any]:
    """A fresh copy of the seeded document (every preset present, no policy ids yet)."""
    return {
        "default": DEFAULT_PRESET_NAME,
        "presets": {
            name: {"label": label, "fulfillment_policy_id": ""}
            for name, label in DEFAULT_PRESET_LABELS
        },
    }


def normalise_postage_presets(raw: Any) -> dict[str, Any]:
    """Merge a stored document over the defaults, so a half-filled row still works.

    * the four built-in presets always exist — deleting one from the JSON must not leave the
      review form's dropdown empty;
    * extra presets the owner adds are kept, after the built-ins;
    * a ``default`` naming a preset that no longer exists falls back to
      :data:`DEFAULT_PRESET_NAME`, rather than leaving the queue with no choice at all;
    * names are trimmed and lower-cased, because they travel through a ``<select>`` value.
    """
    stored = raw if isinstance(raw, dict) else {}
    stored_presets = stored.get("presets")
    if not isinstance(stored_presets, dict):
        stored_presets = {}

    merged: dict[str, dict[str, str]] = {
        name: {"label": label, "fulfillment_policy_id": ""}
        for name, label in DEFAULT_PRESET_LABELS
    }
    for key, value in stored_presets.items():
        name = str(key).strip().lower()
        if not name:
            continue
        entry = value if isinstance(value, dict) else {}
        label = (
            str(entry.get("label") or "").strip()
            or merged.get(name, {}).get("label", "")
            or name.replace("_", " ").title()
        )
        merged[name] = {
            "label": label,
            "fulfillment_policy_id": str(entry.get("fulfillment_policy_id") or "").strip(),
        }

    default = str(stored.get("default") or "").strip().lower()
    if default not in merged:
        default = DEFAULT_PRESET_NAME if DEFAULT_PRESET_NAME in merged else next(iter(merged))
    return {"default": default, "presets": merged}


def presets(raw: Any) -> list[PostagePreset]:
    """The configured presets in document order (built-ins first, then any additions)."""
    document = normalise_postage_presets(raw)
    return [
        PostagePreset(
            name=name,
            label=str(entry["label"]),
            fulfillment_policy_id=str(entry["fulfillment_policy_id"]),
        )
        for name, entry in document["presets"].items()
    ]


def default_preset(raw: Any) -> PostagePreset:
    """The preset an item that names none ships under."""
    document = normalise_postage_presets(raw)
    options = {preset.name: preset for preset in presets(document)}
    return options[document["default"]]


def find_preset(raw: Any, name: str) -> PostagePreset | None:
    """The preset called ``name``, or ``None`` when it is not configured.

    ``None`` is what lets the mapper raise a field-mapped ``422`` instead of quietly shipping
    the parcel under a different postage class than the owner chose.
    """
    wanted = str(name or "").strip().lower()
    if not wanted:
        return None
    for preset in presets(raw):
        if preset.name == wanted:
            return preset
    return None


def preset_names(raw: Any) -> list[str]:
    """The configured names, for error details, diagnostics and tests."""
    return [preset.name for preset in presets(raw)]


__all__ = [
    "DEFAULT_PRESET_LABELS",
    "DEFAULT_PRESET_NAME",
    "POSTAGE_PRESETS_DESCRIPTION",
    "POSTAGE_PRESETS_KEY",
    "PostagePreset",
    "default_postage_presets",
    "default_preset",
    "find_preset",
    "normalise_postage_presets",
    "preset_names",
    "presets",
]
