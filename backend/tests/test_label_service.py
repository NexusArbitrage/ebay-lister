"""Label sheet rendering: preset registry, pagination, caching and single labels."""

from __future__ import annotations

import re

import pytest
from app.core.exceptions import ValidationAppError
from app.services import label_service, sku_service

#: reportlab writes one ``/Type /Page`` object per page (``/Type /Pages`` is the tree,
#: and ``\b`` keeps it from matching).
_PDF_PAGE = re.compile(rb"/Type\s*/Page\b")


def count_pdf_pages(data: bytes) -> int:
    return len(_PDF_PAGE.findall(data))


def test_registry_matches_the_locked_presets() -> None:
    assert set(label_service.LAYOUT_PRESETS) == {
        "avery_5160",
        "avery_5163",
        "a4_3x8",
        "thermal_50x25",
    }
    assert label_service.DEFAULT_LAYOUT == "avery_5160"
    assert label_service.LAYOUT_PRESETS["avery_5160"].per_page == 30
    assert label_service.LAYOUT_PRESETS["avery_5163"].per_page == 10
    assert label_service.LAYOUT_PRESETS["a4_3x8"].per_page == 24
    assert label_service.LAYOUT_PRESETS["thermal_50x25"].per_page == 1


def test_every_cell_fits_inside_its_page() -> None:
    """Cells are clamped to the printable area — nothing may be drawn off-page."""
    for key, preset in label_service.LAYOUT_PRESETS.items():
        cell_width, cell_height = preset.effective_cell_mm
        origins = preset.cell_origins()

        assert len(origins) == preset.columns * preset.rows == preset.per_page, key
        assert cell_width > 0 and cell_height > 0, key
        for x, y in origins:
            assert 0 <= x and x + cell_width <= preset.page_width_mm + 1e-6, key
            assert 0 <= y and y + cell_height <= preset.page_height_mm + 1e-6, key


def test_page_count_math() -> None:
    assert label_service.page_count("avery_5160", 30) == 1
    assert label_service.page_count("avery_5160", 31) == 2
    assert label_service.page_count("avery_5160", 35) == 2
    assert label_service.page_count("avery_5163", 11) == 2
    assert label_service.page_count("a4_3x8", 24) == 1
    assert label_service.page_count("a4_3x8", 25) == 2
    assert label_service.page_count("thermal_50x25", 3) == 3
    assert label_service.page_count("avery_5160", 0) == 1


def test_unknown_layout_is_rejected() -> None:
    assert "Avery" in label_service.get_preset("avery_5160").name
    with pytest.raises(ValidationAppError) as excinfo:
        label_service.get_preset("does_not_exist")
    assert excinfo.value.status_code == 422
    assert "avery_5160" in str(excinfo.value.details["layout"])


def test_batch_pdf_paginates_the_sheet(db_session) -> None:
    """35 labels on a 30-per-page preset produce a two-page PDF."""
    batch = sku_service.create_batch(db_session, count=35, prefix="PAGES")
    db_session.commit()

    path = label_service.generate_batch_pdf(batch, list(batch.skus))
    data = path.read_bytes()

    assert data.startswith(b"%PDF")
    assert count_pdf_pages(data) == 2
    assert b"PAGES-0001" in data  # the readable code is printed under the QR
    assert b"PAGES-0035" in data
    assert path.name == batch.pdf_path
    assert path.suffix == ".pdf"
    assert path.parent.name == "labels"


def test_exactly_one_page_for_thirty_labels(db_session) -> None:
    batch = sku_service.create_batch(db_session, count=30, prefix="ONE30")
    db_session.commit()

    data = label_service.generate_batch_pdf(batch, list(batch.skus)).read_bytes()

    assert count_pdf_pages(data) == 1


def test_thermal_layout_is_one_label_per_page(db_session) -> None:
    batch = sku_service.create_batch(
        db_session, count=3, prefix="THERM", layout="thermal_50x25", qr_size_mm=20
    )
    db_session.commit()

    data = label_service.generate_batch_pdf(batch, list(batch.skus)).read_bytes()

    assert count_pdf_pages(data) == 3
    assert b"THERM-0001" in data


def test_cached_pdf_is_reused_until_forced(db_session) -> None:
    batch = sku_service.create_batch(db_session, count=2, prefix="CACHE")
    db_session.commit()

    path = label_service.generate_batch_pdf(batch, list(batch.skus))
    assert path.exists()
    path.write_bytes(b"stale-but-cached")

    reused = label_service.generate_batch_pdf(batch, list(batch.skus))
    assert reused == path
    assert path.read_bytes() == b"stale-but-cached"

    regenerated = label_service.generate_batch_pdf(batch, list(batch.skus), force=True)
    assert regenerated == path
    assert path.read_bytes().startswith(b"%PDF")


