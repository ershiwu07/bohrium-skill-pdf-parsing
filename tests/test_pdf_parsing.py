"""Comprehensive unit and integration tests for Track 1 Scientific PDF Parsing Skill."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import parse_scientific_pdf as psp
import verify_parse as vp


# ---------------------------------------------------------------------------
# Pure-Python Minimal PDF Generator (writes ONLY to pytest tmp_path, never repo)
# ---------------------------------------------------------------------------


def _build_minimal_pdf(page_streams: list[str], *, width: int = 612, height: int = 792) -> bytes:
    """Construct a valid multi-page uncompressed PDF 1.4 byte payload with Helvetica & Bold."""
    objects: list[bytes] = []

    def add_obj(body: str | bytes) -> int:
        raw = body.encode("latin-1") if isinstance(body, str) else body
        objects.append(raw)
        return len(objects)

    font_reg_id = add_obj("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    font_bold_id = add_obj("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")

    pages_placeholder_idx = len(objects)
    objects.append(b"")  # placeholder for /Pages

    page_ids: list[int] = []
    for stream_str in page_streams:
        stream_bytes = stream_str.encode("latin-1")
        content_id = add_obj(
            f"<< /Length {len(stream_bytes)} >>\nstream\n".encode("latin-1")
            + stream_bytes
            + b"\nendstream"
        )
        page_id = add_obj(
            f"<< /Type /Page /Parent {pages_placeholder_idx + 1} 0 R "
            f"/MediaBox [0 0 {width} {height}] "
            f"/Resources << /Font << /F1 {font_reg_id} 0 R /F2 {font_bold_id} 0 R >> >> "
            f"/Contents {content_id} 0 R >>"
        )
        page_ids.append(page_id)

    kids_str = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[pages_placeholder_idx] = (
        f"<< /Type /Pages /Kids [ {kids_str} ] /Count {len(page_ids)} >>".encode("latin-1")
    )
    catalog_id = add_obj(f"<< /Type /Catalog /Pages {pages_placeholder_idx + 1} 0 R >>")

    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for idx, obj_body in enumerate(objects, 1):
        offsets.append(len(out))
        out.extend(f"{idx} 0 obj\n".encode("latin-1"))
        out.extend(obj_body)
        out.extend(b"\nendobj\n")

    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode("latin-1"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("latin-1"))
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n".encode("latin-1")
    )
    return bytes(out)


def _pdf_text(font_tag: str, size: int, x: int, y_pdf: int, text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return f"BT /{font_tag} {size} Tf {x} {y_pdf} Td ({escaped}) Tj ET\n"


def _pdf_hline(x0: int, x1: int, y_pdf: int, width_pt: float = 0.8) -> str:
    return f"{width_pt} w {x0} {y_pdf} m {x1} {y_pdf} l S\n"


# ---------------------------------------------------------------------------
# 1. Reading Order: XY-Cut on Double-Column + Wide Banner + Wide Figure
# ---------------------------------------------------------------------------


def test_xy_cut_mixed_double_column_and_wide_figure() -> None:
    blocks = [
        # Intentionally shuffled input order to verify geometric reconstruction
        psp.TextBlock("left2", 1, "page:1", (50, 560, 285, 700), "Left column bottom."),
        psp.TextBlock("right1", 1, "page:1", (315, 190, 550, 390), "Right column top."),
        psp.TextBlock("title", 1, "page:1", (50, 50, 550, 95), "Full-Width Scientific Title", avg_font_size=16.0, is_bold=True),
        psp.TextBlock("right2", 1, "page:1", (315, 560, 550, 700), "Right column bottom."),
        psp.TextBlock("wide_fig", 1, "page:1", (60, 415, 540, 535), "Figure 1: Wide spanning experimental setup.", role="caption"),
        psp.TextBlock("abstract", 1, "page:1", (50, 105, 550, 165), "Abstract spanning both columns."),
        psp.TextBlock("left1", 1, "page:1", (50, 190, 285, 390), "Left column top."),
    ]
    ordered = psp.xy_cut_order(blocks, page_width=600.0, page_height=800.0)
    assert [b.block_id for b in ordered] == [
        "title",
        "abstract",
        "left1",
        "right1",
        "wide_fig",
        "left2",
        "right2",
    ]


def test_xy_cut_three_columns_and_slight_overhang() -> None:
    blocks = [
        psp.TextBlock("c3_t", 1, "page:1", (410, 100, 560, 220), "Col 3 top"),
        psp.TextBlock("c1_b", 1, "page:1", (40, 250, 190, 360), "Col 1 bot"),
        psp.TextBlock("c2_t", 1, "page:1", (225, 100, 375, 220), "Col 2 top"),
        psp.TextBlock("c1_t", 1, "page:1", (40, 100, 194, 220), "Col 1 top slight overhang"),
        psp.TextBlock("c3_b", 1, "page:1", (410, 250, 560, 360), "Col 3 bot"),
        psp.TextBlock("c2_b", 1, "page:1", (225, 250, 375, 360), "Col 2 bot"),
    ]
    ordered = psp.xy_cut_order(blocks, page_width=600.0, page_height=800.0)
    assert [b.block_id for b in ordered] == ["c1_t", "c1_b", "c2_t", "c2_b", "c3_t", "c3_b"]


# ---------------------------------------------------------------------------
# 2. Noise Filtering vs Footnote & Caption Protection
# ---------------------------------------------------------------------------


def test_noise_filtering_preserves_footnotes_and_captions() -> None:
    pages = []
    for p in (1, 2, 3):
        blocks = [
            psp.TextBlock(f"p{p}_hdr", p, f"page:{p}", (60, 28, 540, 44), f"Journal of Physics Vol. 18 | Page {p}", avg_font_size=8.5),
            psp.TextBlock(f"p{p}_ln", p, f"page:{p}", (18, 120, 42, 420), "001\n002\n003\n004", avg_font_size=8.0),
            psp.TextBlock(f"p{p}_stamp", p, f"page:{p}", (12, 220, 26, 620), "arXiv:2501.00001v1", avg_font_size=8.0, rotation=90.0),
            psp.TextBlock(f"p{p}_body", p, f"page:{p}", (60, 140, 540, 560), f"Main body prose on page {p} describing measurements.", avg_font_size=10.0),
            psp.TextBlock(f"p{p}_cap", p, f"page:{p}", (60, 680, 540, 705), f"Figure {p}: Measured thermal conductivity.", avg_font_size=9.0),
            psp.TextBlock(f"p{p}_ftr", p, f"page:{p}", (270, 748, 330, 764), f"- {p} -", avg_font_size=8.5),
        ]
        vlines: list[psp.VectorLine] = []
        if p == 2:
            blocks.append(
                psp.TextBlock(
                    "p2_fn", 2, "page:2", (60, 706, 310, 735),
                    "1 Corresponding author: researcher@lab.edu; supported by Grant 123.",
                    avg_font_size=8.0,
                )
            )
            # Normal-sized body prose near bottom (counterexample: must stay body, not footnote/footer)
            blocks.append(
                psp.TextBlock(
                    "p2_low_body", 2, "page:2", (320, 635, 540, 695),
                    "This lower-column paragraph continues the main experimental analysis with normal font size.",
                    avg_font_size=10.0,
                )
            )
            vlines.append(psp.VectorLine(60.0, 696.0, 210.0, 696.0))
        pages.append(psp.PageLayout(p, f"page:{p}", 600.0, 792.0, blocks=tuple(blocks), vector_lines=tuple(vlines)))

    classified = psp.classify_page_noise_and_roles(pages)
    p2_roles = {b.block_id: b.role for b in classified[1].blocks}
    assert p2_roles["p2_hdr"] == "running_header"
    assert p2_roles["p2_ftr"] == "running_footer"
    assert p2_roles["p2_ln"] == "line_number"
    assert p2_roles["p2_stamp"] == "margin_stamp"
    assert p2_roles["p2_cap"] == "caption"
    assert p2_roles["p2_fn"] == "footnote"
    assert p2_roles["p2_low_body"] == "body"


# ---------------------------------------------------------------------------
# 3. Booktabs Three-Line Table Reconstruction
# ---------------------------------------------------------------------------


def test_booktabs_three_line_table_with_spanning_headers() -> None:
    words = [
        # Row 0 (spanning group header)
        psp.WordBox("Model", (70, 125, 110, 137)),
        psp.WordBox("Dataset", (220, 125, 260, 137)),
        psp.WordBox("A", (264, 125, 274, 137)),
        psp.WordBox("Dataset", (400, 125, 440, 137)),
        psp.WordBox("B", (444, 125, 454, 137)),
        # Row 1 (leaf header)
        psp.WordBox("Acc", (185, 145, 205, 157)),
        psp.WordBox("(%)", (209, 145, 228, 157)),
        psp.WordBox("F1", (275, 145, 290, 157)),
        psp.WordBox("(%)", (294, 145, 313, 157)),
        psp.WordBox("Acc", (365, 145, 385, 157)),
        psp.WordBox("(%)", (389, 145, 408, 157)),
        psp.WordBox("F1", (455, 145, 470, 157)),
        psp.WordBox("(%)", (474, 145, 493, 157)),
        # Data rows below midrule (y=165)
        psp.WordBox("Baseline", (70, 175, 118, 187)),
        psp.WordBox("81.2", (190, 175, 220, 187)),
        psp.WordBox("79.4", (278, 175, 308, 187)),
        psp.WordBox("75.0", (370, 175, 400, 187)),
        psp.WordBox("73.1", (458, 175, 488, 187)),
        psp.WordBox("Proposed", (70, 195, 122, 207)),
        psp.WordBox("88.5", (190, 195, 220, 207)),
        psp.WordBox("87.1", (278, 195, 308, 207)),
        psp.WordBox("83.4", (370, 195, 400, 207)),
        psp.WordBox("82.0", (458, 195, 488, 207)),
    ]
    vlines = [
        psp.VectorLine(65, 118, 510, 118),  # toprule
        psp.VectorLine(65, 165, 510, 165),  # midrule
        psp.VectorLine(65, 215, 510, 215),  # bottomrule
    ]
    blocks = [
        psp.TextBlock("cap", 1, "page:1", (65, 92, 420, 110), "Table 1. Benchmark comparison across two datasets.", role="caption")
    ]
    pg = psp.PageLayout(1, "page:1", 600.0, 792.0, blocks=tuple(blocks), words=tuple(words), vector_lines=tuple(vlines))
    tables = psp.extract_booktabs_tables_from_page(pg)

    assert len(tables) == 1
    tbl = tables[0]
    assert tbl.extraction_method == "booktabs_vector"
    assert tbl.table_label == "table 1"
    assert len(tbl.columns) == 5
    assert tbl.header_row_count_hint == 2
    assert tbl.cells[2] == ("Baseline", "81.2", "79.4", "75.0", "73.1")
    assert tbl.cells[3] == ("Proposed", "88.5", "87.1", "83.4", "82.0")
    assert any(sp.colspan >= 2 and "Dataset A" in sp.text for sp in tbl.spans)


# ---------------------------------------------------------------------------
# 4. Cross-Page Table Stitching (Positive + Counterexamples)
# ---------------------------------------------------------------------------


def _make_table_snapshot(
    page: int,
    *,
    y0: float,
    y1: float,
    rows: list[tuple[str, ...]],
    caption: str = "",
    table_label: str | None = None,
    section_text: str = "",
    body_text_below: bool = False,
    body_text_above: bool = False,
    unit_hint: str | None = None,
) -> psp.TableSnapshot:
    cols = ((60.0, y0, 200.0, y1), (220.0, y0, 360.0, y1), (380.0, y0, 520.0, y1))
    row_h = max(12.0, (y1 - y0) / max(1, len(rows)))
    cboxes = tuple(
        tuple((cols[c][0] + 2, y0 + r * row_h + 1, cols[c][2] - 2, y0 + (r + 1) * row_h - 1) for c in range(len(cols)))
        for r in range(len(rows))
    )
    return psp.TableSnapshot(
        page=page,
        physical_page_id=f"pdfobj:{100 + page}",
        bbox=(60.0, y0, 520.0, y1),
        columns=cols,
        cells=tuple(rows),
        cell_boxes=cboxes,
        page_width=600.0,
        page_height=800.0,
        section_text=section_text,
        table_index=0,
        caption=caption,
        table_label=table_label,
        unit_hint=unit_hint,
        body_text_below=body_text_below,
        body_text_above=body_text_above,
    )


def test_cross_page_table_stitching_repeated_and_headerless() -> None:
    sec_idx = psp.SectionIndex(
        entries=(psp.SectionEntry("3. Results", 1, 1, 4, "section"),),
        coverage=psp.ScanCoverage(4, 4),
    )
    # Case A: p1 -> p2 with repeated header
    t1 = _make_table_snapshot(
        1, y0=420, y1=720,
        caption="Table 1. Ablation results (%)", table_label="table 1", unit_hint="%",
        rows=[
            ("Model", "Precision (%)", "Recall (%)"),
            ("M1", "81.0%", "78.2%"),
            ("M2", "84.5%", "80.1%"),
        ],
    )
    t2 = _make_table_snapshot(
        2, y0=60, y1=260,
        caption="Table 1 (continued)", table_label="table 1",
        rows=[
            ("Model", "Precision (%)", "Recall (%)"),
            ("M3", "87.3%", "83.9%"),
        ],
    )
    res_rep = psp.ScientificTableStitcher().stitch({1: (t1,), 2: (t2,)}, sec_idx)
    assert len(res_rep.stitched_tables) == 1
    st = res_rep.stitched_tables[0]
    assert st.duplicate_header_rows_removed == 1
    assert len(st.snapshot.cells) == 4
    assert st.snapshot.cells[-1] == ("M3", "87.3%", "83.9%")
    assert st.grits.grits_top > 0.0

    # Case B: p3 -> p4 WITHOUT repeated header on p4
    t3 = _make_table_snapshot(
        3, y0=480, y1=730,
        caption="Table 2. Latency benchmark (ms)", table_label="table 2", unit_hint="ms",
        rows=[
            ("Method", "P50 (ms)", "P99 (ms)"),
            ("A", "12.4", "28.1"),
            ("B", "9.8", "21.0"),
        ],
    )
    t4 = _make_table_snapshot(
        4, y0=55, y1=220,
        rows=[
            ("C", "8.1", "18.5"),
            ("D", "7.4", "16.2"),
        ],
    )
    res_hl = psp.ScientificTableStitcher().stitch({3: (t3,), 4: (t4,)}, sec_idx)
    assert len(res_hl.stitched_tables) == 1
    st2 = res_hl.stitched_tables[0]
    assert st2.duplicate_header_rows_removed == 0
    assert len(st2.snapshot.cells) == 5
    assert st2.inherited_basis.caption == "Table 2. Latency benchmark (ms)"


def test_cross_page_table_stitching_hard_cutoff_counterexamples() -> None:
    sec_idx = psp.SectionIndex(
        entries=(psp.SectionEntry("3. Results", 1, 1, 2, "section"),),
        coverage=psp.ScanCoverage(2, 2),
    )
    base_t = _make_table_snapshot(
        1, y0=500, y1=730,
        caption="Table 1. Latency (ms)", table_label="table 1", unit_hint="ms",
        rows=[("Model", "Latency (ms)", "Throughput"), ("A", "10.0", "100")],
    )

    # Counterexample 1: Different table label even with "continued" string
    diff_lbl = _make_table_snapshot(
        2, y0=60, y1=200,
        caption="Table 2 (continued)", table_label="table 2",
        rows=[("Model", "Latency (ms)", "Throughput"), ("B", "12.0", "90")],
    )
    r1 = psp.ScientificTableStitcher().stitch({1: (base_t,), 2: (diff_lbl,)}, sec_idx)
    assert len(r1.stitched_tables) == 0
    assert any("label_table 1_vs_table 2" in c for c in r1.decisions[0].hard_cutoffs)

    # Counterexample 2: Column unit / semantic conflict (ms vs s)
    unit_conflict = _make_table_snapshot(
        2, y0=60, y1=200,
        caption="Table 1 (continued)", table_label="table 1", unit_hint="s",
        rows=[("Model", "Latency (s)", "Throughput"), ("B", "0.01", "90")],
    )
    r2 = psp.ScientificTableStitcher().stitch({1: (base_t,), 2: (unit_conflict,)}, sec_idx)
    assert len(r2.stitched_tables) == 0
    assert any("period_or_unit_conflict" in c for c in r2.decisions[0].hard_cutoffs)

    # Counterexample 3: Intervening body prose separating the two tables
    prose_prev = _make_table_snapshot(
        1, y0=500, y1=730,
        caption="Table 1. Latency (ms)", table_label="table 1",
        rows=[("Model", "Latency (ms)", "Throughput"), ("A", "10.0", "100")],
        body_text_below=True,
    )
    next_ok = _make_table_snapshot(
        2, y0=60, y1=200,
        rows=[("B", "11.0", "95")],
    )
    r3 = psp.ScientificTableStitcher().stitch({1: (prose_prev,), 2: (next_ok,)}, sec_idx)
    assert len(r3.stitched_tables) == 0
    assert "intervening_prose_below_prev_table" in r3.decisions[0].hard_cutoffs


# ---------------------------------------------------------------------------
# 5. Text Health, PUA/CID Isolation, & Formula Subscript/Superscript
# ---------------------------------------------------------------------------


def test_text_health_bad_blocks_vs_clean_greek_and_formulas() -> None:
    clean = psp.assess_text_health("For H₂O and CO₂, α = 0.05, μ = 12.4 ± 0.3 mg·kg⁻¹, R² = 0.99.")
    assert clean.healthy is True
    assert clean.status == "healthy"

    cid_bad = psp.assess_text_health("Result: (cid:12)(cid:45)(cid:88)(cid:91)")
    assert cid_bad.healthy is False
    assert cid_bad.status == "corrupted"
    assert cid_bad.cid_count == 4

    pua_bad = psp.assess_text_health("Glyphs: \ue001\ue015\ue02a broken")
    assert pua_bad.healthy is False
    assert pua_bad.pua_count == 3

    fffd_bad = psp.assess_text_health("Corrupt \ufffd\ufffd\ufffd stream")
    assert fffd_bad.healthy is False
    assert fffd_bad.replacement_count == 3

    # Span subscript / superscript reconstruction
    spans = [
        psp.TextSpan("H", (10, 10, 18, 22), font_size=10.0),
        psp.TextSpan("2", (18, 15, 23, 24), font_size=6.5),
        psp.TextSpan("O and 10", (23, 10, 65, 22), font_size=10.0),
        psp.TextSpan("-6", (65, 7, 74, 15), font_size=6.5),
    ]
    assert psp.reconstruct_line_from_spans(spans) == "H₂O and 10⁻⁶"


def test_localized_bad_block_isolation_preserves_healthy_neighbors() -> None:
    pg = psp.PageLayout(
        page=1,
        physical_page_id="pdfobj:10",
        width=600.0,
        height=800.0,
        blocks=(
            psp.TextBlock("p1_b01", 1, "pdfobj:10", (60, 80, 520, 130), "1. Introduction", avg_font_size=13.0, is_bold=True),
            psp.TextBlock("p1_b02", 1, "pdfobj:10", (60, 150, 520, 210), "Healthy experimental description with α = 0.05.", avg_font_size=10.0),
            psp.TextBlock("p1_b03", 1, "pdfobj:10", (60, 230, 520, 270), "Broken font: \ue001\ue002\ue003 (cid:42)(cid:43)", avg_font_size=10.0),
        ),
    )
    res = psp.run_parsing_pipeline_on_layouts([pg], case_id="health-test")
    assert res["status"] == "partial_with_honest_annotations"
    by_id = {b["block_id"]: b for b in res["blocks"]}
    assert by_id["p1_b02"]["health_status"] == "healthy"
    assert by_id["p1_b03"]["health_status"] == "corrupted"
    assert any(ur["code"] == "font_encoding_corrupted" and ur["block_id"] == "p1_b03" for ur in res["unreliable_regions"])
    assert "Healthy experimental description" in res["markdown"]
    assert "font_encoding_corrupted" in res["markdown"]


# ---------------------------------------------------------------------------
# 6. Section Tree Font Clustering & Selective OCR Budget
# ---------------------------------------------------------------------------


def test_multi_style_section_hierarchy_and_selective_ocr_budget(tmp_path: Path) -> None:
    pages = [
        psp.PageLayout(
            1, "page:1", 600.0, 800.0,
            blocks=(
                psp.TextBlock("t", 1, "page:1", (60, 60, 540, 100), "A Universal Study of Scientific Parsing", avg_font_size=16.0, is_bold=True),
                psp.TextBlock("s1", 1, "page:1", (60, 140, 280, 160), "I. Introduction", avg_font_size=12.0, is_bold=True),
                psp.TextBlock("b1", 1, "page:1", (60, 170, 280, 260), "Intro body text in normal font size.", avg_font_size=10.0),
                psp.TextBlock("s1_1", 1, "page:1", (310, 140, 540, 160), "1.1 Background", avg_font_size=11.0, is_bold=True),
                psp.TextBlock("b2", 1, "page:1", (310, 170, 540, 260), "Background body text in right column.", avg_font_size=10.0),
            ),
        ),
        psp.PageLayout(
            2, "page:2", 600.0, 800.0,
            blocks=(
                psp.TextBlock("m", 2, "page:2", (60, 80, 280, 100), "Methods", avg_font_size=12.0, is_bold=True),
                psp.TextBlock("app", 2, "page:2", (60, 200, 280, 220), "Appendix A: Additional Proofs", avg_font_size=11.5, is_bold=True),
            ),
        ),
    ]
    sec_idx, out_pages = psp.build_scientific_section_index(pages)
    titles = [(e.title, e.level) for e in sec_idx.entries]
    assert ("A Universal Study of Scientific Parsing", 1) in titles
    assert ("I. Introduction", 1) in titles
    assert ("1.1 Background", 2) in titles
    assert ("Methods", 1) in titles
    assert ("Appendix A: Additional Proofs", 1) in titles
    # Right column block b2 must inherit both I. Introduction and 1.1 Background
    b2 = [b for b in out_pages[0].blocks if b.block_id == "b2"][0]
    assert b2.section_path == ("I. Introduction", "1.1 Background")

    # Selective OCR budget cap check (<= MAX_OCR_PAGES = 8)
    class _DummyOcr:
        name = "dummy_ocr"
        def __init__(self) -> None:
            self.calls: list[int] = []
        def is_available(self) -> bool:
            return True
        def recognize(self, path: Path, page: int, *, timeout_seconds: float, region_bbox=None) -> psp.OcrPage:
            self.calls.append(page)
            return psp.OcrPage(page=page, text=f"OCR text p{page}", confidence=0.9, engine_name=self.name, region_bbox=region_bbox)

    dummy = _DummyOcr()
    dummy_pdf = tmp_path / "dummy.pdf"
    dummy_pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    targets = [(p, None) for p in range(1, 13)]
    ocr_res = psp.run_selective_ocr_shadow(dummy_pdf, targets, engine=dummy)
    assert len(dummy.calls) == psp.MAX_OCR_PAGES
    assert all(r.promoted_to_verified is False for r in ocr_res)


# ---------------------------------------------------------------------------
# 7. Dynamic output_contract + End-to-End Real PDF Parsing + Preflight
# ---------------------------------------------------------------------------


def test_end_to_end_real_pdf_contract_and_preflight(tmp_path: Path) -> None:
    # Build a 2-page PDF in tmp_path (D:\bohrium-skills\.tmp) with double columns + booktabs table
    p1_stream = (
        _pdf_text("F2", 15, 60, 740, "Experimental Study of Multi-Column Parsing")
        + _pdf_text("F1", 9, 60, 770, "Open Science Journal Page 1")
        + _pdf_text("F2", 11, 60, 680, "1. Introduction")
        + _pdf_text("F1", 10, 60, 660, "Left column explains experimental protocol in detail.")
        + _pdf_text("F1", 10, 320, 660, "Right column presents calibration constants and error bounds.")
        + _pdf_text("F1", 9, 290, 35, "1")
    )
    p2_stream = (
        _pdf_text("F1", 9, 60, 770, "Open Science Journal Page 2")
        + _pdf_text("F2", 11, 60, 700, "2. Results")
        + _pdf_text("F2", 10, 60, 670, "Table 1. Summary of measured metrics.")
        + _pdf_hline(60, 480, 655)
        + _pdf_text("F2", 10, 70, 640, "Method")
        + _pdf_text("F2", 10, 220, 640, "Accuracy")
        + _pdf_text("F2", 10, 360, 640, "Runtime")
        + _pdf_hline(60, 480, 632)
        + _pdf_text("F1", 10, 70, 615, "Baseline")
        + _pdf_text("F1", 10, 225, 615, "81.2%")
        + _pdf_text("F1", 10, 365, 615, "14.5")
        + _pdf_text("F1", 10, 70, 595, "Proposed")
        + _pdf_text("F1", 10, 225, 595, "89.4%")
        + _pdf_text("F1", 10, 365, 595, "11.2")
        + _pdf_hline(60, 480, 585)
        + _pdf_text("F1", 9, 290, 35, "2")
    )
    pdf_path = tmp_path / "synthetic_paper.pdf"
    pdf_path.write_bytes(_build_minimal_pdf([p1_stream, p2_stream]))

    case_path = tmp_path / "case.json"
    case_payload = {
        "case_id": "harbor-smoke-001",
        "pdf_path": "synthetic_paper.pdf",
        "output_contract": {
            "title": "string",
            "summary": "string",
            "sections": "array",
            "tables": "array",
            "markdown": "string",
            "custom_domain_notes": "array",
            "required_fields": ["status", "sources", "uncertainty"],
        },
    }
    case_path.write_text(json.dumps(case_payload), encoding="utf-8")

    out_path = tmp_path / "result.json"
    md_path = tmp_path / "parsed.md"
    rc = psp.main(["--case", str(case_path), "--out", str(out_path), "--md-out", str(md_path), "--no-ocr"])
    assert rc == 0
    assert out_path.is_file() and md_path.is_file()

    result = json.loads(out_path.read_text(encoding="utf-8"))
    assert result["case_id"] == "harbor-smoke-001"
    assert "custom_domain_notes" in result and result["custom_domain_notes"] == []
    assert "Left column explains" in result["markdown"]
    assert "Right column presents" in result["markdown"]
    assert len(result["tables"]) >= 1
    tbl = result["tables"][0]
    assert any("89.4%" in row for row in tbl["rows"])

    # Verify via verify_parse.py
    ok_res, errs, _ = vp.verify_result_payload(result, case_data=case_payload)
    assert ok_res, f"Unexpected verification errors: {errs}"

    # Verify corrupted PDF handling
    broken_pdf = tmp_path / "broken.pdf"
    broken_pdf.write_bytes(b"NOT A REAL PDF")
    broken_res = psp.parse_pdf_file(broken_pdf, case_id="broken-001", output_contract=case_payload["output_contract"], enable_ocr=False)
    assert broken_res["status"] == "unreadable_pdf"
    ok_broken, b_errs, _ = vp.verify_result_payload(broken_res, case_data={"case_id": "broken-001", "output_contract": case_payload["output_contract"]})
    assert ok_broken, f"Broken PDF result failed contract check: {b_errs}"

    # Verify silent corruption rejection counterexample
    tampered = json.loads(json.dumps(result))
    tampered["blocks"].append({"block_id": "fake", "health_status": "healthy", "text": "Bad (cid:99) text"})
    ok_tampered, t_errs, _ = vp.verify_result_payload(tampered)
    assert not ok_tampered
    assert any("silent_encoding_corruption_in_healthy_block" in e for e in t_errs)

    # Verify submission preflight on actual repository root
    ok_pre, pre_report = vp.preflight_skill_package(REPO_ROOT)
    assert ok_pre, f"Preflight failed: {pre_report}"
    assert pre_report["file_count"] <= vp.MAX_FILES
    assert not any(f.endswith(".pdf") for f in pre_report["checked_files"])


def test_end_to_end_real_pdf_cross_page_table_and_inline_order(tmp_path: Path) -> None:
    """Verify real PDF cross-page booktabs stitching and inline reading-order placement via CLI."""
    # Page 1: Title + 2. Results + Table 1 near bottom (y_pdf 240..70 -> top-down y 552..722)
    p1_stream = (
        _pdf_text("F1", 9, 60, 770, "Physics Letters Series Page 1")
        + _pdf_text("F2", 14, 60, 725, "Cross-Page Scientific Table Benchmark")
        + _pdf_text("F2", 11, 60, 670, "1. Results")
        + _pdf_text("F2", 10, 60, 265, "Table 1. Cross-page benchmark comparison.")
        + _pdf_hline(60, 480, 250)
        + _pdf_text("F2", 10, 70, 235, "Method")
        + _pdf_text("F2", 10, 220, 235, "Accuracy")
        + _pdf_text("F2", 10, 360, 235, "Latency")
        + _pdf_hline(60, 480, 226)
        + _pdf_text("F1", 10, 70, 208, "Baseline")
        + _pdf_text("F1", 10, 225, 208, "80.1%")
        + _pdf_text("F1", 10, 365, 208, "15.2")
        + _pdf_text("F1", 10, 70, 185, "AblationA")
        + _pdf_text("F1", 10, 225, 185, "84.6%")
        + _pdf_text("F1", 10, 365, 185, "12.9")
        + _pdf_hline(60, 480, 175)
        + _pdf_text("F1", 9, 290, 35, "1")
    )
    # Page 2: Table 1 (continued) near top (y_pdf 715..615 -> top-down y 77..177) + 2. Discussion below
    p2_stream = (
        _pdf_text("F1", 9, 60, 770, "Physics Letters Series Page 2")
        + _pdf_text("F2", 10, 60, 725, "Table 1 (continued)")
        + _pdf_hline(60, 480, 710)
        + _pdf_text("F2", 10, 70, 695, "Method")
        + _pdf_text("F2", 10, 220, 695, "Accuracy")
        + _pdf_text("F2", 10, 360, 695, "Latency")
        + _pdf_hline(60, 480, 686)
        + _pdf_text("F1", 10, 70, 668, "Proposed")
        + _pdf_text("F1", 10, 225, 668, "91.3%")
        + _pdf_text("F1", 10, 365, 668, "10.4")
        + _pdf_hline(60, 480, 655)
        + _pdf_text("F2", 11, 60, 590, "2. Discussion")
        + _pdf_text("F1", 10, 60, 565, "The stitched table results confirm substantial speedups.")
        + _pdf_text("F1", 9, 290, 35, "2")
    )
    pdf_path = tmp_path / "cross_page.pdf"
    pdf_path.write_bytes(_build_minimal_pdf([p1_stream, p2_stream]))

    case_path = tmp_path / "case_cross.json"
    case_path.write_text(
        json.dumps({"case_id": "cross-page-002", "pdf_path": "cross_page.pdf", "output_contract": {"markdown": "string", "stitched_tables": "array"}}),
        encoding="utf-8",
    )
    out_path = tmp_path / "res_cross.json"
    assert psp.main(["--case", str(case_path), "--out", str(out_path), "--no-ocr"]) == 0
    assert vp.main(["--result", str(out_path), "--case", str(case_path)]) == 0

    res = json.loads(out_path.read_text(encoding="utf-8"))
    assert len(res["stitched_tables"]) == 1
    st = res["stitched_tables"][0]
    assert st["duplicate_header_rows_removed"] == 1
    assert st["post_checks_passed"] is True
    assert [r[0] for r in st["rows"]] == ["Baseline", "AblationA", "Proposed"]

    md = res["markdown"]
    assert "Physics Letters Series" not in md
    assert md.index("1. Results") < md.index("| Baseline |") < md.index("2. Discussion")
    assert md.index("| Proposed |") < md.index("2. Discussion")

