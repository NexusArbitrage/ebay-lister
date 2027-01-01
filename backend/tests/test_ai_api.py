"""HTTP contract for the Vision AI endpoints (PLAN.md §4.5).

These tests drive the real app against the fake provider (``VISION_PROVIDER=fake``), so a
generation here exercises the same code path as production apart from the network hop:
rules, prompt rendering, retries, the cache and the ``ai_generations`` audit row.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from app.api.deps import ebay_client_dependency, settings_dependency
from app.db.base import get_session_factory
from app.models.ai import PromptTemplate
from app.models.photo import Photo
from app.services import ai_job_service, ai_service, prompt_service
from app.services.ebay import taxonomy
from app.services.vision.fake import DEFAULT_PAYLOAD, FakeVisionProvider
from app.services.vision.prompts import DEFAULT_SEO_RULES, PROMPT_VERSION, TEMPLATE_NAME
from sqlalchemy import delete

from ai_factory import seed_product
from ebay_factory import FakeEbay, make_client, make_settings

GENERATE = "/api/v1/products/{product_id}/generate"
GENERATIONS = "/api/v1/products/{product_id}/generations"
APPLY = "/api/v1/products/{product_id}/generations/{generation_id}/apply"
JOBS = "/api/v1/ai/jobs"
JOB = "/api/v1/ai/jobs/{job_id}"
PREVIEW = "/api/v1/ai/preview-prompt"
TEMPLATES = "/api/v1/ai/prompt-templates"
RULES = "/api/v1/ai/rules"


@pytest.fixture(autouse=True)
def clean_registry():
    """The job registry is process-wide; keep it out of other tests' way."""
    ai_job_service.reset_jobs()
    yield
    ai_job_service.reset_jobs()


@pytest.fixture
def gb_ebay(client):
    """The app wired to a fake eBay UK transport (``EBAY_GB``, tree ``3``) with its tree cached."""
    settings = make_settings(
        ebay_marketplace_id="EBAY_GB",
        ebay_category_tree_id="3",
        ebay_default_currency="GBP",
    )
    fake = FakeEbay()
    ebay_client = make_client(fake, settings)
    overrides = client.app.dependency_overrides
    overrides[settings_dependency] = lambda: settings
    overrides[ebay_client_dependency] = lambda: ebay_client
    try:
        with get_session_factory()() as db:
            taxonomy.sync_categories(db, ebay_client, tree_id="3", settings=settings)
            db.commit()
        yield fake, settings
    finally:
        overrides.pop(settings_dependency, None)
        overrides.pop(ebay_client_dependency, None)


# --------------------------------------------------------------------------- #
# Generation
# --------------------------------------------------------------------------- #
def test_generate_drafts_the_listing(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)

    response = client.post(GENERATE.format(product_id=seeded.product_id), json={"force": False})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["succeeded"] is True
    assert body["cached"] is False
    assert body["provider_calls"] == 2  # identify pre-pass + draft
    assert body["generation"]["status"] == "SUCCESS"
    assert body["generation"]["prompt_version"] == PROMPT_VERSION
    assert body["generation"]["result"]["title"].startswith("Vintage Band Graphic T-Shirt")
    assert body["product"]["title"] == body["generation"]["result"]["title"]
    assert body["product"]["category_name"] == "Men's T-Shirts"


def test_generate_accepts_no_body_and_reuses_the_cache(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)

    first = client.post(GENERATE.format(product_id=seeded.product_id))
    second = client.post(GENERATE.format(product_id=seeded.product_id))

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert second.json()["cached"] is True
    assert second.json()["provider_calls"] == 0
    assert second.json()["generation"]["id"] == first.json()["generation"]["id"]


def test_generate_accepts_force_as_a_query_parameter(client, inbox: Path) -> None:
    """PLAN §4.5 spells the reroll as `?force=true`; the review page uses that URL."""
    seeded = seed_product(client, inbox)
    first = client.post(GENERATE.format(product_id=seeded.product_id))

    forced = client.post(f"{GENERATE.format(product_id=seeded.product_id)}?force=true")

    assert forced.status_code == 200, forced.text
    assert forced.json()["cached"] is False
    assert forced.json()["provider_calls"] == 1
    assert forced.json()["generation"]["id"] != first.json()["generation"]["id"]


