#!/usr/bin/env python3
"""Offline cross-format evaluator, A01-A11 fault-injection generator, and ablation benchmark.

Writes temporary PDFs ONLY to the caller-specified `--tmp-dir` (outside the Skill repo).
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import io
import json
import sys
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import parse_scientific_pdf as psp
import verify_parse as vp


# ---------------------------------------------------------------------------
# Deterministic Evaluation Metrics
# ---------------------------------------------------------------------------


def successor_pair_f1(pred_ids: Sequence[str], gold_ids: Sequence[str]) -> dict[str, float]:
    """Compute precision, recall, and F1 over adjacent successor block pairs."""
    pred_pairs = set(zip(pred_ids, pred_ids[1:]))
    gold_pairs = set(zip(gold_ids, gold_ids[1:]))
    if not pred_pairs and not gold_pairs:
        return {"precision": 1.0, "recall": 1.0, "f1": 1.0}
    if not pred_pairs or not gold_pairs:
        return {"precision": 0.0, "recall": 0.0, "f1": 0.0}
    hits = len(pred_pairs & gold_pairs)
    prec = hits / len(pred_pairs)
    rec = hits / len(gold_pairs)
    f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
    return {"precision": round(prec, 4), "recall": round(rec, 4), "f1": round(f1, 4)}


def kendall_tau(pred_ids: Sequence[str], gold_ids: Sequence[str]) -> float:
    """Compute Kendall's tau rank correlation over shared block IDs."""
    gold_rank = {bid: idx for idx, bid in enumerate(gold_ids)}
    common = [gold_rank[bid] for bid in pred_ids if bid in gold_rank]
    n = len(common)
    if n < 2:
        return 1.0 if n == 1 else 0.0
    concordant = 0
    discordant = 0
    for i in range(n):
        for j in range(i + 1, n):
            if common[i] < common[j]:
                concordant += 1
            elif common[i] > common[j]:
                discordant += 1
    denom = n * (n - 1) / 2
    return round((concordant - discordant) / denom, 4) if denom > 0 else 0.0


def block_id_ned(pred_ids: Sequence[str], gold_ids: Sequence[str]) -> float:
    """Compute Normalized Edit Distance (Levenshtein / max_len) on block ID sequences."""
    m, n = len(pred_ids), len(gold_ids)
    denom = max(1, m, n)
    dp = list(range(n + 1))
    for i in range(1, m + 1):
        prev = dp[0]
        dp[0] = i
        for j in range(1, n + 1):
            cur = dp[j]
            if pred_ids[i - 1] == gold_ids[j - 1]:
                dp[j] = prev
            else:
                dp[j] = 1 + min(prev, dp[j], dp[j - 1])
            prev = cur
    return round(dp[n] / denom, 4)


def cross_column_interleave_rate(pred_ids: Sequence[str], col_map: Mapping[str, int]) -> float:
    """Measure premature column switches across ordered blocks sharing a multi-column band."""
    seq = [col_map[bid] for bid in pred_ids if bid in col_map]
    if len(seq) < 2:
        return 0.0
    seen_cols: set[int] = {seq[0]}
    reentries = 0
    for i in range(1, len(seq)):
        if seq[i] != seq[i - 1]:
            if seq[i] in seen_cols:
                reentries += 1
            seen_cols.add(seq[i])
    return round(reentries / max(1, len(seq) - 1), 4)


def numeric_unit_conservation_rate(pred_rows: Sequence[Sequence[str]], gold_rows: Sequence[Sequence[str]]) -> float:
    """Compare raw numeric & unit multiset preservation between predicted and gold table rows."""
    gold_cnt = Counter(psp.clean_cell(c) for r in gold_rows for c in r if psp.clean_cell(c))
    pred_cnt = Counter(psp.clean_cell(c) for r in pred_rows for c in r if psp.clean_cell(c))
    if not gold_cnt:
        return 1.0
    matched = sum((gold_cnt & pred_cnt).values())
    return round(matched / sum(gold_cnt.values()), 4)