def test_missing_pdf_is_rebuilt_even_without_force(db_session) -> None:
    batch = sku_service.create_batch(db_session, count=1, prefix="GONE")
    db_session.commit()

    path = label_service.generate_batch_pdf(batch, list(batch.skus))
    path.unlink()

    rebuilt = label_service.generate_batch_pdf(batch, list(batch.skus))
    assert rebuilt.read_bytes().startswith(b"%PDF")


def test_include_text_can_be_switched_off(db_session) -> None:
    batch = sku_service.create_batch(db_session, count=1, prefix="NOTEXT", include_text=False)
    db_session.commit()

    data = label_service.generate_batch_pdf(batch, list(batch.skus)).read_bytes()

    assert b"NOTEXT-0001" not in data


def test_single_label_pdf_is_one_sized_page(db_session) -> None:
    batch = sku_service.create_batch(db_session, count=1, prefix="SINGLE")
    db_session.commit()
    sku = batch.skus[0]

    pdf = label_service.generate_single_label_pdf(sku, qr_size_mm=20)

    assert pdf.startswith(b"%PDF")
    assert count_pdf_pages(pdf) == 1
    assert sku.code.encode() in pdf


def test_on_demand_sheet_keeps_request_order_not_counter_order() -> None:
    """A reprint follows the operator's list: later code first, no sorting by sequence."""
    pdf = label_service.render_labels_pdf(
        ["SKU-0009", "SKU-0002"], layout="avery_5160", qr_size_mm=20
    )

    assert pdf.startswith(b"%PDF")
    assert count_pdf_pages(pdf) == 1
    assert pdf.index(b"SKU-0009") < pdf.index(b"SKU-0002")


def test_on_demand_sheet_repeats_a_code_once_per_copy() -> None:
    pdf = label_service.render_labels_pdf(
        ["SKU-0007", "SKU-0007", "SKU-0001"], layout="avery_5160", qr_size_mm=20
    )

    assert pdf.count(b"SKU-0007") == 2
    assert pdf.count(b"SKU-0001") == 1


def test_on_demand_sheet_paginates_by_the_preset() -> None:
    avery = label_service.render_labels_pdf(["SKU-0001"] * 31, layout="avery_5160")
    assert count_pdf_pages(avery) == 2

    # A warm roll holds one label per page: three copies are three pages.
    thermal = label_service.render_labels_pdf(["SKU-0001"] * 3, layout="thermal_50x25")
    assert count_pdf_pages(thermal) == 3


def test_on_demand_sheet_refuses_more_labels_than_the_cap() -> None:
    with pytest.raises(ValidationAppError) as excinfo:
        label_service.render_labels_pdf(["SKU-0001"] * (label_service.MAX_LABELS_PER_PDF + 1))

    assert excinfo.value.status_code == 422
    assert "labels" in excinfo.value.details


def test_single_label_copies_repeat_the_sized_page(db_session) -> None:
    batch = sku_service.create_batch(db_session, count=1, prefix="COPIES")
    db_session.commit()
    sku = batch.skus[0]

    pdf = label_service.generate_single_label_pdf(sku, qr_size_mm=20, copies=3)

    assert count_pdf_pages(pdf) == 3
    # One printed code per page, plus the one PDF title that names it.
    assert pdf.count(sku.code.encode()) == 4


def test_single_label_rejects_a_zero_or_oversized_copy_count(db_session) -> None:
    batch = sku_service.create_batch(db_session, count=1, prefix="BADCOPY")
    db_session.commit()
    sku = batch.skus[0]

    for copies in (0, label_service.MAX_LABELS_PER_PDF + 1):
        with pytest.raises(ValidationAppError) as excinfo:
            label_service.generate_single_label_pdf(sku, copies=copies)
        assert excinfo.value.status_code == 422


def test_rendered_cell_sizes_stay_within_nominal() -> None:
    """A4 cells shrink to fit vertically; Avery cells keep their nominal size."""
    avery = label_service.get_preset("avery_5160")
    assert avery.effective_cell_mm == pytest.approx((66.675, 25.4), abs=0.01)

    a4 = label_service.get_preset("a4_3x8")
    assert a4.effective_cell_mm[0] == pytest.approx(a4.cell_width_mm)
    assert a4.effective_cell_mm[1] <= a4.cell_height_mm