def test_generate_accepts_refresh_facts_as_a_query_parameter(client, inbox: Path) -> None:
    """The review page's "re-read label & re-verify facts" escape hatch."""
    seeded = seed_product(client, inbox)
    first = client.post(GENERATE.format(product_id=seeded.product_id))

    refreshed = client.post(
        f"{GENERATE.format(product_id=seeded.product_id)}?force=true&refresh_facts=true"
    )

    assert refreshed.status_code == 200, refreshed.text
    body = refreshed.json()
    assert body["cached"] is False
    # The fake label read is empty, so the refresh pays for the identify pass again: identify
    # + draft = 2 calls, and the pre-pass call is charged to the row.
    assert body["provider_calls"] == 2
    assert body["generation"]["aux_provider_calls"] == 1
    assert body["generation"]["id"] != first.json()["generation"]["id"]


def test_generate_accepts_refresh_facts_in_the_body(client, inbox: Path) -> None:
    """`refresh_facts` is honoured from the body, and stays independent of `force`."""
    seeded = seed_product(client, inbox)
    first = client.post(GENERATE.format(product_id=seeded.product_id))

    response = client.post(
        GENERATE.format(product_id=seeded.product_id), json={"refresh_facts": True}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    # The label was read again (1 paid call) but the photos, notes and facts are identical,
    # so the draft itself is the cached one — `force` is what re-rolls the prose.
    assert body["cached"] is True
    assert body["provider_calls"] == 1
    assert body["generation"]["id"] == first.json()["generation"]["id"]


def test_generate_requires_usable_photos(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    remove_photos(seeded.product_id)

    response = client.post(GENERATE.format(product_id=seeded.product_id))

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "NO_PHOTOS"
    assert client.get(GENERATIONS.format(product_id=seeded.product_id)).json() == []


def test_generate_rejects_an_unknown_product(client) -> None:
    response = client.post(GENERATE.format(product_id=999_999))

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


def test_generation_history_is_newest_first(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    client.post(GENERATE.format(product_id=seeded.product_id))
    second = client.post(GENERATE.format(product_id=seeded.product_id), json={"force": True})

    history = client.get(GENERATIONS.format(product_id=seeded.product_id)).json()

    assert len(history) == 2
    assert history[0]["id"] == second.json()["generation"]["id"]
    assert history[0]["raw_response"]
    assert history[0]["result"]["brand"] == "Screen Stars"


def test_apply_rolls_back_to_an_older_draft(client, inbox: Path, monkeypatch) -> None:
    seeded = seed_product(client, inbox)
    first = client.post(GENERATE.format(product_id=seeded.product_id)).json()
    assert first["product"]["brand"] == "Screen Stars"

    # A second, deliberately different draft (a different brand the fake "sees").
    other = {
        **DEFAULT_PAYLOAD,
        "title": "Champion Reverse Weave Sweatshirt Grey",
        "brand": "Champion",
    }
    monkeypatch.setattr(
        ai_service,
        "get_vision_provider",
        lambda settings=None: FakeVisionProvider(payload=other),
    )
    second = client.post(GENERATE.format(product_id=seeded.product_id), json={"force": True}).json()
    assert second["product"]["brand"] == "Champion"

    response = client.post(
        APPLY.format(product_id=seeded.product_id, generation_id=first["generation"]["id"])
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["generation"]["id"] == first["generation"]["id"]
    assert body["product"]["title"] == first["generation"]["result"]["title"]
    assert body["product"]["brand"] == "Screen Stars"


def test_apply_rejects_an_unknown_generation(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    client.post(GENERATE.format(product_id=seeded.product_id))

    response = client.post(APPLY.format(product_id=seeded.product_id, generation_id=999_999))

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


# --------------------------------------------------------------------------- #
# Bulk jobs
# --------------------------------------------------------------------------- #
def test_job_endpoints_track_a_batch(client, inbox: Path) -> None:
    first = seed_product(client, inbox)
    second = seed_product(client, inbox)

    created = client.post(JOBS, json={"product_ids": [first.product_id, second.product_id]})

    assert created.status_code == 202, created.text
    job_id = created.json()["id"]
    assert created.json()["product_count"] == 2

    # TestClient drains background tasks before returning, so the job is already finished.
    polled = client.get(JOB.format(job_id=job_id))
    assert polled.status_code == 200, polled.text
    body = polled.json()
    assert body["status"] == "DONE"
    assert body["completed"] == 2
    assert body["succeeded"] == 2
    assert body["failed"] == 0
    assert [item["status"] for item in body["items"]] == ["SUCCESS", "SUCCESS"]
    assert all(item["generation_id"] for item in body["items"])

    listed = client.get(JOBS).json()
    assert [job["id"] for job in listed] == [job_id]

    # The generations are durable even though the job itself is not.
    history = client.get(GENERATIONS.format(product_id=first.product_id)).json()
    assert history[0]["triggered_by"] == "BULK"


def test_job_with_a_missing_product_is_rejected(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)

    response = client.post(JOBS, json={"product_ids": [seeded.product_id, 999_999]})

    assert response.status_code == 404
    assert response.json()["error"]["details"] == {"missing_product_ids": [999_999]}
    assert client.get(JOBS).json() == []


def test_job_request_validation(client) -> None:
    empty = client.post(JOBS, json={"product_ids": []})
    unknown_field = client.post(JOBS, json={"product_ids": [1], "force_now": True})

    assert empty.status_code == 422
    assert unknown_field.status_code == 422


def test_unknown_job_is_a_404(client) -> None:
    response = client.get(JOB.format(job_id="nope"))

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


# --------------------------------------------------------------------------- #
# Prompt preview
# --------------------------------------------------------------------------- #
def test_preview_renders_the_prompt_without_calling_the_model(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)

    response = client.post(PREVIEW, json={"product_id": seeded.product_id})

    assert response.status_code == 200, response.text
    body = response.json()
    assert f"SKU: {seeded.sku_code}" in body["user_prompt"]
    assert body["prompt_version"] == PROMPT_VERSION
    assert body["template_name"] == "ebay_listing"
    assert body["seo_rules"] == DEFAULT_SEO_RULES
    assert len(body["photo_ids"]) == 1
    assert body["photo_ids"][0] != seeded.photo_ids[0]  # the label shot is not usable
    assert "Title: at most 80 characters" in body["rule_instructions"]
    assert "Accessory-free title" in body["rule_instructions"]
    assert "Server memory" in body["rule_instructions"]
    assert "-R/R = ECC Registered RDIMM" in body["user_prompt"]

    # A preview writes nothing and spends nothing.
    assert client.get(GENERATIONS.format(product_id=seeded.product_id)).json() == []


def test_preview_honours_proposed_overrides(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)

    body = client.post(
        PREVIEW,
        json={
            "product_id": seeded.product_id,
            "seo_rules": {**DEFAULT_SEO_RULES, "title_max_chars": 40, "banned_words": ["tee"]},
            "notes": "small repair at the left cuff",
            "product_code": "774920",
        },
    ).json()

    assert "Title: at most 40 characters" in body["rule_instructions"]
    assert "never use tee" in body["rule_instructions"]
    assert "small repair at the left cuff" in body["user_prompt"]
    assert "Product code (printed on the item or its packaging): 774920" in body["user_prompt"]

    # The override was never persisted.
    assert client.get(RULES).json()["rules"] == DEFAULT_SEO_RULES


# --------------------------------------------------------------------------- #
# Rules and prompt templates
# --------------------------------------------------------------------------- #
def test_rules_round_trip(client) -> None:
    before = client.get(RULES).json()
    assert before["rules"] == DEFAULT_SEO_RULES == before["defaults"]

    proposed = {**DEFAULT_SEO_RULES, "title_max_chars": 60, "banned_words": ["replica"]}
    saved = client.put(RULES, json={"rules": proposed})

    assert saved.status_code == 200, saved.text
    assert saved.json()["rules"] == proposed
    assert client.get(RULES).json()["rules"] == proposed


def test_unknown_rule_keys_are_rejected(client) -> None:
    response = client.put(RULES, json={"rules": {**DEFAULT_SEO_RULES, "banned_word": ["oops"]}})

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "UNKNOWN_SEO_RULES"
    assert error["details"]["unknown"] == ["banned_word"]


def test_rules_must_be_an_object(client) -> None:
    assert client.put(RULES, json={"rules": ["nope"]}).status_code == 422
    assert client.get(RULES).json()["rules"] == DEFAULT_SEO_RULES


def test_prompt_templates_are_seeded_and_switchable(client) -> None:
    body = client.get(TEMPLATES).json()

    active = body["active_id"]
    assert active is not None
    assert body["items"]
    assert body["items"][0]["name"] == TEMPLATE_NAME
    assert body["items"][0]["version"] == PROMPT_VERSION
    assert body["items"][0]["is_active"] is True

    switched = client.put(TEMPLATES, json={"template_id": active})

    assert switched.status_code == 200, switched.text
    assert switched.json()["active_id"] == active

    assert client.put(TEMPLATES, json={"template_id": 999_999}).status_code == 404


def test_a_new_prompt_version_is_seeded_active_and_the_old_row_survives(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bumping ``PROMPT_VERSION`` activates the new copy; older rows stay, untouched."""
    with get_session_factory()() as db:
        current = prompt_service.active_template(db)
        assert current is not None
        assert current.version == PROMPT_VERSION
        current_id = current.id
        legacy = PromptTemplate(
            name=TEMPLATE_NAME,
            version="v1",
            provider="gemini",
            system_prompt="hand-edited v1 copy",
            user_prompt_template="legacy {sku_code}",
            response_schema={},
            is_active=False,
        )
        db.add(legacy)
        db.commit()
        legacy_id = legacy.id

    monkeypatch.setattr(prompt_service, "PROMPT_VERSION", "v99")
    try:
        with get_session_factory()() as db:
            seeded = prompt_service.seed_default_template(db)
            db.commit()
            rows = {row.version: row for row in prompt_service.list_templates(db)}
            active = prompt_service.active_template(db)

        assert seeded.version == "v99"
        assert active is not None and active.version == "v99"
        assert rows["v99"].is_active is True
        assert rows[PROMPT_VERSION].id == current_id
        assert rows[PROMPT_VERSION].is_active is False
        assert rows["v1"].id == legacy_id
        assert rows["v1"].is_active is False
        assert rows["v1"].system_prompt == "hand-edited v1 copy"
    finally:
        # ``prompt_templates`` is not wiped between tests, so put the seeded state back.
        with get_session_factory()() as db:
            for row in prompt_service.list_templates(db):
                if row.id != current_id:
                    db.delete(row)
            db.flush()
            prompt_service.activate_template(db, current_id)
            db.commit()


def test_seeding_never_overwrites_a_hand_edited_template(client) -> None:
    with get_session_factory()() as db:
        template = prompt_service.active_template(db)
        assert template is not None
        original = template.system_prompt
        try:
            template.system_prompt = "Custom hand edit."
            db.commit()
            prompt_service.seed_default_template(db)
            db.commit()
            active = prompt_service.active_template(db)
            assert active is not None
            assert active.system_prompt == "Custom hand edit."
        finally:
            template.system_prompt = original
            db.commit()


def remove_photos(product_id: int) -> None:
    """Delete a product's photos so generation has nothing to work from."""
    with get_session_factory()() as session:
        session.execute(delete(Photo).where(Photo.product_id == product_id))
        session.commit()


# --------------------------------------------------------------------------- #
# Session B: grounded category allocation over HTTP (eBay UK / tree 3)
# --------------------------------------------------------------------------- #
def test_generate_grounds_the_category_and_returns_grounding_warnings(
    client, inbox: Path, gb_ebay
) -> None:
    fake, _settings = gb_ebay
    seeded = seed_product(client, inbox)

    response = client.post(GENERATE.format(product_id=seeded.product_id), json={"force": False})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["succeeded"] is True
    assert body["provider_calls"] == 2  # identify pre-pass + draft
    assert body["product"]["category_id"] == "15687"
    assert body["product"]["category_name"] == "Men's T-Shirts"
    assert body["product"]["category_path"] == "Clothing & Accessories > Men's T-Shirts"
    assert body["product"]["category_source"] == "ai"
    assert [row["category_id"] for row in body["product"]["category_candidates"]] == [
        "15687",
        "11450",
        "15690",
    ]
    assert [row["selectable"] for row in body["product"]["category_candidates"]] == [
        True,
        False,
        True,
    ]
    assert any("USED_GOOD replaced by USED_EXCELLENT" in warning for warning in body["warnings"])
    # The only auxiliary call is the identify pre-pass: no aspect-fill call was needed.
    assert body["generation"]["aux_provider_calls"] == 1
    assert fake.suggestion_lookups == [
        {"q": "Vintage Band Graphic T-Shirt Black Cotton Short Sleeve Tee"}
    ]

    detail = client.get(f"/api/v1/products/{seeded.product_id}").json()
    assert detail["category_source"] == "ai"
    assert len(detail["category_candidates"]) == 3


def test_generate_reports_ebay_failures_as_non_fatal_warnings(
    client, inbox: Path, gb_ebay
) -> None:
    fake, _settings = gb_ebay
    fake.suggestion_failure_status = 403
    seeded = seed_product(client, inbox)

    response = client.post(GENERATE.format(product_id=seeded.product_id), json={"force": False})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["succeeded"] is True
    assert body["product"]["category_id"] is None
    assert body["product"]["title"]
    assert any(
        "Category suggestions are unavailable" in warning for warning in body["warnings"]
    )