# ---------------------------------------------------------------------------
# Minimal PDF Construction Helpers for Fault Injection (A01-A11)
# ---------------------------------------------------------------------------


def _build_pdf_bytes(page_streams: list[str], *, width: int = 612, height: int = 792, omit_winansi: bool = False) -> bytes:
    objects: list[bytes] = []

    def add_obj(body: str | bytes) -> int:
        raw = body.encode("latin-1") if isinstance(body, str) else body
        objects.append(raw)
        return len(objects)

    enc_entry = "" if omit_winansi else " /Encoding /WinAnsiEncoding"
    f1 = add_obj(f"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica{enc_entry} >>")
    f2 = add_obj(f"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold{enc_entry} >>")
    pages_idx = len(objects)
    objects.append(b"")
    pids: list[int] = []
    for st in page_streams:
        sb = st.encode("latin-1")
        cid = add_obj(f"<< /Length {len(sb)} >>\nstream\n".encode("latin-1") + sb + b"\nendstream")
        pid = add_obj(
            f"<< /Type /Page /Parent {pages_idx + 1} 0 R /MediaBox [0 0 {width} {height}] "
            f"/Resources << /Font << /F1 {f1} 0 R /F2 {f2} 0 R >> >> /Contents {cid} 0 R >>"
        )
        pids.append(pid)
    kids = " ".join(f"{p} 0 R" for p in pids)
    objects[pages_idx] = f"<< /Type /Pages /Kids [ {kids} ] /Count {len(pids)} >>".encode("latin-1")
    cat = add_obj(f"<< /Type /Catalog /Pages {pages_idx + 1} 0 R >>")

    out = bytearray(b"%PDF-1.4\n")
    offs = [0]
    for idx, b in enumerate(objects, 1):
        offs.append(len(out))
        out.extend(f"{idx} 0 obj\n".encode("latin-1"))
        out.extend(b)
        out.extend(b"\nendobj\n")
    xp = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("latin-1"))
    for o in offs[1:]:
        out.extend(f"{o:010d} 00000 n \n".encode("latin-1"))
    out.extend(f"trailer\n<< /Size {len(objects) + 1} /Root {cat} 0 R >>\nstartxref\n{xp}\n%%EOF\n".encode("latin-1"))
    return bytes(out)


def _pdf_txt(font: str, size: int, x: int, y_pdf: int, s: str) -> str:
    esc = s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return f"BT /{font} {size} Tf {x} {y_pdf} Td ({esc}) Tj ET\n"


def _pdf_line(x0: int, x1: int, y_pdf: int) -> str:
    return f"0.8 w {x0} {y_pdf} m {x1} {y_pdf} l S\n"


def _build_scanned_pdf(path: Path, *, width: int = 400, height: int = 500) -> Path:
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (width, height), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle([40, 40, width - 40, 120], outline=(0, 0, 0), width=2)
    img.save(path, format="PDF")
    return path


