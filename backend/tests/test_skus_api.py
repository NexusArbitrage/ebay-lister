"""HTTP contract for the SKU label endpoints (PLAN.md §4.2)."""

from __future__ import annotations

import re

from app.db.base import get_session_factory
from app.db.enums import SkuStatus
from app.models.product import Product
from app.models.sku import Sku, SkuBatch
from sqlalchemy import select

_PDF_PAGE = re.compile(rb"/Type\s*/Page\b")


def create_batch(client, **payload) -> dict:
    response = client.post("/api/v1/skus/batches", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def assign_sku(code: str, title: str = "Vintage brass lamp") -> None:
    """Mark a SKU as assigned and give it a product (Step 3 does this for real)."""
    with get_session_factory()() as session:
        sku = session.execute(select(Sku).where(Sku.code == code)).scalar_one()
        sku.status = SkuStatus.ASSIGNED
        session.add(Product(sku_id=sku.id, sku_code=sku.code, title=title))
        session.commit()


def test_layouts_endpoint_lists_the_presets(client) -> None:
    response = client.get("/api/v1/skus/layouts")

    assert response.status_code == 200
    body = response.json()
    assert body["default"] == "avery_5160"
    keys = [item["key"] for item in body["items"]]
    assert keys == ["avery_5160", "avery_5163", "a4_3x8", "thermal_50x25"]

    avery = body["items"][0]
    assert avery["is_default"] is True
    assert avery["per_page"] == 30
    assert avery["columns"] == 3 and avery["rows"] == 10
    assert set(avery) == {
        "key",
        "name",
        "description",
        "page",
        "page_width_mm",
        "page_height_mm",
        "columns",
        "rows",
        "per_page",
        "cell_width_mm",
        "cell_height_mm",
        "is_default",
    }


def test_create_batch_issues_codes(client) -> None:
    body = create_batch(client, count=30, label="Kitchen batch")

    assert body["prefix"] == "SKU"
    assert body["count"] == 30
    assert body["first_code"] == "SKU-0001"
    assert body["last_code"] == "SKU-0030"
    assert body["layout"] == "avery_5160"
    assert body["layout_name"].startswith("Avery 5160")
    assert body["page_count"] == 1
    assert body["generated"] == 30
    assert body["assigned"] == 0
    assert body["voided"] == 0
    assert body["pdf_path"] is None
    assert body["pdf_available"] is False
    assert body["label"] == "Kitchen batch"
    assert body["created_at"].endswith("Z")
    assert [sku["code"] for sku in body["skus"]] == [f"SKU-{number:04d}" for number in range(1, 31)]
    assert all(sku["status"] == "GENERATED" for sku in body["skus"])


def test_create_batch_honours_overrides(client) -> None:
    body = create_batch(
        client,
        count=4,
        prefix="bag",
        padding=5,
        separator="_",
        layout="thermal_50x25",
        qr_size_mm=20,
        include_text=False,
    )

    assert body["prefix"] == "BAG"
    assert body["layout"] == "thermal_50x25"
    assert body["qr_size_mm"] == 20
    assert body["include_text"] is False
    assert body["page_count"] == 4
    assert body["first_code"] == "BAG_00001"
    assert body["last_code"] == "BAG_00004"


def test_batch_list_and_detail(client) -> None:
    first = create_batch(client, count=5, label="first sheet")
    second = create_batch(client, count=2, label="second sheet")

    listed = client.get("/api/v1/skus/batches?page=1&page_size=1")
    assert listed.status_code == 200
    page = listed.json()
    assert page["total"] == 2
    assert page["page"] == 1 and page["page_size"] == 1
    assert [batch["id"] for batch in page["items"]] == [second["id"]]

    detail = client.get(f"/api/v1/skus/batches/{first['id']}")
    assert detail.status_code == 200
    body = detail.json()
    assert body["label"] == "first sheet"
    assert len(body["skus"]) == 5
    assert [sku["code"] for sku in body["skus"]] == [f"SKU-{n:04d}" for n in range(1, 6)]


def test_label_sheet_pdf_is_generated_and_cached(client) -> None:
    batch = create_batch(client, count=30)

    first = client.get(f"/api/v1/skus/batches/{batch['id']}/label-sheet.pdf")
    assert first.status_code == 200
    assert first.headers["content-type"] == "application/pdf"
    assert first.content.startswith(b"%PDF")
    assert len(_PDF_PAGE.findall(first.content)) == 1
    assert b"SKU-0001" in first.content
    assert b"SKU-0030" in first.content

    detail = client.get(f"/api/v1/skus/batches/{batch['id']}").json()
    assert detail["pdf_available"] is True
    assert detail["pdf_path"].startswith("batch-")
    assert detail["pdf_path"].endswith(".pdf")

    second = client.get(f"/api/v1/skus/batches/{batch['id']}/label-sheet.pdf")
    assert second.status_code == 200
    assert second.content == first.content  # served from the cached file


def test_regenerate_forces_a_rebuild(client) -> None:
    batch = create_batch(client, count=2)
    client.get(f"/api/v1/skus/batches/{batch['id']}/label-sheet.pdf")
    detail = client.get(f"/api/v1/skus/batches/{batch['id']}").json()

    from app.core.paths import get_data_paths

    pdf_path = get_data_paths().labels / detail["pdf_path"]
    pdf_path.write_bytes(b"stale")

    response = client.post(f"/api/v1/skus/batches/{batch['id']}/regenerate")
    assert response.status_code == 200
    assert response.json()["pdf_available"] is True
    assert pdf_path.read_bytes().startswith(b"%PDF")


def test_sku_directory_filters_and_pagination(client) -> None:
    batch = create_batch(client, count=4, prefix="DIR")
    codes = [sku["code"] for sku in batch["skus"]]
    client.post(f"/api/v1/skus/{codes[1]}/void")

    all_skus = client.get("/api/v1/skus").json()
    assert all_skus["total"] == 4
    assert all_skus["items"][0]["code"] == codes[-1]

    voided = client.get("/api/v1/skus?status=VOID").json()
    assert voided["total"] == 1
    assert voided["items"][0]["code"] == codes[1]
    assert voided["items"][0]["voided_at"] is not None

    searched = client.get("/api/v1/skus?q=dir-000").json()
    assert searched["total"] == 4

    filtered = client.get(f"/api/v1/skus?batch_id={batch['id']}&page_size=2").json()
    assert filtered["total"] == 4
    assert len(filtered["items"]) == 2
    assert filtered["page_size"] == 2


def test_sku_detail_includes_the_linked_product(client) -> None:
    batch = create_batch(client, count=1, prefix="LINK")
    code = batch["skus"][0]["code"]

    empty = client.get(f"/api/v1/skus/{code}")
    assert empty.status_code == 200
    assert empty.json()["product"] is None

    assign_sku(code)

    detail = client.get(f"/api/v1/skus/{code}")
    assert detail.status_code == 200
    body = detail.json()
    assert body["status"] == "ASSIGNED"
    assert body["product"]["title"] == "Vintage brass lamp"
    assert body["product"]["status"] == "DRAFT"


def test_single_label_pdf(client) -> None:
    batch = create_batch(client, count=1, prefix="ONE")
    code = batch["skus"][0]["code"]

    response = client.get(f"/api/v1/skus/{code}/label.pdf?qr_size_mm=20")

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    assert "inline" in response.headers["content-disposition"]
    assert response.content.startswith(b"%PDF")
    assert len(_PDF_PAGE.findall(response.content)) == 1


def count_rows(model) -> int:
    """Total rows in a table — the reprint tests assert that number never moves."""
    with get_session_factory()() as session:
        return len(session.execute(select(model)).scalars().all())


def test_print_labels_renders_copies_of_one_code(client) -> None:
    batch = create_batch(client, count=2, prefix="PRINT")
    codes = [sku["code"] for sku in batch["skus"]]

    response = client.post(
        "/api/v1/skus/labels.pdf",
        json={"items": [{"sku_code": codes[0], "copies": 3}], "layout": "thermal_50x25"},
    )

    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/pdf"
    assert "inline" in response.headers["content-disposition"]
    assert response.content.startswith(b"%PDF")
    # A roll holds one label per page, so three copies really are three labels.
    assert len(_PDF_PAGE.findall(response.content)) == 3
    assert response.content.count(codes[0].encode()) == 3
    assert codes[1].encode() not in response.content


def test_print_labels_is_a_reprint_and_mints_nothing(client) -> None:
    batch = create_batch(client, count=2, prefix="REPRINT")
    codes = [sku["code"] for sku in batch["skus"]]
    skus_before = count_rows(Sku)
    batches_before = count_rows(SkuBatch)

    response = client.post(
        "/api/v1/skus/labels.pdf",
        # Lowercase and unpadded on purpose: the code is normalised like `GET /skus/{code}`.
        json={"items": [{"sku_code": codes[0].lower()}, {"sku_code": codes[1], "copies": 2}]},
    )

    assert response.status_code == 200, response.text
    assert count_rows(Sku) == skus_before
    assert count_rows(SkuBatch) == batches_before
    # No batch gained a cached sheet, and the sheet is one Letter page for three labels.
    detail = client.get(f"/api/v1/skus/batches/{batch['id']}").json()
    assert detail["pdf_path"] is None
    assert detail["pdf_available"] is False
    assert len(_PDF_PAGE.findall(response.content)) == 1
    assert response.content.index(codes[0].encode()) < response.content.index(codes[1].encode())


def test_print_labels_reports_every_unknown_code(client) -> None:
    batch = create_batch(client, count=1, prefix="KNOWN")
    code = batch["skus"][0]["code"]

    response = client.post(
        "/api/v1/skus/labels.pdf",
        json={
            "items": [
                {"sku_code": code},
                {"sku_code": "NOPE-0001"},
                {"sku_code": "NOPE-0002"},
            ]
        },
    )

    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "SKU_NOT_FOUND"
    assert error["details"]["missing"] == ["NOPE-0001", "NOPE-0002"]


def test_print_labels_and_single_label_refuse_a_void_code(client) -> None:
    batch = create_batch(client, count=1, prefix="BURNT")
    code = batch["skus"][0]["code"]
    assert client.post(f"/api/v1/skus/{code}/void").status_code == 200

    response = client.post("/api/v1/skus/labels.pdf", json={"items": [{"sku_code": code}]})
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "SKU_VOID"
    assert error["details"]["codes"] == [code]

    single = client.get(f"/api/v1/skus/{code}/label.pdf")
    assert single.status_code == 409
    assert single.json()["error"]["code"] == "SKU_VOID"


def test_print_labels_rejects_bad_payloads(client) -> None:
    batch = create_batch(client, count=1, prefix="CAPS")
    code = batch["skus"][0]["code"]

    for payload in (
        {"items": []},
        {"items": [{"sku_code": ""}]},
        {"items": [{"sku_code": code, "copies": 0}]},
        {"items": [{"sku_code": code, "copies": 51}]},
        # A repeated code is a 422 — `copies` is how you ask for more of one label.
        {"items": [{"sku_code": code}, {"sku_code": code}]},
        # 11 × 50 = 550 labels, over the 500-label ceiling for one PDF.
        {"items": [{"sku_code": code, "copies": 50}] * 11},
        {"items": [{"sku_code": code}], "layout": "avery_9999"},
        {"items": [{"sku_code": code}], "qr_size_mm": 200},
        {"items": [{"sku_code": code}], "surprise": True},
    ):
        response = client.post("/api/v1/skus/labels.pdf", json=payload)
        assert response.status_code == 422, payload


def test_print_labels_caps_the_number_of_skus(client) -> None:
    too_many = {"items": [{"sku_code": f"MANY-{number:04d}"} for number in range(201)]}

    response = client.post("/api/v1/skus/labels.pdf", json=too_many)

    assert response.status_code == 422


def test_single_label_pdf_honours_copies(client) -> None:
    batch = create_batch(client, count=1, prefix="MULTI")
    code = batch["skus"][0]["code"]

    response = client.get(f"/api/v1/skus/{code}/label.pdf?copies=3")

    assert response.status_code == 200
    assert len(_PDF_PAGE.findall(response.content)) == 3
    # One printed code per page, plus the one PDF title that names it.
    assert response.content.count(code.encode()) == 4

    assert client.get(f"/api/v1/skus/{code}/label.pdf?copies=0").status_code == 422
    assert client.get(f"/api/v1/skus/{code}/label.pdf?copies=51").status_code == 422


def test_void_generated_sku_succeeds(client) -> None:
    batch = create_batch(client, count=2, prefix="VD")
    code = batch["skus"][0]["code"]

    response = client.post(f"/api/v1/skus/{code}/void")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "VOID"
    assert body["voided_at"].endswith("Z")

    # The sequence keeps going forward; there is no recycling.
    follow_up = create_batch(client, count=1, prefix="VD")
    assert follow_up["skus"][0]["code"] == "VD-0003"


def test_void_assigned_sku_returns_409(client) -> None:
    batch = create_batch(client, count=1, prefix="KEEP")
    code = batch["skus"][0]["code"]
    assign_sku(code)

    response = client.post(f"/api/v1/skus/{code}/void")

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "SKU_ASSIGNED"
    assert error["details"]["code"] == code


def test_void_unassigned_in_batch(client) -> None:
    batch = create_batch(client, count=4, prefix="BATCH")
    codes = [sku["code"] for sku in batch["skus"]]
    client.post(f"/api/v1/skus/{codes[0]}/void")
    assign_sku(codes[1])

    response = client.post(f"/api/v1/skus/batches/{batch['id']}/void-unassigned")

    assert response.status_code == 200
    body = response.json()
    assert body["batch_id"] == batch["id"]
    assert body["count"] == 2
    assert body["voided"] == [codes[2], codes[3]]

    detail = client.get(f"/api/v1/skus/batches/{batch['id']}").json()
    assert detail["generated"] == 0
    assert detail["assigned"] == 1
    assert detail["voided"] == 3


def test_missing_resources_return_404(client) -> None:
    for path, code in (
        ("/api/v1/skus/batches/999999", "BATCH_NOT_FOUND"),
        ("/api/v1/skus/NOPE-0001", "SKU_NOT_FOUND"),
        ("/api/v1/skus/NOPE-0001/label.pdf", "SKU_NOT_FOUND"),
    ):
        response = client.get(path)
        assert response.status_code == 404, path
        assert response.json()["error"]["code"] == code

    voided = client.post("/api/v1/skus/batches/999999/void-unassigned")
    assert voided.status_code == 404
    assert voided.json()["error"]["code"] == "BATCH_NOT_FOUND"


def test_invalid_batch_payloads_return_422(client) -> None:
    for payload in (
        {"count": 0},
        {"count": 501},
        {"count": 1, "layout": "avery_9999"},
        {"count": 1, "prefix": "bad prefix!"},
        {"count": 1, "qr_size_mm": 200},
    ):
        response = client.post("/api/v1/skus/batches", json=payload)
        assert response.status_code == 422, payload
        assert response.json()["error"]["code"] in {"VALIDATION_ERROR"}

    # A rejected request must not consume numbers.
    first = create_batch(client, count=1)
    assert first["first_code"] == "SKU-0001"


def test_openapi_documents_the_label_routes(client) -> None:
    schema = client.get("/openapi.json").json()

    for path in (
        "/api/v1/skus/layouts",
        "/api/v1/skus/batches",
        "/api/v1/skus/batches/{batch_id}",
        "/api/v1/skus/batches/{batch_id}/label-sheet.pdf",
        "/api/v1/skus/batches/{batch_id}/regenerate",
        "/api/v1/skus/batches/{batch_id}/void-unassigned",
        "/api/v1/skus/labels.pdf",
        "/api/v1/skus",
        "/api/v1/skus/{code}",
        "/api/v1/skus/{code}/label.pdf",
        "/api/v1/skus/{code}/void",
    ):
        assert path in schema["paths"], path