def _build_hybrid_image_pdf(path: Path, body_text: str, caption_text: str) -> Path:
    """Build a valid 1-page PDF containing both selectable text and an embedded raster XObject image."""
    from PIL import Image
    import zlib
    img = Image.new("RGB", (120, 60), color=(230, 230, 230))
    raw_rgb = zlib.compress(img.tobytes())

    objs: list[bytes] = []

    def add(b: str | bytes) -> int:
        objs.append(b.encode("latin-1") if isinstance(b, str) else b)
        return len(objs)

    f1 = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    im = add(
        f"<< /Type /XObject /Subtype /Image /Width 120 /Height 60 /ColorSpace /DeviceRGB /BitsPerComponent 8 "
        f"/Filter /FlateDecode /Length {len(raw_rgb)} >>\nstream\n".encode("latin-1")
        + raw_rgb
        + b"\nendstream"
    )
    stream_txt = (
        _pdf_txt("F1", 10, 60, 700, body_text)
        + _pdf_txt("F1", 10, 60, 540, caption_text)
        + "q 300 0 0 120 60 390 cm /Im1 Do Q\n"
    ).encode("latin-1")
    cont = add(f"<< /Length {len(stream_txt)} >>\nstream\n".encode("latin-1") + stream_txt + b"\nendstream")
    pages_idx = len(objs)
    objs.append(b"")
    pg = add(
        f"<< /Type /Page /Parent {pages_idx + 1} 0 R /MediaBox [0 0 612 792] "
        f"/Resources << /Font << /F1 {f1} 0 R >> /XObject << /Im1 {im} 0 R >> >> /Contents {cont} 0 R >>"
    )
    objs[pages_idx] = f"<< /Type /Pages /Kids [ {pg} 0 R ] /Count 1 >>".encode("latin-1")
    cat = add(f"<< /Type /Catalog /Pages {pages_idx + 1} 0 R >>")

    out = bytearray(b"%PDF-1.4\n")
    offs = [0]
    for i, b in enumerate(objs, 1):
        offs.append(len(out))
        out.extend(f"{i} 0 obj\n".encode("latin-1") + b + b"\nendobj\n")
    xp = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("latin-1"))
    for o in offs[1:]:
        out.extend(f"{o:010d} 00000 n \n".encode("latin-1"))
    out.extend(f"trailer\n<< /Size {len(objs) + 1} /Root {cat} 0 R >>\nstartxref\n{xp}\n%%EOF\n".encode("latin-1"))
    path.write_bytes(bytes(out))
    return path


def generate_fault_suite(tmp_dir: Path) -> dict[str, dict[str, Any]]:
    """Generate and run A01-A11 deterministic fault-injection cases in `tmp_dir`."""
    import pypdf
    from pypdf.constants import UserAccessPermissions as UAP

    tmp_dir.mkdir(parents=True, exist_ok=True)
    reports: dict[str, dict[str, Any]] = {}

    # A01 Pure Scanned
    a01_pdf = _build_scanned_pdf(tmp_dir / "A01_pure_scan.pdf")
    r_a01 = psp.parse_pdf_file(a01_pdf, case_id="A01", enable_ocr=False)
    ok_a01, e_a01, _ = vp.verify_result_payload(r_a01)
    reports["A01_pure_scan"] = {
        "passed": ok_a01 and r_a01["preflight"]["auth_status"] == "UNENCRYPTED" and r_a01["pages"][0]["content_class"] == "PURE_SCAN" and any(u["code"] == "unreadable_scanned_no_ocr" for u in r_a01["uncertainty"]),
        "status": r_a01["status"],
        "errors": e_a01,
    }

    # A02 Hybrid Image Table
    a02_pdf = _build_hybrid_image_pdf(tmp_dir / "A02_image_table.pdf", "Body paragraph remains clean and intact.", "Table 1. Raster benchmark matrix.")
    r_a02 = psp.parse_pdf_file(a02_pdf, case_id="A02", enable_ocr=False)
    ok_a02, e_a02, _ = vp.verify_result_payload(r_a02)
    reports["A02_image_table"] = {
        "passed": ok_a02 and any(u["code"] == "image_table_unparsed" for u in r_a02["uncertainty"]) and "Body paragraph remains clean" in r_a02["markdown"],
        "status": r_a02["status"],
        "errors": e_a02,
    }

    # A03 Hybrid Raster Formula
    a03_pdf = _build_hybrid_image_pdf(tmp_dir / "A03_raster_formula.pdf", "Normal prose before the embedded equation image.", "Eq. (1) describes energy conservation.")
    r_a03 = psp.parse_pdf_file(a03_pdf, case_id="A03", enable_ocr=False)
    ok_a03, e_a03, _ = vp.verify_result_payload(r_a03)
    reports["A03_raster_formula"] = {
        "passed": ok_a03 and "Normal prose before" in r_a03["markdown"]
                  and r_a03["status"] != "ok"
                  and any(u["code"] == "raster_formula_unparsed" and u.get("bbox") for u in r_a03["uncertainty"]),
        "status": r_a03["status"],
        "errors": e_a03,
    }

    # A04 Localized PUA/CID Quarantine vs Healthy Neighbor (synthetic layout + verify_parse)
    a04_pg = psp.PageLayout(
        1, "pdf-page-000001", 600.0, 800.0,
        blocks=(
            psp.TextBlock("b_ok", 1, "pdf-page-000001", (60, 100, 520, 150), "Healthy surrounding scientific paragraph.", avg_font_size=10.0),
            psp.TextBlock("b_bad", 1, "pdf-page-000001", (60, 170, 520, 220), "Broken \ue001\ue002\ue003 (cid:19)(cid:20)", avg_font_size=10.0),
        ),
    )
    r_a04 = psp.run_parsing_pipeline_on_layouts([a04_pg], case_id="A04")
    ok_a04, e_a04, _ = vp.verify_result_payload(r_a04)
    by_id_a04 = {b["block_id"]: b for b in r_a04["blocks"]}
    reports["A04_tounicode_quarantine"] = {
        "passed": ok_a04 and by_id_a04["b_bad"]["verification_state"] == "QUARANTINED" and by_id_a04["b_bad"]["raw_text"] is None and by_id_a04["b_ok"]["verification_state"] == "NATIVE_UNVERIFIED",
        "errors": e_a04,
    }

    # A05 Missing /ToUnicode on standard font with clean ASCII text (MUST NOT falsely quarantine)
    a05_pdf = tmp_dir / "A05_missing_tounicode.pdf"
    a05_pdf.write_bytes(_build_pdf_bytes([_pdf_txt("F1", 10, 60, 680, "Clean ASCII experimental observations without ToUnicode CMap.")], omit_winansi=True))
    r_a05 = psp.parse_pdf_file(a05_pdf, case_id="A05", enable_ocr=False)
    ok_a05, e_a05, _ = vp.verify_result_payload(r_a05)
    reports["A05_missing_tounicode_benign"] = {
        "passed": ok_a05 and all(b["verification_state"] != "QUARANTINED" for b in r_a05["blocks"]) and "Clean ASCII experimental" in r_a05["markdown"],
        "errors": e_a05,
    }

    # A06 Owner-encrypted: (a) extract allowed vs (b) extract denied
    base_bytes = _build_pdf_bytes([_pdf_txt("F1", 10, 60, 680, "Protected intellectual content paragraph.")])
    a06_allow = tmp_dir / "A06a_owner_allow.pdf"
    a06_deny = tmp_dir / "A06b_owner_deny.pdf"
    for target_p, perms in ((a06_allow, UAP.PRINT | UAP.EXTRACT | UAP.EXTRACT_TEXT_AND_GRAPHICS), (a06_deny, UAP.PRINT)):
        rd = pypdf.PdfReader(io.BytesIO(base_bytes))
        wr = pypdf.PdfWriter()
        wr.append_pages_from_reader(rd)
        wr.encrypt("", "owner_pw", permissions_flag=perms)
        with target_p.open("wb") as fh:
            wr.write(fh)
    r_a06a = psp.parse_pdf_file(a06_allow, case_id="A06a", enable_ocr=False)
    r_a06b = psp.parse_pdf_file(a06_deny, case_id="A06b", enable_ocr=False)
    ok_a06a, e_a06a, _ = vp.verify_result_payload(r_a06a)
    ok_a06b, e_a06b, _ = vp.verify_result_payload(r_a06b)
    reports["A06_owner_encrypted"] = {
        "passed": (
            ok_a06a and ok_a06b
            and r_a06a["preflight"]["extract_permission"] == "ALLOWED"
            and "Protected intellectual content" in r_a06a["markdown"]
            and r_a06b["preflight"]["extract_permission"] == "DENIED"
            and len(r_a06b["blocks"]) == 0
        ),
        "errors": e_a06a + e_a06b,
    }

    # A07 User-encrypted: missing / invalid / valid password
    a07_pdf = tmp_dir / "A07_user_encrypted.pdf"
    rd7 = pypdf.PdfReader(io.BytesIO(base_bytes))
    wr7 = pypdf.PdfWriter()
    wr7.append_pages_from_reader(rd7)
    wr7.encrypt("user123", "owner456")
    with a07_pdf.open("wb") as fh:
        wr7.write(fh)
    r_a07_req = psp.parse_pdf_file(a07_pdf, case_id="A07_req", enable_ocr=False)
    r_a07_bad = psp.parse_pdf_file(a07_pdf, case_id="A07_bad", password="wrong", enable_ocr=False)
    r_a07_ok = psp.parse_pdf_file(a07_pdf, case_id="A07_ok", password="user123", enable_ocr=False)
    ok_a07, e_a07, _ = vp.verify_result_payload(r_a07_ok)
    reports["A07_user_encrypted"] = {
        "passed": (
            ok_a07
            and r_a07_req["preflight"]["auth_status"] == "PASSWORD_REQUIRED"
            and r_a07_bad["preflight"]["auth_status"] == "PASSWORD_INVALID"
            and r_a07_ok["preflight"]["auth_status"] == "UNLOCKED_USER_PASSWORD"
            and "Protected intellectual content" in r_a07_ok["markdown"]
        ),
        "errors": e_a07,
    }

    # A08 Corrupt PDF
    a08_pdf = tmp_dir / "A08_corrupt.pdf"
    a08_pdf.write_bytes(b"%PDF-1.4\n1 0 obj\n<< /Broken >>\nCORRUPT_TRAILER")
    r_a08 = psp.parse_pdf_file(a08_pdf, case_id="A08", enable_ocr=False)
    ok_a08, e_a08, _ = vp.verify_result_payload(r_a08)
    reports["A08_corrupt_pdf"] = {
        "passed": ok_a08 and r_a08["preflight"]["auth_status"] == "CORRUPT_PDF" and r_a08["status"] == "unreadable_pdf",
        "errors": e_a08,
    }

    # A09 Line numbers & vertical stamp
    a09_pg = psp.PageLayout(
        1, "pdf-page-000001", 600.0, 800.0,
        blocks=(
            psp.TextBlock("ln", 1, "pdf-page-000001", (16, 120, 42, 340), "001\n002\n003\n004\n005", avg_font_size=8.0),
            psp.TextBlock("st", 1, "pdf-page-000001", (8, 200, 22, 580), "arXiv:2601.00001v1", avg_font_size=8.0, rotation=90.0),
            psp.TextBlock("body", 1, "pdf-page-000001", (65, 120, 520, 340), "Equation (1) holds under boundary conditions.", avg_font_size=10.0),
        ),
    )
    r_a09 = psp.run_parsing_pipeline_on_layouts([a09_pg], case_id="A09")
    ok_a09, e_a09, _ = vp.verify_result_payload(r_a09)
    reports["A09_line_numbers_and_stamp"] = {
        "passed": ok_a09 and len(r_a09["noise_blocks"]) == 2 and "Equation (1)" in r_a09["markdown"],
        "errors": e_a09,
    }

    # A10 Cross-page booktabs table
    p1_t = (
        _pdf_txt("F2", 11, 60, 720, "1. Experiments")
        + _pdf_txt("F2", 10, 60, 265, "Table 1. Quantitative results.")
        + _pdf_line(60, 480, 250)
        + _pdf_txt("F2", 10, 70, 235, "Model") + _pdf_txt("F2", 10, 220, 235, "Score") + _pdf_txt("F2", 10, 360, 235, "Time")
        + _pdf_line(60, 480, 226)
        + _pdf_txt("F1", 10, 70, 205, "Base") + _pdf_txt("F1", 10, 225, 205, "78.1") + _pdf_txt("F1", 10, 365, 205, "12.0")
        + _pdf_line(60, 480, 190)
    )
    p2_t = (
        _pdf_txt("F2", 10, 60, 725, "Table 1 (continued)")
        + _pdf_line(60, 480, 710)
        + _pdf_txt("F2", 10, 70, 695, "Model") + _pdf_txt("F2", 10, 220, 695, "Score") + _pdf_txt("F2", 10, 360, 695, "Time")
        + _pdf_line(60, 480, 686)
        + _pdf_txt("F1", 10, 70, 665, "Ours") + _pdf_txt("F1", 10, 225, 665, "91.4") + _pdf_txt("F1", 10, 365, 665, "9.5")
        + _pdf_line(60, 480, 650)
    )
    a10_pdf = tmp_dir / "A10_cross_booktabs.pdf"
    a10_pdf.write_bytes(_build_pdf_bytes([p1_t, p2_t]))
    r_a10 = psp.parse_pdf_file(a10_pdf, case_id="A10", enable_ocr=False)
    ok_a10, e_a10, _ = vp.verify_result_payload(r_a10)
    reports["A10_cross_booktabs"] = {
        "passed": ok_a10 and len(r_a10["stitched_tables"]) == 1 and r_a10["stitched_tables"][0]["post_checks_passed"],
        "errors": e_a10,
    }

    # A11 Double-column + wide figure* + bottom footnote
    a11_pg = psp.PageLayout(
        1, "pdf-page-000001", 600.0, 800.0,
        blocks=(
            psp.TextBlock("l1", 1, "pdf-page-000001", (50, 100, 280, 260), "Left upper column."),
            psp.TextBlock("r1", 1, "pdf-page-000001", (315, 100, 545, 260), "Right upper column."),
            psp.TextBlock("fig", 1, "pdf-page-000001", (55, 290, 540, 390), "Figure 1: Wide figure* spanning columns.", role="caption"),
            psp.TextBlock("l2", 1, "pdf-page-000001", (50, 420, 280, 620), "Left lower column."),
            psp.TextBlock("r2", 1, "pdf-page-000001", (315, 420, 545, 620), "Right lower column."),
            psp.TextBlock("fn", 1, "pdf-page-000001", (50, 710, 280, 745), "* Corresponding author: lab@univ.edu.", avg_font_size=8.0),
        ),
    )
    r_a11 = psp.run_parsing_pipeline_on_layouts([a11_pg], case_id="A11")
    ok_a11, e_a11, _ = vp.verify_result_payload(r_a11)
    order_a11 = [b["block_id"] for b in r_a11["blocks"]]
    reports["A11_wide_figure_and_footnote"] = {
        "passed": ok_a11 and order_a11 == ["l1", "r1", "fig", "l2", "r2", "fn"] and len(r_a11["footnotes"]) == 1,
        "errors": e_a11,
    }

    return reports


# ---------------------------------------------------------------------------
# Baseline vs Skill v2 & Ablation Suite
# ---------------------------------------------------------------------------


def run_offline_benchmark(tmp_dir: Path) -> dict[str, Any]:
    """Run baseline vs Skill v2 vs ablations across synthetic multi-layout & A01-A11 suites."""
    tmp_dir.mkdir(parents=True, exist_ok=True)
    fault_results = generate_fault_suite(tmp_dir)

    # Reading-order & cross-column benchmark comparing naive (y, x) vs Skill v2 XY-Cut
    gold_blocks = [
        psp.TextBlock("title", 1, "pdf-page-000001", (50, 50, 550, 95), "1. Full Title", avg_font_size=15.0, is_bold=True),
        psp.TextBlock("l1", 1, "pdf-page-000001", (50, 130, 280, 280), "Left col 1."),
        psp.TextBlock("l2", 1, "pdf-page-000001", (50, 300, 280, 440), "Left col 2."),
        psp.TextBlock("r1", 1, "pdf-page-000001", (315, 130, 545, 280), "Right col 1."),
        psp.TextBlock("r2", 1, "pdf-page-000001", (315, 300, 545, 440), "Right col 2."),
        psp.TextBlock("fig", 1, "pdf-page-000001", (55, 470, 540, 550), "Figure 1: Wide barrier.", role="caption"),
        psp.TextBlock("l3", 1, "pdf-page-000001", (50, 580, 280, 690), "Left col 3."),
        psp.TextBlock("r3", 1, "pdf-page-000001", (315, 580, 545, 690), "Right col 3."),
        psp.TextBlock("fn", 1, "pdf-page-000001", (50, 725, 280, 755), "1 Footnote retained.", avg_font_size=8.0),
    ]
    gold_ids = [b.block_id for b in gold_blocks]
    col_map = {"l1": 0, "l2": 0, "r1": 1, "r2": 1}

    naive_sorted = sorted(gold_blocks, key=lambda b: (b.bbox[1], b.bbox[0]))
    naive_ids = [b.block_id for b in naive_sorted]

    res_full = psp.run_parsing_pipeline_on_layouts(
        [psp.PageLayout(1, "pdf-page-000001", 600.0, 800.0, blocks=tuple(reversed(gold_blocks)))],
        case_id="bench-ro",
    )
    full_ids = [b["block_id"] for b in res_full["blocks"]]

    ablation_summary = {
        "baseline_naive_yx": {
            "successor_pair_f1": successor_pair_f1(naive_ids, gold_ids)["f1"],
            "kendall_tau": kendall_tau(naive_ids, gold_ids),
            "block_id_ned": block_id_ned(naive_ids, gold_ids),
            "cross_column_interleave_rate": cross_column_interleave_rate(naive_ids, col_map),
        },
        "skill_v2_full": {
            "successor_pair_f1": successor_pair_f1(full_ids, gold_ids)["f1"],
            "kendall_tau": kendall_tau(full_ids, gold_ids),
            "block_id_ned": block_id_ned(full_ids, gold_ids),
            "cross_column_interleave_rate": cross_column_interleave_rate(full_ids, col_map),
            "verify_passed": vp.verify_result_payload(res_full)[0],
        },
    }

    all_faults_ok = all(v["passed"] for v in fault_results.values())
    return {
        "ok": (
            all_faults_ok
            and ablation_summary["skill_v2_full"]["verify_passed"]
            and ablation_summary["skill_v2_full"]["cross_column_interleave_rate"] == 0.0
            and ablation_summary["skill_v2_full"]["successor_pair_f1"] > ablation_summary["baseline_naive_yx"]["successor_pair_f1"]
        ),
        "fault_injection_summary": {
            "total": len(fault_results),
            "passed": sum(1 for v in fault_results.values() if v["passed"]),
            "cases": fault_results,
        },
        "reading_order_ablation": ablation_summary,
    }


def check_table_fact(result, fact):
    """Find exactly one cell with the claimed page, caption, key and column."""
    matches = []
    for table in result["tables"]:
        if not table["caption"].startswith(fact["caption_prefix"]):
            continue
        cells = table["cells"]
        row_ids = {c["row"] for c in cells if c["column"] == 0 and c["raw_text"] == fact["row_key"]}
        for cell in cells:
            if cell["row"] not in row_ids or not any(s["page"] == fact["page"] for s in cell["sources"]):
                continue
            if "column" in fact and cell["column"] != fact["column"]:
                continue
            if "header" in fact and cell["header_path"] != fact["header"]:
                continue
            if "column" not in fact and "header" not in fact:
                raise ValueError("Each cell check requires column or header")
            matches.append(cell["raw_text"])
    return matches == [fact["value"]]


def evaluate_pdf_directory(pdf_dir: Path, *, backend="auto", checks=None) -> dict[str, Any]:
    """Run Skill v2 vs baseline raw pypdf text extraction over real PDFs in `pdf_dir`."""
    results: list[dict[str, Any]] = []
    for pdf_path in sorted(pdf_dir.glob("*.pdf")):
        sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
        t0 = time.perf_counter()
        res1 = psp.parse_pdf_file(pdf_path, case_id=pdf_path.stem, enable_ocr=False, backend=backend)
        elapsed_s = round(time.perf_counter() - t0, 3)

        # Deterministic repeatability check (second run must yield identical content_sha256)
        res2 = psp.parse_pdf_file(pdf_path, case_id=pdf_path.stem, enable_ocr=False, backend=backend)
        ok_ver, errs, warns = vp.verify_result_payload(res1,
            structure=psp.build_structure_payload(res1), markdown=res1["markdown"])

        # Baseline raw pypdf comparison
        base_chars = 0
        try:
            import pypdf
            rd = pypdf.PdfReader(str(pdf_path))
            base_chars = sum(len((pg.extract_text() or "").strip()) for pg in rd.pages)
        except Exception:
            base_chars = 0

        facts = (checks or {}).get(sha, [])
        failed = [i for i, fact in enumerate(facts) if not check_table_fact(res1, fact)]
        results.append({
            "cell_checks": len(facts),
            "failed_checks": failed,
            "backend": res1["execution"].get("backend"),
            "file": pdf_path.name,
            "sha256": sha,
            "pages_total": res1["coverage"]["pages_total"],
            "elapsed_seconds": elapsed_s,
            "status": res1["status"],
            "verify_passed": ok_ver,
            "verify_errors": errs,
            "verify_warnings": warns,
            "repeat_content_sha256_match": res1["execution"]["content_sha256"] == res2["execution"]["content_sha256"],
            "skill_blocks": len(res1["blocks"]),
            "noise_blocks_filtered": len(res1["noise_blocks"]),
            "tables_detected": len(res1["tables"]),
            "stitched_tables": len(res1["stitched_tables"]),
            "sections_detected": len(res1["sections"]),
            "uncertainty_count": len(res1["uncertainty"]),
            "baseline_raw_pypdf_chars": base_chars,
            "skill_markdown_chars": len(res1["markdown"]),
        })
    return {"pdf_count": len(results), "files": results,
            "unmatched_check_sources": sorted(set(checks or {}) - {f["sha256"] for f in results})}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline evaluation & fault-injection suite")
    parser.add_argument("--run-offline-bench", action="store_true", help="Run A01-A11 and reading-order ablation")
    parser.add_argument("--tmp-dir", type=Path, help="External temporary directory for generated test PDFs")
    parser.add_argument("--pdf-dir", type=Path, help="Optional directory containing open-access PDFs to evaluate")
    parser.add_argument("--backend", choices=("auto", "fitz", "pdfplumber", "pypdf"), default="auto")
    parser.add_argument("--checks", type=Path, help="External page/row/column annotations keyed by PDF SHA-256")
    args = parser.parse_args(argv)

    if not args.run_offline_bench and args.pdf_dir is None:
        parser.error("Provide --run-offline-bench and/or --pdf-dir.")

    out: dict[str, Any] = {}
    ok = True
    if args.run_offline_bench:
        if args.tmp_dir is None:
            parser.error("--tmp-dir is required with --run-offline-bench (must be outside repo).")
        if args.tmp_dir.resolve().is_relative_to(SCRIPT_DIR.parent):
            parser.error("Use a scratch directory outside the repository")
        bench = run_offline_benchmark(args.tmp_dir)
        out["offline_benchmark"] = bench
        ok = ok and bench["ok"]

    if args.pdf_dir is not None:
        checks = json.loads(args.checks.read_text(encoding="utf-8-sig")) if args.checks else None
        pdf_eval = evaluate_pdf_directory(args.pdf_dir, backend=args.backend, checks=checks)
        if args.checks:
            ok = ok and bool(checks) and not pdf_eval["unmatched_check_sources"] and all(checks.values())
        out["real_pdf_evaluation"] = pdf_eval
        ok = ok and bool(pdf_eval["files"]) and all(
            f["verify_passed"] and f["repeat_content_sha256_match"] and not f["failed_checks"]
            and f["status"] in ("ok", "partial_with_honest_annotations") for f in pdf_eval["files"])

    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
