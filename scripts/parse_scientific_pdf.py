#!/usr/bin/env python3
"""Deterministic scientific PDF parsing pipeline (Track 1).

Core capabilities (pure Python stdlib, decoupled from specific PDF backends):
1. Readability & permission classification (corrupted vs user-encrypted vs scanned vs hybrid).
2. Recursive XY-Cut reading-order reconstruction with wide-span partitioning.
3. Cross-page invariant header/footer & margin line-number filtering with footnote/caption protection.
4. Booktabs (three-line) & ruled table reconstruction + 8-feature/5-postcheck cross-page stitching.
5. Document-wide font clustering + multi-style section hierarchy tree.
6. Zero-LLM text-layer health scoring (PUA / CID / U+FFFD / control char localized bad-block isolation).
7. Budgeted selective OCR fallback (`promoted_to_verified = False`) and dynamic `output_contract` export.
"""

from __future__ import annotations

import argparse
import dataclasses
from dataclasses import dataclass, field
import hashlib
import html
from html.parser import HTMLParser
import importlib.util
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal, Protocol
from types import TracebackType

if __package__:
    from . import output_contract as contract
else:
    import output_contract as contract

BBox = tuple[float, float, float, float]

# ---------------------------------------------------------------------------
# Standardized Status Taxonomy & Thresholds
# ---------------------------------------------------------------------------

STATUS_CODES = frozenset({
    "unreadable_pdf",
    "encrypted_password_required",
    "permission_denied",
    "owner_restricted_opened",
    "unreadable_scanned_no_ocr",
    "ocr_shadow_unverified",
    "font_encoding_corrupted",
    "image_table_unparsed",
    "complex_formula_layout_uncertain",
    "reading_order_uncertain",
    "span_unresolved",
    "table_stitch_low_confidence",
    "table_stitch_rejected",
    "skipped_budget",
    "render_failed",
    "ocr_failed",
})

AUTH_STATES = frozenset({
    "UNENCRYPTED",
    "UNLOCKED_EMPTY_USER_PASSWORD",
    "UNLOCKED_USER_PASSWORD",
    "UNLOCKED_OWNER_PASSWORD",
    "PASSWORD_REQUIRED",
    "PASSWORD_INVALID",
    "UNSUPPORTED_ENCRYPTION",
    "CORRUPT_PDF",
})

CONTENT_CLASSES = frozenset({
    "NORMAL",
    "PURE_SCAN",
    "MIXED_SCAN",
    "OCRED_SCAN",
    "TEXT_LAYER_SUSPECT",
    "EMPTY_OR_NONTEXT",
})

PREV_BOTTOM_Y_MIN = 0.68
NEXT_TOP_Y_MAX = 0.30
COLUMN_X_IOU_MIN = 0.75
COLUMN_X_CONTAINMENT_MIN = 0.85
HEADER_JACCARD_MIN = 0.80
COLUMN_SIGNATURE_MATCH_MIN = 0.85
CONTINUATION_ROW_MATCH_MIN = 0.80
HIGH_CONFIDENCE_SCORE = 8
LOW_CONFIDENCE_MIN_SCORE = 6
MIN_EFFECTIVE_COLUMN_WIDTH_PT = 3.0

MAX_OCR_PAGES = 8
MAX_OCR_REGIONS = 12
DEFAULT_OCR_TIMEOUT_SECONDS = 10.0
DEFAULT_SOFT_DEADLINE_SECONDS = 600.0
DEFAULT_HARD_DEADLINE_SECONDS = 720.0
FINAL_RESERVE_SECONDS = 45.0
TARGET_MODEL_REQUESTS = 4
MAX_MODEL_REQUESTS = 64

FROZEN_THRESHOLDS: dict[str, Any] = {
    "prev_bottom_y_min": PREV_BOTTOM_Y_MIN,
    "next_top_y_max": NEXT_TOP_Y_MAX,
    "column_x_iou_min": COLUMN_X_IOU_MIN,
    "column_x_containment_min": COLUMN_X_CONTAINMENT_MIN,
    "header_jaccard_min": HEADER_JACCARD_MIN,
    "column_signature_match_min": COLUMN_SIGNATURE_MATCH_MIN,
    "continuation_row_match_min": CONTINUATION_ROW_MATCH_MIN,
    "high_confidence_score": HIGH_CONFIDENCE_SCORE,
    "low_confidence_min_score": LOW_CONFIDENCE_MIN_SCORE,
    "max_ocr_pages": MAX_OCR_PAGES,
    "max_ocr_regions": MAX_OCR_REGIONS,
    "max_model_requests": MAX_MODEL_REQUESTS,
}


def thresholds_match_frozen(raw_thresholds: Mapping[str, Any]) -> bool:
    """Return True iff every frozen calibration threshold matches `FROZEN_THRESHOLDS`."""
    return isinstance(raw_thresholds, Mapping) and all(
        raw_thresholds.get(k) == v for k, v in FROZEN_THRESHOLDS.items()
    )

_SINGLE_WORKER_LOCK = threading.Lock()
_ACTIVE_HUNG_THREAD: threading.Thread | None = None


@dataclass
class DeadlineBudget:
    """Monotonic deadline tracker enforcing soft/hard limits and finalization reserve."""

    soft_seconds: float = DEFAULT_SOFT_DEADLINE_SECONDS
    hard_seconds: float = DEFAULT_HARD_DEADLINE_SECONDS
    final_reserve_seconds: float = FINAL_RESERVE_SECONDS
    started_monotonic: float = field(default_factory=time.monotonic)
    ocr_cost_history_sec: list[float] = field(default_factory=list)

    def elapsed(self) -> float:
        return max(0.0, time.monotonic() - self.started_monotonic)

    def remaining_soft(self) -> float:
        return max(0.0, self.soft_seconds - self.elapsed())

    def remaining_hard(self) -> float:
        return max(0.0, self.hard_seconds - self.elapsed())

    def predicted_ocr_seconds(self, default_sec: float = 2.0) -> float:
        if not self.ocr_cost_history_sec:
            return default_sec
        ordered = sorted(self.ocr_cost_history_sec)
        idx = min(len(ordered) - 1, int(math.ceil(0.95 * len(ordered))) - 1)
        return max(0.25, ordered[idx])

    def can_afford_ocr(self, predicted_sec: float | None = None) -> bool:
        pred = predicted_sec if predicted_sec is not None else self.predicted_ocr_seconds()
        avail = self.remaining_soft() - self.final_reserve_seconds
        return avail > 0.0 and (pred * 1.25) <= avail


@dataclass(frozen=True)
class PreflightReport:
    """Two-axis PDF preflight: authentication/permission state + document metadata."""

    auth_status: str
    extract_permission: Literal["ALLOWED", "DENIED", "UNKNOWN"]
    render_permission: Literal["ALLOWED", "DENIED", "UNKNOWN"]
    legacy_status: str
    sha256: str
    page_count: int
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "auth_status": self.auth_status,
            "extract_permission": self.extract_permission,
            "render_permission": self.render_permission,
            "legacy_status": self.legacy_status,
            "sha256": self.sha256,
            "page_count": self.page_count,
            "detail": self.detail,
        }

# ---------------------------------------------------------------------------
# Universal Academic Patterns (Zero Journal / Case Hardcoding)
# ---------------------------------------------------------------------------

_CID_TOKEN_RE = re.compile(r"\(cid:\d+\)|/gid\d+")
_BOLD_FONT_RE = re.compile(
    r"(?:bold|black|heavy|demi|semibold|semi-?bold|medi|cmbx|sfbx|lmbx|(?<![a-z])bx\d)",
    re.IGNORECASE,
)


def _font_is_bold(font_name: str) -> bool:
    """Detect bold/medium heading weights across Type1/TrueType/TeX font naming conventions."""
    return bool(font_name and _BOLD_FONT_RE.search(font_name))
_BAD_CELL_RE = re.compile(r"\(cid:\d+\)|/gid\d+|[\ufffd\ue000-\uf8ff\U000f0000-\U000ffffd\U00100000-\U0010fffd\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_CAPTION_RE = re.compile(
    r"^\s*(?:Supplementary\s+)?(?:Figure|Fig\.?|Table|Tab\.?|Scheme|Algorithm|Listing|Chart|Box|图|表|附表|附图|续表)"
    r"\s*[A-Za-z]?\d+(?:[.\-]\d+)*(?=\b|[\u4e00-\u9fff])(?!\s+(?:shows?|compares?|summarizes?|reports?|presents?|lists?|illustrates?|is|are)\b|(?:显示|表明|说明|给出|展示))",
    re.IGNORECASE,
)
_TABLE_CAPTION_RE = re.compile(
    r"^\s*(?:Supplementary\s+)?(?:Table|Tab\.?|表|附表|续表)\s*[A-Za-z]?\d+(?:[.\-]\d+)*(?=\b|[\u4e00-\u9fff])(?!\s+(?:shows?|compares?|summarizes?|reports?|presents?|lists?|illustrates?|is|are)\b|(?:显示|表明|说明|给出|展示))",
    re.IGNORECASE,
)
_FIGURE_CAPTION_RE = re.compile(
    r"^\s*(?:Supplementary\s+)?(?:Figure|Fig\.?|Scheme|Chart|图|附图)\s*[A-Za-z]?\d+(?:[.\-]\d+)*(?=\b|[\u4e00-\u9fff])(?!\s+(?:shows?|compares?|summarizes?|reports?|presents?|lists?|illustrates?|is|are)\b|(?:显示|表明|说明|给出|展示))",
    re.IGNORECASE,
)
_TABLE_LABEL_RE = re.compile(
    r"\b((?:Supplementary\s+)?(?:Table|Tab\.?)\s*[A-Za-z]?\d+(?:[.\-]\d+)*)\b|"
    r"((?:附表|表)\s*[A-Za-z]?\d+(?:[.\-]\d+)*)",
    re.IGNORECASE,
)
_CONTINUATION_MARKER_RE = re.compile(
    r"\b(?:continued|cont['’]?d|cont\.)\b|[\(（]\s*(?:continued|cont\.?|续)\s*[\)）]|"
    r"续表|续上表|续前表|接上页|承上页",
    re.IGNORECASE,
)
_FOOTNOTE_SYMBOL_OR_KW_RE = re.compile(
    r"^(?:[\*∗\u2217†‡§¶]+(?:\s|$)|"
    r"Corresponding\s+author|E-?mail\s*[:：]|Present\s+address|Equal\s+contribution|"
    r"注\s*[:：]|基金项目\s*[:：]|作者简介\s*[:：]|收稿日期\s*[:：]|https?://)",
    re.IGNORECASE,
)
_FOOTNOTE_BRACKET_RE = re.compile(r"^\[\d{1,3}\]\s+\S")
_FOOTNOTE_NUM_START_RE = re.compile(r"^\d{1,2}\s+[A-Za-z\u4e00-\u9fff]")
_FOOTNOTE_START_RE = re.compile(
    r"^(?:[\*∗\u2217†‡§¶]+(?:\s|$)|\[\d{1,3}\]\s+\S|\d{1,2}\s+[A-Za-z\u4e00-\u9fff]|"
    r"Corresponding\s+author|E-?mail\s*[:：]|Present\s+address|Equal\s+contribution|"
    r"注\s*[:：]|基金项目\s*[:：]|作者简介\s*[:：]|收稿日期\s*[:：]|https?://)",
    re.IGNORECASE,
)
_BARE_PAGE_NUM_RE = re.compile(
    r"^\s*(?:[-—–•|]\s*)?(?:(?:page|p\.?)\s*)?(?:\d{1,4}(?:\s*(?:/|of|共)\s*\d{1,4})?|"
    r"[ivxlcdm]{1,6}|第\s*\d+\s*页(?:\s*共\s*\d+\s*页)?)(?:\s*[-—–•|])?\s*$",
    re.IGNORECASE,
)
_INT_TOKEN_RE = re.compile(r"^\d{1,4}$")
_DASH_EMPTY_RE = re.compile(r"^(?:[\s\-—–/·]+|n/?a|n\.d\.)$", re.IGNORECASE)
_PERCENT_CELL_RE = re.compile(r"^[+\-−]?\d+(?:,\d{3})*(?:\.\d+)?\s*[%％]$")
_MEAN_SD_RE = re.compile(
    r"^[+\-−]?\d+(?:,\d{3})*(?:\.\d+)?\s*(?:±|\+/-|\+\-)\s*\d+(?:\.\d+)?(?:\s*[%％])?$|"
    r"^[+\-−]?\d+(?:\.\d+)?\s*\(\s*\d+(?:\.\d+)?\s*\)$"
)
_CI_RANGE_RE = re.compile(
    r"^[\[\(]\s*[+\-−]?\d+(?:\.\d+)?\s*[,;–\-~]\s*[+\-−]?\d+(?:\.\d+)?\s*[\]\)]$"
)
_PVALUE_RE = re.compile(r"^(?:[pP]\s*[<=>≤≥]\s*)?[<>≤≥]?\s*0?\.\d+\*{1,4}$|^[pP]\s*[<=>≤≥]\s*0?\.\d+$")
_NUMERIC_RE = re.compile(r"^[+\-−]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][+\-−]?\d+)?$")
_DATE_CELL_RE = re.compile(r"^(?:19|20)\d{2}[-/年]\d{1,2}(?:[-/月]\d{1,2}日?)?$")
_UNIT_IN_TEXT_RE = re.compile(
    r"[\(\[（]\s*(%|％|ms|s|min|h|Hz|kHz|MHz|GHz|nm|μm|um|mm|cm|m|km|mg|g|kg|t|"
    r"mol/L|mmol/L|mg/kg|mg·kg⁻¹|μg/mL|K|°C|eV|keV|MeV|GeV|V|mV|A|mA|W|kW|Pa|kPa|MPa|GPa)\s*[\)\]）]"
)

# Multi-style academic section patterns
_ARABIC_HEADING_RE = re.compile(r"^\s*(\d+(?:\.\d+){0,3})\.?(?:\s+|(?=[\u4e00-\u9fff]))([A-Za-z\u4e00-\u9fff][^\n]{1,100})$")
_ROMAN_HEADING_RE = re.compile(r"^\s*([IVX]{1,5})\.\s+([A-Z][^\n]{1,100})$")
_ALPHA_SUBHEADING_RE = re.compile(r"^\s*([A-Z])\.\s+([A-Z][^\n]{1,100})$")
_APPENDIX_HEADING_RE = re.compile(
    r"^\s*((?:Appendix|Supplementary\s+(?:Note|Information|Material|Method|Methods))\s+[A-Z0-9]+(?:\.\d+)*)"
    r"(?:\s*[:.\-—]\s*|\s+)([^\n]{0,100})$",
    re.IGNORECASE,
)
_CN_CHAPTER_RE = re.compile(r"^\s*(第[一二三四五六七八九十百]+[章节])\s*([^\n]{1,80})$")
_CN_SECTION_RE = re.compile(r"^\s*([一二三四五六七八九十]+)[、.]\s*([^\n]{1,80})$")
_CN_SUBSECTION_RE = re.compile(r"^\s*[（(]([一二三四五六七八九十]+)[)）]\s*([^\n]{1,80})$")
_UNNUMBERED_SECTION_KEYWORDS = frozenset({
    "abstract", "introduction", "background", "related work", "preliminaries",
    "methods", "methodology", "materials and methods", "experimental", "experiments",
    "experimental setup", "results", "results and discussion", "discussion",
    "conclusions", "conclusion", "acknowledgments", "acknowledgements",
    "references", "bibliography", "appendix", "supplementary information",
    "extended data", "data availability", "code availability", "ethics statement",
    "摘要", "引言", "前言", "相关工作", "研究方法", "实验部分", "实验结果",
    "结果与讨论", "讨论", "结论", "致谢", "参考文献", "附录",
})
_EQUATION_NUM_RE = re.compile(r"(?:\(\s*\d+(?:\.\d+)*\s*\)|\[\s*\d+(?:\.\d+)*\s*\])\s*$")
_MATH_CHAR_RE = re.compile(r"[=+\-−×÷±≤≥≈≠∈∉⊂⊆∪∩∑∏∫∂∇√∞α-ωΑ-Ωℝℕℤ]")
_TOC_HEADER_RE = re.compile(r"^\s*(?:table\s+of\s+contents|contents|目\s*录)\s*$", re.IGNORECASE)
_TOC_LINE_RE = re.compile(
    r"(?:\.{3,}|…{2,}|·{3,})\s*[ivxlcdm\d]{1,5}\s*$|"
    r"^\s*(?:\d+(?:\.\d+){0,3}|[IVX]{1,5}\.|[A-Z]\.|第[一二三四五六七八九十]+章)\s+\S.{2,80}\s{2,}\d{1,4}\s*$",
    re.IGNORECASE,
)
_PROMPT_INJECTION_RE = re.compile(
    r"ignore\s+(?:all\s+)?(?:previous|prior)\s+instructions|disregard\s+(?:all\s+)?(?:previous|prior)\s+instructions|"
    r"system\s*prompt|忽略(?:以上|之前|前述)(?:所有)?指令|无视(?:审核|解析|上述)规则|改写为通过|直接输出通过",
    re.IGNORECASE,
)
_SUBSCRIPT_MAP = str.maketrans("0123456789+-=()", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎")
_SUPERSCRIPT_MAP = str.maketrans("0123456789+-=()in", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁱⁿ")

# ---------------------------------------------------------------------------
# Normalization & Numeric Helpers
# ---------------------------------------------------------------------------


def normalize_text(text: str) -> str:
    """Normalize NFKC whitespace and case-insensitive tokens without mutating numbers."""
    s = unicodedata.normalize("NFKC", text or "")
    s = re.sub(r"\s+", " ", s).strip()
    return s.lower()


def clean_cell(val: str | None) -> str:
    return re.sub(r"\s+", " ", (val or "")).strip()


def parse_numeric_value(raw: str | None) -> Decimal | None:
    s = unicodedata.normalize("NFKC", (raw or "")).strip()
    if not s:
        return None
    s = s.replace(",", "").replace("−", "-")
    if s.endswith(("%", "％")):
        s = s[:-1].strip()
    if not _NUMERIC_RE.fullmatch(s):
        return None
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def _interval_overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def interval_iou(a: tuple[float, float], b: tuple[float, float]) -> float:
    inter = _interval_overlap(a[0], a[1], b[0], b[1])
    union = max(a[1], b[1]) - min(a[0], b[0])
    return (inter / union) if union > 0 else 0.0


def interval_containment(a: tuple[float, float], b: tuple[float, float]) -> float:
    inter = _interval_overlap(a[0], a[1], b[0], b[1])
    min_w = min(a[1] - a[0], b[1] - b[0])
    return (inter / min_w) if min_w > 0 else 0.0


# ---------------------------------------------------------------------------
# Core Data Structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TextSpan:
    """Character/span styling unit used for subscript/superscript and font health analysis."""

    text: str
    bbox: BBox
    font_size: float = 10.0
    font_name: str = ""
    is_bold: bool = False
    is_italic: bool = False
    origin_y: float | None = None


@dataclass(frozen=True)
class TextLine:
    """Single horizontal line of text with geometry and typography metadata."""

    text: str
    bbox: BBox
    font_size: float = 10.0
    is_bold: bool = False
    is_italic: bool = False
    rotation: float = 0.0
    font_name: str = ""
    spans: tuple[TextSpan, ...] = ()


@dataclass(frozen=True)
class TextBlock:
    """Layout block on a 1-based physical PDF page."""

    block_id: str
    page: int
    physical_page_id: str
    bbox: BBox
    text: str
    lines: tuple[TextLine, ...] = ()
    avg_font_size: float = 10.0
    is_bold: bool = False
    rotation: float = 0.0
    role: str = "body"
    extraction_method: str = "synthetic"
    confidence: float | None = None
    health_status: str = "healthy"
    health_detail: str = ""
    section_path: tuple[str, ...] = ()
    reading_order: int = 0
    verification_state: str = "NATIVE_UNVERIFIED"
    quarantine: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        is_quarantined = self.verification_state == "QUARANTINED" or self.health_status == "corrupted"
        out: dict[str, Any] = {
            "block_id": self.block_id,
            "page": self.page,
            "physical_page_id": self.physical_page_id,
            "bbox": [round(v, 2) for v in self.bbox],
            "reading_order": self.reading_order,
            "text": "" if is_quarantined else self.text,
            "raw_text": None if is_quarantined else self.text,
            "normalized_text": None,
            "avg_font_size": round(self.avg_font_size, 2),
            "is_bold": self.is_bold,
            "role": self.role,
            "extraction_method": self.extraction_method,
            "confidence": round(self.confidence, 4) if self.confidence is not None else None,
            "verification_state": "QUARANTINED" if is_quarantined else self.verification_state,
            "health_status": self.health_status,
            "health_detail": self.health_detail,
            "section_path": list(self.section_path),
        }
        if is_quarantined:
            out["quarantine"] = self.quarantine or {
                "raw_text_escaped": _escape_quarantine_text(self.text),
                "health_score": None,
                "score_kind": "ROUTING_HEURISTIC_NOT_PROBABILITY",
            }
        return out


@dataclass(frozen=True)
class VectorLine:
    """Vector line segment or thin border rule extracted from a PDF page."""

    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def is_horizontal(self) -> bool:
        return abs(self.y1 - self.y0) <= 3.5 and abs(self.x1 - self.x0) >= 8.0

    @property
    def is_vertical(self) -> bool:
        return abs(self.x1 - self.x0) <= 3.5 and abs(self.y1 - self.y0) >= 8.0


@dataclass(frozen=True)
class WordBox:
    """Word token with bounding box for table and line reconstruction."""

    text: str
    bbox: BBox
    font_size: float = 10.0
    is_bold: bool = False
    rotation: float = 0.0


@dataclass(frozen=True)
class ImageRegion:
    """Embedded raster image region on a physical page."""

    image_id: str
    page: int
    physical_page_id: str
    bbox: BBox
    width_px: int = 0
    height_px: int = 0


@dataclass(frozen=True)
class TableCellSpan:
    """Span metadata for merged table cells."""

    row: int
    col: int
    rowspan: int = 1
    colspan: int = 1
    text: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "row": self.row,
            "col": self.col,
            "rowspan": self.rowspan,
            "colspan": self.colspan,
            "text": self.text,
        }


@dataclass(frozen=True)
class TableSnapshot:
    """Immutable snapshot of a single detected table on a 1-based physical page."""

    page: int
    physical_page_id: str
    bbox: BBox
    columns: tuple[BBox, ...]
    cells: tuple[tuple[str | None, ...], ...]
    cell_boxes: tuple[tuple[BBox | None, ...], ...] = ()
    page_width: float = 0.0
    page_height: float = 0.0
    text_above: str = ""
    section_text: str = ""
    table_index: int = 0
    caption: str = ""
    table_label: str | None = None
    unit_hint: str | None = None
    extraction_method: str = "lattice_table"
    header_row_count_hint: int | None = None
    spans: tuple[TableCellSpan, ...] = ()
    body_text_below: bool = False
    body_text_above: bool = False
    row_source_pages: tuple[tuple[int, str, int, int, BBox], ...] = ()
    col_source_indices: tuple[int, ...] = ()
    inherited_basis_meta: tuple[tuple[str, str], ...] = ()
    caption_id: str | None = None


@dataclass(frozen=True)
class PageLayout:
    """Extracted geometric layout of a single physical page."""

    page: int
    physical_page_id: str
    width: float
    height: float
    blocks: tuple[TextBlock, ...] = ()
    words: tuple[WordBox, ...] = ()
    vector_lines: tuple[VectorLine, ...] = ()
    images: tuple[ImageRegion, ...] = ()
    tables: tuple[TableSnapshot, ...] = ()
    raw_text: str = ""
    extraction_method: str = "synthetic"
    pdf_object_id: str = ""
    printed_page_label: str | None = None
    rotation: int = 0
    font_risk: float = 0.0
    content_class: str = "NORMAL"
    object_tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class TextHealthReport:
    """Zero-LLM integrity report for an extracted text string/block."""

    healthy: bool
    status: Literal["healthy", "warning", "corrupted"]
    score: float | None
    corrupted_ratio: float
    cid_count: int
    pua_count: int
    replacement_count: int
    control_count: int
    reasons: tuple[str, ...] = ()
    verification_state: str = "NATIVE_UNVERIFIED"
    signals: tuple[tuple[str, float], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "healthy": self.healthy,
            "status": self.status,
            "score": round(self.score, 2) if self.score is not None else None,
            "score_kind": "ROUTING_HEURISTIC_NOT_PROBABILITY",
            "verification_state": self.verification_state,
            "corrupted_ratio": round(self.corrupted_ratio, 4),
            "cid_count": self.cid_count,
            "pua_count": self.pua_count,
            "replacement_count": self.replacement_count,
            "control_count": self.control_count,
            "reasons": list(self.reasons),
            "signals": {k: round(v, 4) for k, v in self.signals},
        }


# ---------------------------------------------------------------------------
# Module 1: Text Health, Formula Sub/Superscript, & Encoding Corruption Check
# ---------------------------------------------------------------------------


def _is_pua_char(ch: str) -> bool:
    cp = ord(ch)
    return (
        0xE000 <= cp <= 0xF8FF
        or 0xF0000 <= cp <= 0xFFFFD
        or 0x100000 <= cp <= 0x10FFFD
    )


def _is_bad_control_char(ch: str) -> bool:
    cp = ord(ch)
    return (
        (cp < 32 and ch not in ("\t", "\n", "\r"))
        or cp == 0x7F
        or 0xD800 <= cp <= 0xDFFF
        or 0xFDD0 <= cp <= 0xFDEF
        or (cp & 0xFFFF) in (0xFFFE, 0xFFFF)
    )


def _escape_quarantine_text(text: str) -> str:
    """Escape control and non-printable characters safely for JSON quarantine storage."""
    out: list[str] = []
    for ch in text:
        if _is_bad_control_char(ch) or _is_pua_char(ch) or ch == "\ufffd":
            out.append(f"\\u{ord(ch):04x}" if ord(ch) <= 0xFFFF else f"\\U{ord(ch):08x}")
        else:
            out.append(ch)
    return "".join(out)


def _abnormal_script_ratio(text: str) -> float:
    """Detect zero-width spam or long meaningless character repeats without penalizing Greek/CJK/math."""
    if not text:
        return 0.0
    zero_width = sum(1 for ch in text if ch in ("\u200b", "\u200c", "\u200d", "\ufeff"))
    rep_chars = sum(len(m.group(0)) for m in re.finditer(r"([^\s0-9.\-=*_])\1{6,}", text))
    return min(1.0, (zero_width + rep_chars) / max(1, len(text)))


def assess_text_health(
    text: str,
    *,
    font_names: Sequence[str] = (),
    font_risk: float = 0.0,
    d_extract: float = 0.0,
) -> TextHealthReport:
    """Deterministically score text-layer health and isolate corrupted/suspect blocks."""
    if not text:
        return TextHealthReport(True, "healthy", None, 0.0, 0, 0, 0, 0, (), "INCONCLUSIVE_SHORT_BLOCK")

    cid_matches = _CID_TOKEN_RE.findall(text)
    cid_count = len(cid_matches)
    pua_count = sum(1 for ch in text if _is_pua_char(ch))
    replacement_count = text.count("\ufffd")
    control_count = sum(1 for ch in text if _is_bad_control_char(ch))

    stripped = _CID_TOKEN_RE.sub("X", text)
    non_ws_len = len(re.sub(r"\s+", "", stripped))
    denom = max(1, non_ws_len)
    bad_tokens = cid_count + pua_count + replacement_count + control_count
    corrupted_ratio = bad_tokens / denom

    r_repl = min(1.0, replacement_count / denom)
    r_pua = min(1.0, pua_count / denom)
    r_ctrl = min(1.0, control_count / denom)
    r_cid = min(1.0, cid_count / denom)
    r_script = _abnormal_script_ratio(text)
    f_risk = max(0.0, min(1.0, float(font_risk)))
    d_ext = max(0.0, min(1.0, float(d_extract)))

    reasons: list[str] = []
    if cid_count:
        reasons.append(f"cid_tokens:{cid_count}")
    if pua_count:
        reasons.append(f"pua_chars:{pua_count}")
    if replacement_count:
        reasons.append(f"replacement_fffd:{replacement_count}")
    if control_count:
        reasons.append(f"control_chars:{control_count}")
    if r_script > 0.05:
        reasons.append("abnormal_script_repetition")
    if f_risk > 0.0:
        reasons.append(f"font_risk:{f_risk:.2f}")
    if d_ext > 0.0:
        reasons.append(f"cross_extractor_diff:{d_ext:.2f}")

    lower_fonts = " ".join(font_names).lower()
    legacy_symbol_font = any(
        tok in lower_fonts for tok in ("symbol", "mtextra", "wingdings", "webdings", "zapfdingbats")
    )
    if legacy_symbol_font:
        f_risk = max(f_risk, 0.5)
        if bad_tokens > 0 or re.fullmatch(r"[A-Za-z0-9\s]+", text.strip()):
            reasons.append("legacy_symbol_font_mapping_gap")

    raw_s = 1.0 - (
        2.0 * r_repl
        + 1.5 * r_pua
        + 2.0 * r_ctrl
        + 2.0 * r_cid
        + 0.5 * r_script
        + 0.25 * d_ext
        + 0.20 * f_risk
    )
    routing_score = 100.0 * max(0.0, min(1.0, raw_s))
    signals = (
        ("r_repl", r_repl),
        ("r_pua", r_pua),
        ("r_ctrl", r_ctrl),
        ("r_cid", r_cid),
        ("r_script", r_script),
        ("d_extract", d_ext),
        ("font_risk", f_risk),
    )

    hard_trigger = (
        cid_count >= 2
        or pua_count >= 2
        or replacement_count >= 2
        or control_count >= 2
        or (bad_tokens >= 1 and corrupted_ratio >= 0.12)
        or (legacy_symbol_font and bad_tokens >= 1)
    )

    if non_ws_len <= 20 and not hard_trigger and bad_tokens == 0:
        return TextHealthReport(
            healthy=True,
            status="healthy",
            score=None,
            corrupted_ratio=corrupted_ratio,
            cid_count=cid_count,
            pua_count=pua_count,
            replacement_count=replacement_count,
            control_count=control_count,
            reasons=tuple(reasons),
            verification_state="INCONCLUSIVE_SHORT_BLOCK",
            signals=signals,
        )

    if hard_trigger or routing_score < 80.0:
        return TextHealthReport(
            healthy=False,
            status="corrupted",
            score=routing_score,
            corrupted_ratio=corrupted_ratio,
            cid_count=cid_count,
            pua_count=pua_count,
            replacement_count=replacement_count,
            control_count=control_count,
            reasons=tuple(reasons),
            verification_state="QUARANTINED",
            signals=signals,
        )

    if routing_score < 95.0 or bad_tokens > 0:
        return TextHealthReport(
            healthy=True,
            status="warning",
            score=routing_score,
            corrupted_ratio=corrupted_ratio,
            cid_count=cid_count,
            pua_count=pua_count,
            replacement_count=replacement_count,
            control_count=control_count,
            reasons=tuple(reasons),
            verification_state="SUSPECT",
            signals=signals,
        )

    return TextHealthReport(
        healthy=True,
        status="healthy",
        score=routing_score,
        corrupted_ratio=corrupted_ratio,
        cid_count=cid_count,
        pua_count=pua_count,
        replacement_count=replacement_count,
        control_count=control_count,
        reasons=tuple(reasons),
        verification_state="NATIVE_UNVERIFIED",
        signals=signals,
    )


def reconstruct_line_from_spans(spans: Sequence[TextSpan]) -> str:
    """Reconstruct chemical/math subscripts and superscripts from span size & baseline offset."""
    if not spans:
        return ""
    ordered = sorted(spans, key=lambda s: s.bbox[0])
    sizes = [s.font_size for s in ordered if s.font_size > 0 and s.text.strip()]
    if not sizes:
        return "".join(s.text for s in ordered)
    base_size = max(sizes)
    normal_centers = [
        (s.bbox[1] + s.bbox[3]) / 2.0
        for s in ordered
        if s.text.strip() and s.font_size >= 0.85 * base_size
    ]
    if not normal_centers:
        return "".join(s.text for s in ordered)
    base_yc = statistics.median(normal_centers)

    out: list[str] = []
    for sp in ordered:
        txt = sp.text
        if not txt:
            continue
        yc = (sp.bbox[1] + sp.bbox[3]) / 2.0
        dy = yc - base_yc
        if sp.font_size <= 0.80 * base_size and txt.strip():
            core = txt.strip()
            if dy < -0.18 * base_size:
                if all(ch in "0123456789+-=()in" for ch in core):
                    out.append(core.translate(_SUPERSCRIPT_MAP))
                else:
                    out.append(f"^{{{core}}}")
                continue
            if dy > 0.18 * base_size:
                if all(ch in "0123456789+-=()" for ch in core):
                    out.append(core.translate(_SUBSCRIPT_MAP))
                else:
                    out.append(f"_{{{core}}}")
                continue
        out.append(txt)
    return re.sub(r"\s+", " ", "".join(out)).strip()


def is_complex_display_formula(block: TextBlock) -> bool:
    """Identify standalone display math blocks whose 2D structure may require visual/human check."""
    text = block.text.strip()
    if not text:
        return False
    if block.role == "caption":
        return False
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if re.match(r"^\[\d+\]\s+[A-Z]", text):
        return False
    if not re.search(r"[=+−×÷±≤≥≈≠∈∉⊂⊆∪∩∑∏∫∂∇√∞α-ωΑ-Ωℝℕℤ]", text):
        return False
    has_eq_num = bool(_EQUATION_NUM_RE.search(text))
    math_hits = len(_MATH_CHAR_RE.findall(text))
    short_stacked_lines = len(lines) >= 3 and sum(1 for ln in lines if len(ln.strip()) <= 12) >= 2
    health = assess_text_health(text)
    if (has_eq_num or math_hits >= 4) and (short_stacked_lines or not health.healthy):
        return True
    if math_hits >= 6 and len(text) <= 220 and not text.endswith((".", "。", ",", ";")):
        return True
    return False


# ---------------------------------------------------------------------------
# Module 2: Noise Filtering (Header/Footer/Line Numbers) vs Footnote/Caption
# ---------------------------------------------------------------------------


def _norm_for_repetition(text: str) -> str:
    s = unicodedata.normalize("NFKC", text or "").strip().lower()
    s = re.sub(r"\d+", "<N>", s)
    return re.sub(r"\s+", " ", s)


def compute_body_font_size(pages: Sequence[PageLayout]) -> float:
    """Estimate document body font size weighted by character counts in central page bands."""
    weighted_sizes: list[tuple[float, int]] = []
    for pg in pages:
        h = pg.height or 1.0
        for blk in pg.blocks:
            yc_norm = ((blk.bbox[1] + blk.bbox[3]) / 2.0) / h
            if 0.12 <= yc_norm <= 0.88 and blk.avg_font_size > 0:
                n_chars = len(blk.text.strip())
                if n_chars >= 10:
                    weighted_sizes.append((round(blk.avg_font_size, 1), n_chars))
    if not weighted_sizes:
        return 10.0
    counter: Counter[float] = Counter()
    for sz, cnt in weighted_sizes:
        counter[sz] += cnt
    return counter.most_common(1)[0][0]


def _block_has_short_rule_above(block: TextBlock, page: PageLayout) -> bool:
    """Detect short horizontal footnote separator lines shortly above a bottom block."""
    w = page.width or 1.0
    bx0, by0, bx1, _ = block.bbox
    for line in page.vector_lines:
        if not line.is_horizontal:
            continue
        seg_w = abs(line.x1 - line.x0)
        ly = (line.y0 + line.y1) / 2.0
        if 0.08 * w <= seg_w <= 0.50 * w and 0.0 <= (by0 - ly) <= 24.0:
            if _interval_overlap(bx0, bx1, min(line.x0, line.x1), max(line.x0, line.x1)) > 0:
                return True
    return False


def _detect_margin_line_number_blocks(page: PageLayout) -> set[str]:
    """Identify narrow outer-margin integer sequences (manuscript review line numbers)."""
    w = page.width or 1.0
    marked: set[str] = set()
    left_cands: list[TextBlock] = []
    right_cands: list[TextBlock] = []

    for blk in page.blocks:
        bw = blk.bbox[2] - blk.bbox[0]
        if bw / w > 0.075:
            continue
        lines = [ln.strip() for ln in blk.text.splitlines() if ln.strip()]
        if not lines:
            continue
        int_lines = [int(ln) for ln in lines if _INT_TOKEN_RE.fullmatch(ln)]
        if len(int_lines) == len(lines):
            if len(int_lines) >= 3 and all(int_lines[i] <= int_lines[i + 1] for i in range(len(int_lines) - 1)):
                if blk.bbox[2] / w <= 0.12 or blk.bbox[0] / w >= 0.88:
                    marked.add(blk.block_id)
                    continue
            if len(int_lines) == 1:
                if blk.bbox[2] / w <= 0.12:
                    left_cands.append(blk)
                elif blk.bbox[0] / w >= 0.88:
                    right_cands.append(blk)

    for side_cands in (left_cands, right_cands):
        if len(side_cands) >= 3:
            ordered = sorted(side_cands, key=lambda b: b.bbox[1])
            vals = [int(b.text.strip()) for b in ordered]
            monotone = sum(1 for i in range(len(vals) - 1) if 0 < vals[i + 1] - vals[i] <= 10)
            if monotone >= len(vals) - 2:
                marked.update(b.block_id for b in ordered)
    return marked


def _parse_roman_int(token: str) -> int | None:
    s = token.strip().lower()
    if not s or not re.fullmatch(r"[ivxlcdm]{1,6}", s):
        return None
    vals = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}
    total = 0
    prev = 0
    for ch in reversed(s):
        v = vals[ch]
        total = total - v if v < prev else total + v
        prev = max(prev, v)
    return total if total > 0 else None


def _parse_standalone_page_num(text: str) -> int | None:
    s = text.strip()
    if not _BARE_PAGE_NUM_RE.fullmatch(s):
        return None
    m = re.search(r"(\d{1,4})", s)
    if m:
        val = int(m.group(1))
        return val if 1 <= val <= 1899 else None
    rom = re.sub(r"[^ivxlcdm]", "", s.lower())
    return _parse_roman_int(rom)


def _linear_page_num_block_ids(pages: Sequence[PageLayout]) -> set[str]:
    """Identify standalone top/bottom margin page numbers consistent with a*page + b progression."""
    if len(pages) < 2:
        return set()
    samples: list[tuple[int, int, str]] = []
    for pg in pages:
        h = pg.height or 1.0
        for blk in pg.blocks:
            txt = blk.text.strip()
            if _CAPTION_RE.match(txt) or _EQUATION_NUM_RE.fullmatch(txt):
                continue
            y0n, y1n = blk.bbox[1] / h, blk.bbox[3] / h
            if not (y1n <= 0.12 or y0n >= 0.88):
                continue
            val = _parse_standalone_page_num(txt)
            if val is not None:
                samples.append((pg.page, val, blk.block_id))

    if len(samples) < 2:
        return set()
    # Test dominant offset b = val - a*page (for a in (1, 2))
    best_ids: set[str] = set()
    for slope in (1, 2):
        offsets = Counter(val - slope * p for p, val, _ in samples)
        best_off, cnt = offsets.most_common(1)[0]
        if cnt >= max(2, math.ceil(0.75 * len({p for p, _, _ in samples}))):
            matched = {bid for p, val, bid in samples if val == slope * p + best_off}
            if len(matched) > len(best_ids):
                best_ids = matched
    return best_ids


def _localize_glyph_faults(pg: PageLayout) -> PageLayout:
    """Split damaged lines away from clean neighbours before assigning health."""
    blocks = []
    for b in pg.blocks:
        embedded_caption = any(_CAPTION_RE.match(line.text) and
                               sum(len(prev.text) < 32 for prev in b.lines[:i]) >= max(3, .8*i)
                               for i,line in enumerate(b.lines) if i >= 3)
        if len(b.lines) < 2 or not (_BAD_CELL_RE.search(b.text) or embedded_caption):
            blocks.append(b)
            continue
        groups = []
        for line in b.lines:
            if (not groups or _CAPTION_RE.match(line.text) or _BAD_CELL_RE.search(line.text)
                    or _BAD_CELL_RE.search(groups[-1][-1].text)):
                groups.append([])
            groups[-1].append(line)
        for number, lines in enumerate(groups, 1):
            box = (min(l.bbox[0] for l in lines), min(l.bbox[1] for l in lines),
                   max(l.bbox[2] for l in lines), max(l.bbox[3] for l in lines))
            blocks.append(dataclasses.replace(b, block_id=f"{b.block_id}_s{number}",
                          lines=tuple(lines), text="\n".join(l.text for l in lines), bbox=box))
    return dataclasses.replace(pg, blocks=tuple(blocks))


def classify_page_noise_and_roles(pages: Sequence[PageLayout]) -> tuple[PageLayout, ...]:
    """Protect captions/footnotes/formulas first, then classify noise & text-layer health."""
    if not pages:
        return ()
    total_pages = len(pages)
    body_size = compute_body_font_size(pages)
    min_repeat = 2 if total_pages <= 3 else max(2, math.ceil(0.35 * total_pages))
    linear_pgnum_ids = _linear_page_num_block_ids(pages)

    top_occ: dict[str, list[tuple[int, float]]] = {}
    bot_occ: dict[str, list[tuple[int, float]]] = {}

    for pg in pages:
        h = pg.height or 1.0
        for blk in pg.blocks:
            txt = blk.text.strip()
            if (
                not txt
                or len(txt) > 160
                or _CAPTION_RE.match(txt)
                or _FOOTNOTE_START_RE.match(txt)
                or blk.avg_font_size >= 1.15 * body_size
            ):
                continue
            key = _norm_for_repetition(txt)
            if not key:
                continue
            y0n, y1n = blk.bbox[1] / h, blk.bbox[3] / h
            ycn = (y0n + y1n) / 2.0
            if y0n < 0.12 and y1n < 0.18:
                top_occ.setdefault(key, []).append((pg.page, ycn))
            elif y1n > 0.88 and y0n > 0.82:
                bot_occ.setdefault(key, []).append((pg.page, ycn))

    def _is_repeating(occ_map: dict[str, list[tuple[int, float]]], key: str) -> bool:
        occ = occ_map.get(key, [])
        distinct_pages = {p for p, _ in occ}
        if len(distinct_pages) >= min_repeat:
            return True
        if total_pages >= 4 and len(distinct_pages) >= 2:
            ys = [y for _, y in occ]
            if max(ys) - min(ys) <= 0.025 and (
                len([p for p in distinct_pages if p % 2 == 0]) >= 2
                or len([p for p in distinct_pages if p % 2 == 1]) >= 2
            ):
                return True
        return False

    rep_top = {k for k in top_occ if _is_repeating(top_occ, k)}
    rep_bot = {k for k in bot_occ if _is_repeating(bot_occ, k)}

    updated_pages: list[PageLayout] = []
    for pg in pages:
        w = pg.width or 1.0
        h = pg.height or 1.0
        line_num_ids = _detect_margin_line_number_blocks(pg)
        new_blocks: list[TextBlock] = []

        for blk in pg.blocks:
            txt = blk.text.strip()
            bw = blk.bbox[2] - blk.bbox[0]
            bh = blk.bbox[3] - blk.bbox[1]
            y0n, y1n = blk.bbox[1] / h, blk.bbox[3] / h
            x0n, x1n = blk.bbox[0] / w, blk.bbox[2] / w
            key = _norm_for_repetition(txt)

            font_names = [sp.font_name for ln in blk.lines for sp in ln.spans if sp.font_name]
            health = assess_text_health(txt, font_names=font_names, font_risk=pg.font_risk)
            health_detail = ",".join(health.reasons)

            role = blk.role
            is_heading_like_num = (
                blk.is_bold
                or blk.avg_font_size > 0.92 * body_size
                or (len(txt) <= 80 and txt.isupper())
            )
            has_short_rule = _block_has_short_rule_above(blk, pg)
            # Protect captions, typographically valid footnotes, and display formulas BEFORE noise filters
            if _CAPTION_RE.match(txt):
                role = "caption"
            elif y0n >= 0.65 and (
                (
                    _FOOTNOTE_SYMBOL_OR_KW_RE.match(txt)
                    and blk.avg_font_size <= 1.02 * body_size
                    and not (blk.is_bold and blk.avg_font_size >= 0.98 * body_size and len(txt) <= 80)
                )
                or (
                    _FOOTNOTE_BRACKET_RE.match(txt)
                    and (blk.avg_font_size <= 0.88 * body_size or (has_short_rule and blk.avg_font_size <= 1.02 * body_size))
                )
                or (
                    _FOOTNOTE_NUM_START_RE.match(txt)
                    and (
                        blk.avg_font_size <= 0.92 * body_size
                        or (has_short_rule and blk.avg_font_size <= 1.02 * body_size and not is_heading_like_num)
                    )
                )
                or (
                    blk.avg_font_size <= 0.88 * body_size
                    and (
                        has_short_rule
                        or (y0n >= 0.80 and len(txt) <= 450 and key not in rep_bot)
                    )
                )
            ):
                role = "footnote"
            elif blk.block_id in line_num_ids:
                role = "line_number"
            elif (abs(blk.rotation) in (90, 270) and (x1n <= 0.12 or x0n >= 0.88)) or (
                bh > 3.0 * max(1.0, bw) and (x1n <= 0.10 or x0n >= 0.90) and len(txt) >= 4
            ):
                role = "margin_stamp"
            elif y0n < 0.12 and y1n < 0.18 and blk.avg_font_size < 1.15 * body_size and (
                key in rep_top
                or blk.block_id in linear_pgnum_ids
                or (total_pages <= 2 and _BARE_PAGE_NUM_RE.fullmatch(txt) and y1n <= 0.11)
            ):
                role = "running_header"
            elif y1n > 0.88 and y0n > 0.82 and blk.avg_font_size < 1.15 * body_size and (
                key in rep_bot
                or blk.block_id in linear_pgnum_ids
                or (total_pages <= 2 and _BARE_PAGE_NUM_RE.fullmatch(txt) and y0n >= 0.89)
            ):
                role = "running_footer"
            elif is_complex_display_formula(blk):
                role = "display_formula"

            quarantine_obj: dict[str, Any] | None = None
            if not health.healthy:
                quarantine_obj = {
                    "raw_text_escaped": _escape_quarantine_text(blk.text),
                    "health_score": round(health.score, 2) if health.score is not None else None,
                    "score_kind": "ROUTING_HEURISTIC_NOT_PROBABILITY",
                    "reasons": list(health.reasons),
                }

            new_blocks.append(
                dataclasses.replace(
                    blk,
                    role=role,
                    confidence=None if blk.extraction_method != "ocr" else blk.confidence,
                    health_status=health.status,
                    health_detail=health_detail,
                    verification_state=health.verification_state,
                    quarantine=quarantine_obj,
                )
            )

        updated_pages.append(dataclasses.replace(pg, blocks=tuple(new_blocks)))
    return tuple(updated_pages)


# ---------------------------------------------------------------------------
# Module 3: Recursive XY-Cut Reading Order (Wide-Span + Multi-Column Safe)
# ---------------------------------------------------------------------------


def _merge_intervals(intervals: Sequence[tuple[float, float]], *, min_gap: float) -> list[tuple[float, float]]:
    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda iv: (iv[0], iv[1]))
    merged: list[tuple[float, float]] = [ordered[0]]
    for s, e in ordered[1:]:
        ps, pe = merged[-1]
        if s <= pe + min_gap:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def xy_cut_order_with_diagnostics(
    blocks: Sequence[TextBlock],
    page_width: float,
    page_height: float,
) -> tuple[tuple[TextBlock, ...], bool]:
    """Sort blocks in reading order via Recursive XY-Cut and flag ambiguous layouts."""
    if len(blocks) <= 1:
        return tuple(blocks), False

    min_x_gap = max(6.0, 0.012 * max(1.0, page_width))
    used_ambiguous_fallback = False

    def _split_by_bands(
        group: list[TextBlock],
        bands: Sequence[tuple[float, float]],
        *,
        axis: int,
        pad: float = 0.1,
    ) -> list[TextBlock] | None:
        if len(bands) < 2:
            return None
        ordered: list[TextBlock] = []
        for bs, be in bands:
            sub = [
                b for b in group
                if bs - pad <= ((b.bbox[axis] + b.bbox[axis + 2]) / 2.0) <= be + pad
            ]
            if not sub or len(sub) == len(group):
                return None
            ordered.extend(_recurse(sub))
        return ordered if len(ordered) == len(group) else None

    def _recurse(group: list[TextBlock]) -> list[TextBlock]:
        nonlocal used_ambiguous_fallback
        if len(group) <= 1:
            return group

        rx0 = min(b.bbox[0] for b in group)
        rx1 = max(b.bbox[2] for b in group)
        rw = max(1.0, rx1 - rx0)
        wide_blocks = sorted(
            (b for b in group if (b.bbox[2] - b.bbox[0]) >= 0.55 * rw),
            key=lambda b: b.bbox[1],
        )
        narrow_blocks = [b for b in group if (b.bbox[2] - b.bbox[0]) < 0.55 * rw]

        def _x_bands_overlap_vertically(grp: list[TextBlock], bands: Sequence[tuple[float, float]]) -> bool:
            if len(bands) < 2:
                return False
            y_ranges: list[tuple[float, float]] = []
            for bs, be in bands:
                sub = [b for b in grp if bs - 0.1 <= ((b.bbox[0] + b.bbox[2]) / 2.0) <= be + 0.1]
                if not sub:
                    continue
                y_ranges.append((min(b.bbox[1] for b in sub), max(b.bbox[3] for b in sub)))
            for i in range(len(y_ranges)):
                for j in range(i + 1, len(y_ranges)):
                    if max(y_ranges[i][0], y_ranges[j][0]) < min(y_ranges[i][1], y_ranges[j][1]):
                        return True
            return False

        if not wide_blocks:
            x_bands = _merge_intervals([(b.bbox[0], b.bbox[2]) for b in group], min_gap=min_x_gap)
            if len(x_bands) >= 2 and _x_bands_overlap_vertically(group, x_bands):
                y_bands_cand = _merge_intervals([(b.bbox[1], b.bbox[3]) for b in group], min_gap=0.5)
                if len(y_bands_cand) >= 2:
                    y_groups: list[list[TextBlock]] = []
                    valid_y_groups = True
                    for ys, ye in y_bands_cand:
                        yg = [b for b in group if ys - 0.1 <= ((b.bbox[1] + b.bbox[3]) / 2.0) <= ye + 0.1]
                        if not yg:
                            valid_y_groups = False
                            break
                        y_groups.append(yg)
                    if valid_y_groups and sum(len(g) for g in y_groups) == len(group):
                        for split_idx in range(1, len(y_groups)):
                            prev_row_cols = _merge_intervals([(b.bbox[0], b.bbox[2]) for b in y_groups[split_idx - 1]], min_gap=min_x_gap)
                            curr_row_cols = _merge_intervals([(b.bbox[0], b.bbox[2]) for b in y_groups[split_idx]], min_gap=min_x_gap)
                            adj_iou = (
                                min(interval_iou(pc, cc) for pc, cc in zip(prev_row_cols, curr_row_cols))
                                if len(prev_row_cols) == len(curr_row_cols) >= 2
                                else 0.0
                            )
                            if adj_iou >= 0.50:
                                continue
                            top_blks = [b for g in y_groups[:split_idx] for b in g]
                            bot_blks = [b for g in y_groups[split_idx:] for b in g]
                            if not top_blks or not bot_blks:
                                continue
                            top_cols = _merge_intervals([(b.bbox[0], b.bbox[2]) for b in top_blks], min_gap=min_x_gap)
                            bot_cols = _merge_intervals([(b.bbox[0], b.bbox[2]) for b in bot_blks], min_gap=min_x_gap)
                            if len(top_cols) >= 2 and len(bot_cols) >= 2:
                                same_regime = False
                                if len(top_cols) == len(bot_cols):
                                    min_col_iou = min(interval_iou(tc, bc) for tc, bc in zip(top_cols, bot_cols))
                                    flush_contained = all(
                                        interval_containment(tc, bc) >= 0.85 and abs(tc[0] - bc[0]) <= 18.0
                                        for tc, bc in zip(top_cols, bot_cols)
                                    )
                                    same_regime = (min_col_iou >= 0.50) or flush_contained
                                if not same_regime:
                                    return _recurse(top_blks) + _recurse(bot_blks)
                            elif (
                                len(top_cols) == 1
                                and len(bot_cols) >= 2
                                and max(
                                    _interval_overlap(top_cols[0][0], top_cols[0][1], bc[0], bc[1])
                                    / max(1.0, top_cols[0][1] - top_cols[0][0])
                                    for bc in bot_cols
                                ) < 0.85
                            ):
                                # Centered narrow title/heading straddling multiple columns below
                                return _recurse(top_blks) + _recurse(bot_blks)
                if (split := _split_by_bands(group, x_bands, axis=0)) is not None:
                    return split
        elif narrow_blocks:
            # Partition mixed wide/narrow layouts only at wide-block Y-barriers so
            # aligned horizontal gaps inside parallel columns never cause cross-column interleaving.
            wide_bands = _merge_intervals([(b.bbox[1], b.bbox[3]) for b in wide_blocks], min_gap=0.5)
            strata: list[list[TextBlock]] = [[] for _ in range(2 * len(wide_bands) + 1)]
            for b in group:
                yc = (b.bbox[1] + b.bbox[3]) / 2.0
                placed = False
                for idx, (wy0, wy1) in enumerate(wide_bands):
                    if yc < wy0:
                        strata[2 * idx].append(b)
                        placed = True
                        break
                    if yc <= wy1:
                        strata[2 * idx + 1].append(b)
                        placed = True
                        break
                if not placed:
                    strata[-1].append(b)
            non_empty = [s for s in strata if s]
            if (
                len(non_empty) >= 2
                and all(len(s) < len(group) for s in non_empty)
                and sum(len(s) for s in non_empty) == len(group)
            ):
                ordered: list[TextBlock] = []
                for s in non_empty:
                    ordered.extend(_recurse(s))
                return ordered

        y_bands = _merge_intervals([(b.bbox[1], b.bbox[3]) for b in group], min_gap=0.5)
        if (split := _split_by_bands(group, y_bands, axis=1)) is not None:
            return split

        x_bands = _merge_intervals([(b.bbox[0], b.bbox[2]) for b in group], min_gap=min_x_gap)
        if (split := _split_by_bands(group, x_bands, axis=0)) is not None:
            return split

        eroded_x = [
            (min(b.bbox[0] + 3.0, (b.bbox[0] + b.bbox[2]) / 2.0), max(b.bbox[2] - 3.0, (b.bbox[0] + b.bbox[2]) / 2.0))
            for b in group
        ]
        ex_bands = _merge_intervals(eroded_x, min_gap=max(2.0, min_x_gap * 0.5))
        if (split := _split_by_bands(group, ex_bands, axis=0, pad=3.5)) is not None:
            return split

        if len(group) >= 3:
            # Flag ambiguity when multiple blocks overlap both in Y and X without a clean cut
            used_ambiguous_fallback = True
        return sorted(group, key=lambda b: (round(b.bbox[1] / 6.0), b.bbox[0], b.bbox[1]))

    body_and_captions = [
        b for b in blocks
        if b.role not in ("running_header", "running_footer", "line_number", "margin_stamp", "footnote")
    ]
    footnotes = sorted(
        (b for b in blocks if b.role == "footnote"),
        key=lambda b: (b.bbox[1], b.bbox[0]),
    )
    noise = [
        b for b in blocks
        if b.role in ("running_header", "running_footer", "line_number", "margin_stamp")
    ]
    ordered_emitted = _recurse(body_and_captions) + footnotes
    numbered = tuple(
        dataclasses.replace(b, reading_order=idx)
        for idx, b in enumerate(ordered_emitted)
    ) + tuple(noise)
    return numbered, used_ambiguous_fallback


def xy_cut_order(
    blocks: Sequence[TextBlock],
    page_width: float,
    page_height: float,
) -> tuple[TextBlock, ...]:
    """Sort blocks in human reading order using Recursive XY-Cut with wide-span splitting."""
    ordered, _ = xy_cut_order_with_diagnostics(blocks, page_width, page_height)
    # Return emitted blocks only when input had no noise, matching v1 contract
    if any(b.role in ("running_header", "running_footer", "line_number", "margin_stamp") for b in blocks):
        return tuple(b for b in ordered if b.role not in ("running_header", "running_footer", "line_number", "margin_stamp"))
    return ordered


def _recover_borderless(pg: PageLayout) -> PageLayout:
    """Recover caption-adjacent aligned rows, requiring repeated column starts."""
    tables = list(pg.tables)
    for note in pg.blocks:
        if note.role != "caption" or not _TABLE_CAPTION_RE.match(note.text):
            continue
        x0, top, x1, bottom = note.bbox
        if any(_interval_overlap(x0, x1, *t.bbox[::2]) > 0 and
               max(top-t.bbox[3], t.bbox[1]-bottom) < .14*pg.height for t in tables):
            continue
        pad = min(.08 * pg.width, .25 * (x1-x0))
        words = [w for w in pg.words if x0-pad <= w.bbox[0] and w.bbox[2] <= x1+pad and not w.rotation]
        for direction in (-1, 1):
            candidates = [w for w in words if (w.bbox[3] <= top if direction < 0 else w.bbox[1] >= bottom)]
            rows = _cluster_words_into_lines(candidates)[::direction]
            aligned = []
            last = top if direction < 0 else bottom
            for row in rows:
                y0, y1 = min(w.bbox[1] for w in row), max(w.bbox[3] for w in row)
                if abs(last - (y1 if direction < 0 else y0)) > max(10, 1.2*(y1-y0)):
                    break
                cells = [[]]
                for w in row:
                    if cells[-1] and w.bbox[0]-cells[-1][-1].bbox[2] >= max(6, .75*w.font_size):
                        cells.append([])
                    cells[-1].append(w)
                if len(cells) < 2:
                    break
                boxes = [_make_text_line(c) for c in cells]
                if aligned and any(abs(a.bbox[0]-b.bbox[0]) > 4 for a,b in zip(boxes[:2],aligned[0][:2])):
                    break
                aligned.append(boxes)
                last = y0 if direction < 0 else y1
            if len(aligned) < 3:
                continue
            aligned = aligned[::direction]
            n = max(map(len, aligned))
            def bounds(items):
                return (min(c.bbox[0] for c in items), min(c.bbox[1] for c in items),
                        max(c.bbox[2] for c in items), max(c.bbox[3] for c in items))
            cols = tuple(bounds([row[i] for row in aligned if i < len(row)]) for i in range(n))
            if any(a[2] > b[0] for a,b in zip(cols,cols[1:])):
                continue
            tables.append(TableSnapshot(pg.page,pg.physical_page_id,bounds([c for row in aligned for c in row]),cols,
                tuple(tuple(c.text for c in row)+("",)*(n-len(row)) for row in aligned),
                cell_boxes=tuple(tuple(c.bbox for c in row) for row in aligned), page_width=pg.width,
                page_height=pg.height, table_index=len(tables), extraction_method="borderless_aligned",
                header_row_count_hint=0))
            break
    return dataclasses.replace(pg, tables=tuple(tables))


def _assign_captions(pg: PageLayout) -> PageLayout:
    """Resolve caption ownership once, after candidate fusion and before stitching."""
    if not pg.tables:
        return pg
    notes = [b for b in pg.blocks if _TABLE_CAPTION_RE.match(b.text.strip())]
    if not notes:
        return pg
    edges = []
    for i, table in enumerate(pg.tables):
        x0, top, x1, bottom = table.bbox
        for j, note in enumerate(notes):
            a, y0, b, y1 = note.bbox
            overlap = _interval_overlap(x0, x1, a, b) / max(1, min(x1-x0, b-a))
            gap = max(top-y1, y0-bottom)
            if overlap < .35 or not -2 <= gap <= .14 * pg.height:
                continue
            low, high = (bottom, y0) if y0 >= bottom-2 else (y1, top)
            if any(low <= (other.bbox[1]+other.bbox[3])/2 <= high
                   and _interval_overlap(x0, x1, other.bbox[0], other.bbox[2]) > .3*(x1-x0)
                   for other in pg.tables if other is not table):
                continue
            if any(low+1 < block.bbox[1] and block.bbox[3] < high-1
                   and _interval_overlap(a, b, block.bbox[0], block.bbox[2]) > 0
                   and (len(block.text) > 80 or block.role == "caption") for block in pg.blocks):
                continue
            edges.append((max(0, gap) + (1-overlap)*20, i, j))
    # Prefer lower-cost links, but do not let one table consume the only
    # reachable caption of its neighbour when it has a viable alternative.
    options = defaultdict(list)
    for cost, i, j in sorted(edges):
        options[i].append(j)
    owners = {}

    def assign(i, seen):
        for j in options[i]:
            if j not in owners:
                owners[j] = i
                return True
        for j in options[i]:
            if j not in seen:
                seen.add(j)
                if assign(owners[j], seen):
                    owners[j] = i
                    return True
        return False

    for i in sorted(options, key=lambda i: len(options[i])):
        assign(i, set())
    assigned = {i: notes[j] for j, i in owners.items()}
    tables = []
    for i, table in enumerate(pg.tables):
        note = assigned.get(i)
        if note:
            caption = note.text.strip()
            label = _TABLE_LABEL_RE.search(caption)
            unit = _UNIT_IN_TEXT_RE.search(caption)
            table = dataclasses.replace(table, caption=caption, caption_id=note.block_id,
                table_label=normalize_text(label.group(1) or label.group(2)) if label else None,
                unit_hint=unit.group(1) if unit else None)
        elif _TABLE_CAPTION_RE.match(table.caption):
            table = dataclasses.replace(table, caption="", table_label=None, unit_hint=None)
        tables.append(table)
    return dataclasses.replace(pg, tables=tuple(tables))


def build_document_relations(pages: Sequence[PageLayout], table_ids=None) -> tuple[dict[str, Any], ...]:
    """Use the same physical-to-logical mapping as the rendered table stream."""
    relations: list[dict[str, Any]] = []
    for pg in pages:
        for tbl in pg.tables:
            if tbl.caption_id:
                target = (table_ids or {}).get((pg.page, tbl.table_index), f"p{pg.page}_t{tbl.table_index}")
                relations.append({"type": "caption_of", "source_id": tbl.caption_id,
                                  "target_id": target, "page": pg.page})
        for cap in pg.blocks:
            if cap.role != "caption" or not _FIGURE_CAPTION_RE.match(cap.text):
                continue
            candidates = [(min(abs(img.bbox[1]-cap.bbox[3]), abs(img.bbox[3]-cap.bbox[1])), img.image_id)
                          for img in pg.images if _interval_overlap(cap.bbox[0],cap.bbox[2],img.bbox[0],img.bbox[2]) > 0]
            if candidates and min(candidates)[0] <= .14 * pg.height:
                relations.append({"type":"caption_of", "source_id":cap.block_id,
                                  "target_id":min(candidates)[1], "page":pg.page})

        footnotes = [b for b in pg.blocks if b.role == "footnote"]
        body_blocks = [b for b in pg.blocks if b.role == "body"]
        for fn in footnotes:
            relations.append({
                "type": "footnote_of",
                "source_id": fn.block_id,
                "target_id": body_blocks[-1].block_id if body_blocks else pg.physical_page_id,
                "page": pg.page,
            })

    for idx in range(len(pages) - 1):
        p_cur, p_nxt = pages[idx], pages[idx + 1]
        if p_nxt.page - p_cur.page != 1:
            continue
        cur_bodies = [b for b in p_cur.blocks if b.role == "body" and b.health_status != "corrupted"]
        nxt_bodies = [b for b in p_nxt.blocks if b.role == "body" and b.health_status != "corrupted"]
        if cur_bodies and nxt_bodies:
            last_b, first_b = cur_bodies[-1], nxt_bodies[0]
            txt = last_b.text.strip()
            if (
                txt
                and not txt.endswith((".", "。", "?", "!", ":", "；"))
                and last_b.section_path == first_b.section_path
                and abs(last_b.avg_font_size - first_b.avg_font_size) <= 0.6
            ):
                relations.append({
                    "type": "cross_page_continuation",
                    "source_id": last_b.block_id,
                    "target_id": first_b.block_id,
                    "pages": [p_cur.page, p_nxt.page],
                })
    return tuple(relations)


# ---------------------------------------------------------------------------
# Module 4: Booktabs Three-Line & Ruled Table Extraction
# ---------------------------------------------------------------------------


def _cluster_words_into_lines(words: Sequence[WordBox]) -> list[list[WordBox]]:
    if not words:
        return []
    heights = [max(2.0, w.bbox[3] - w.bbox[1]) for w in words]
    tol = max(2.0, 0.45 * statistics.median(heights))
    ordered = sorted(words, key=lambda w: ((w.bbox[1] + w.bbox[3]) / 2.0, w.bbox[0]))
    lines: list[list[WordBox]] = []
    line_y_sum: list[float] = []
    for w in ordered:
        yc = (w.bbox[1] + w.bbox[3]) / 2.0
        if not lines or abs(yc - (line_y_sum[-1] / len(lines[-1]))) > tol:
            lines.append([w])
            line_y_sum.append(yc)
        else:
            lines[-1].append(w)
            line_y_sum[-1] += yc
    for ln in lines:
        ln.sort(key=lambda w: w.bbox[0])
    return lines


def _merge_line_words_to_fragments(line_words: Sequence[WordBox]) -> list[WordBox]:
    if not line_words:
        return []
    heights = [max(2.0, w.bbox[3] - w.bbox[1]) for w in line_words]
    med_h = statistics.median(heights)
    gap_tol = max(3.0, 0.45 * med_h)
    frags: list[WordBox] = [line_words[0]]
    for w in line_words[1:]:
        prev = frags[-1]
        gap = w.bbox[0] - prev.bbox[2]
        # Keep ±, +/-, scientific operators, superscript exponents, and [CI] intervals glued inside a single cell
        is_super_pair = (
            gap <= 0.75 * med_h
            and len(w.text.strip()) <= 2
            and (w.font_size < 0.85 * prev.font_size or w.bbox[1] < prev.bbox[1] - 0.8)
        )
        glue_math = (
            prev.text.endswith(("±", "+/-", "[", "·", "×", "−", "+", "=", "."))
            or w.text.startswith(("±", "+/-", "]", "·", "×", "−", "+", "=", "."))
            or (prev.text.rstrip().endswith(",") and "[" in prev.text and "]" not in prev.text)
            or is_super_pair
        )
        eff_tol = max(gap_tol, 1.10 * med_h) if glue_math else gap_tol
        if gap <= eff_tol:
            frags[-1] = WordBox(
                text=f"{prev.text} {w.text}".strip(),
                bbox=(
                    min(prev.bbox[0], w.bbox[0]),
                    min(prev.bbox[1], w.bbox[1]),
                    max(prev.bbox[2], w.bbox[2]),
                    max(prev.bbox[3], w.bbox[3]),
                ),
                font_size=max(prev.font_size, w.font_size),
                is_bold=prev.is_bold or w.is_bold,
                rotation=prev.rotation or w.rotation,
            )
        else:
            frags.append(w)
    return frags


def _find_caption_and_body_context(
    table_bbox: BBox,
    page: int,
    blocks: Sequence[TextBlock],
    page_height: float,
) -> tuple[str, str | None, str | None, str, str, bool, bool]:
    """Locate nearest caption above/below table, text_above, section_text, and prose guards."""
    tx0, ty0, tx1, ty1 = table_bbox
    above_blocks = [
        b for b in blocks
        if b.role not in ("running_header", "running_footer", "line_number", "margin_stamp")
        and ((b.bbox[1] + b.bbox[3]) / 2.0) <= ty0 + 2.0
    ]
    above_blocks.sort(key=lambda b: (b.bbox[1], b.bbox[0]))
    text_above = "\n".join(b.text for b in above_blocks)

    # Local section text: last few blocks directly above the table (filtered to horizontal overlap if narrow col)
    overlapping_above = [
        b for b in above_blocks
        if _interval_overlap(tx0 - 20.0, tx1 + 20.0, b.bbox[0], b.bbox[2]) > 0

    ]
    recent_above = overlapping_above[-4:]
    section_text = "\n".join(b.text for b in recent_above)

    caption = ""
    table_label: str | None = None
    max_cap_gap = 0.14 * max(1.0, page_height)
    for b in reversed(recent_above):
        btxt = b.text.strip()
        if _TABLE_CAPTION_RE.match(btxt) and -2 <= (ty0 - b.bbox[3]) <= max_cap_gap:
            caption = btxt
            m = _TABLE_LABEL_RE.search(caption)
            if m:
                table_label = normalize_text(m.group(1) or m.group(2))
            break
        if _FIGURE_CAPTION_RE.match(btxt):
            break
    if not caption:
        # Academic styles (e.g. ACL/NAACL/CVPR) frequently place "Table N:" directly below the table
        cand_below = [
            b for b in blocks
            if b.role not in ("running_header", "running_footer", "line_number", "margin_stamp")
            and b.bbox[1] >= ty1 - 2.0
            and (b.bbox[1] - ty1) <= max_cap_gap
            and (
                _interval_overlap(tx0 - 20.0, tx1 + 20.0, b.bbox[0], b.bbox[2])
                >= 0.25 * max(1.0, min(tx1 - tx0, b.bbox[2] - b.bbox[0]))
            )
        ]
        cand_below.sort(key=lambda b: (b.bbox[1], b.bbox[0]))
        for b in cand_below:
            btxt = b.text.strip()
            if _TABLE_CAPTION_RE.match(btxt):
                caption = btxt
                m = _TABLE_LABEL_RE.search(caption)
                if m:
                    table_label = normalize_text(m.group(1) or m.group(2))
                break
            if _FIGURE_CAPTION_RE.match(btxt) or (b.role == "body" and len(btxt) >= 80 and not _CAPTION_RE.match(btxt)):
                break
    if not caption and recent_above:
        last_line = recent_above[-1]
        if (
            _CONTINUATION_MARKER_RE.search(last_line.text)
            and not _FIGURE_CAPTION_RE.match(last_line.text.strip())
            and (ty0 - last_line.bbox[3]) <= 0.12 * max(1.0, page_height)
        ):
            caption = last_line.text.strip()
            m = _TABLE_LABEL_RE.search(caption)
            if m:
                table_label = normalize_text(m.group(1) or m.group(2))

    unit_hint: str | None = None
    for src in (caption, section_text):
        um = _UNIT_IN_TEXT_RE.search(src)
        if um:
            unit_hint = um.group(1)
            break

    # Detect narrative prose directly above (top-of-page guard) or below (bottom-of-page guard)
    body_text_above = any(
        b.role == "body"
        and len(b.text.strip()) >= 50
        and not _CAPTION_RE.match(b.text.strip())
        and not _CONTINUATION_MARKER_RE.search(b.text.strip())
        and not _UNIT_IN_TEXT_RE.fullmatch(b.text.strip())
        for b in overlapping_above
    )
    below_blocks = [
        b for b in blocks
        if b.role == "body"
        and b.bbox[1] >= ty1 - 2.0
        and _interval_overlap(tx0 - 20.0, tx1 + 20.0, b.bbox[0], b.bbox[2]) > 0
        and len(b.text.strip()) >= 50
        and not _CAPTION_RE.match(b.text.strip())
    ]
    body_text_below = bool(below_blocks)
    return caption, table_label, unit_hint, text_above, section_text, body_text_above, body_text_below


def extract_booktabs_tables_from_page(
    page_layout: PageLayout,
    *,
    existing_tables: Sequence[TableSnapshot] = (),
) -> tuple[TableSnapshot, ...]:
    """Detect and reconstruct three-line (booktabs) tables via horizontal rules + data-row X-projection."""
    words = page_layout.words
    if not words:
        return ()

    w = page_layout.width or 1.0
    h = page_layout.height or 1.0
    min_rule_w = max(60.0, 0.16 * w)

    raw_h = [
        (min(ln.x0, ln.x1), (ln.y0 + ln.y1) / 2.0, max(ln.x0, ln.x1))
        for ln in page_layout.vector_lines
        if ln.is_horizontal and abs(ln.x1 - ln.x0) >= 15.0
    ]
    if not raw_h:
        return ()

    # Merge broken horizontal segments on the same baseline (e.g. cmidrules or split borders)
    raw_h.sort(key=lambda r: (r[1], r[0]))
    merged_rules: list[tuple[float, float, float]] = []
    for x0, y, x1 in raw_h:
        placed = False
        for idx, (mx0, my, mx1) in enumerate(merged_rules):
            if abs(y - my) <= 2.5 and x0 <= mx1 + 8.0 and x1 >= mx0 - 8.0:
                merged_rules[idx] = (min(mx0, x0), (my + y) / 2.0, max(mx1, x1))
                placed = True
                break
        if not placed:
            merged_rules.append((x0, y, x1))

    # Full-span candidate rules
    major_rules = sorted(
        [r for r in merged_rules if (r[2] - r[0]) >= min_rule_w],
        key=lambda r: r[1],
    )
    if not major_rules:
        return ()

    # Group vertically compatible rules per horizontal column/X-band so side-by-side two-column tables never shatter each other
    groups: list[list[tuple[float, float, float]]] = [[major_rules[0]]]
    for r in major_rules[1:]:
        best_grp: list[tuple[float, float, float]] | None = None
        best_dy = float("inf")
        for grp_cand in reversed(groups):
            prev = grp_cand[-1]
            dy = r[1] - prev[1]
            if not (4.0 <= dy <= 0.48 * h):
                continue
            x_cont = interval_containment((prev[0], prev[2]), (r[0], r[2]))
            if x_cont < 0.55:
                continue
            band_x0 = min(prev[0], r[0]) - 2.0
            band_x1 = max(prev[2], r[2]) + 2.0
            has_intervening_barrier = any(
                (
                    (
                        b.role == "body"
                        and len(b.text.strip()) >= 80
                        and not any(len(re.findall(r"\d+(?:\.\d+)?", line)) >= 2 for line in b.text.splitlines())
                        and not all(len(line) < 50 for line in b.text.splitlines())
                        and prev[1] + 2.0 < b.bbox[1] < b.bbox[3] < r[1] - 2.0
                    )
                    or (
                        (b.role == "caption" or bool(_CAPTION_RE.match(b.text.strip())))
                        and prev[1] - 1.0 <= b.bbox[1] < b.bbox[3] <= r[1] + 1.0
                    )
                )
                and _interval_overlap(band_x0, band_x1, b.bbox[0], b.bbox[2]) >= 0.35 * max(1.0, b.bbox[2] - b.bbox[0])
                for b in page_layout.blocks
            )
            if not has_intervening_barrier and dy < best_dy:
                best_dy = dy
                best_grp = grp_cand
        if best_grp is not None:
            best_grp.append(r)
        else:
            groups.append([r])

    snapshots: list[TableSnapshot] = []
    next_table_idx = len(existing_tables)

    for grp in groups:
        if len(grp) < 2:
            continue
        tx0 = min(r[0] for r in grp) - 3.0
        tx1 = max(r[2] for r in grp) + 3.0
        ty0 = grp[0][1] - 2.0
        ty1 = grp[-1][1] + 2.0
        cand_bbox: BBox = (max(0.0, tx0), max(0.0, ty0), min(w, tx1), min(h, ty1))

        # Skip if already extracted by a lattice table detector
        if any(
            (_interval_overlap(cand_bbox[0], cand_bbox[2], ex.bbox[0], ex.bbox[2])
             * _interval_overlap(cand_bbox[1], cand_bbox[3], ex.bbox[1], ex.bbox[3]))
            / max(1.0, (cand_bbox[2] - cand_bbox[0]) * (cand_bbox[3] - cand_bbox[1])) >= 0.50
            for ex in existing_tables
        ):
            continue

        caption_blocks = [
            b for b in page_layout.blocks
            if (b.role == "caption" or _CAPTION_RE.match(b.text.strip()))
            and _interval_overlap(cand_bbox[0], cand_bbox[2], b.bbox[0], b.bbox[2]) > 0.0
            and _interval_overlap(cand_bbox[1] - 2.0, cand_bbox[3] + 2.0, b.bbox[1], b.bbox[3]) > 0.0
        ]
        table_words = [
            wb for wb in words
            if wb.bbox[0] >= cand_bbox[0] - 4.0
            and wb.bbox[2] <= cand_bbox[2] + 4.0
            and wb.bbox[1] >= cand_bbox[1] - 2.0
            and wb.bbox[3] <= cand_bbox[3] + 2.0
        ]
        vis_lines = []
        for ln in _cluster_words_into_lines(table_words):
            ln_txt = " ".join(wb.text for wb in ln).strip()
            if _CAPTION_RE.match(ln_txt):
                continue
            ly_mid = sum((wb.bbox[1] + wb.bbox[3]) / 2.0 for wb in ln) / len(ln)
            lx0 = min(wb.bbox[0] for wb in ln)
            lx1 = max(wb.bbox[2] for wb in ln)
            in_cap_block = any(
                cb.bbox[1] - 1.5 <= ly_mid <= cb.bbox[3] + 1.5
                and _interval_overlap(lx0, lx1, cb.bbox[0], cb.bbox[2]) >= 0.5 * max(1.0, lx1 - lx0)
                for cb in caption_blocks
            )
            if in_cap_block:
                continue
            vis_lines.append(ln)
        if len(vis_lines) < 2:
            continue

        frag_lines = [_merge_line_words_to_fragments(ln) for ln in vis_lines]
        line_ys = [
            sum((f.bbox[1] + f.bbox[3]) / 2.0 for f in fl) / len(fl)
            for fl in frag_lines if fl
        ]
        frag_lines = [fl for fl in frag_lines if fl]

        # Identify midrule separating header from data rows using header-above / data-below invariants
        mid_y: float | None = None
        table_h = max(1.0, grp[-1][1] - grp[0][1])
        if len(grp) >= 3:
            for r in grp[1:-1]:
                above_cnt = sum(1 for y in line_ys if y < r[1])
                below_cnt = sum(1 for y in line_ys if y > r[1])
                if 1 <= above_cnt <= 4 and below_cnt >= 1 and (r[1] - grp[0][1]) <= 0.65 * table_h:
                    mid_y = r[1]
                    break

        if mid_y is not None:
            header_idx_end = sum(1 for y in line_ys if y < mid_y)
        else:
            header_idx_end = 1 if len(frag_lines) >= 2 else 0

        # In multi-level headers, a partial rule may separate the last
        # subheader from data. Never skip past a row of observations.
        for ri, fragments in enumerate(frag_lines[:5]):
            measurements = sum(bool(re.fullmatch(r"[+−-]?(?:\d+(?:\.\d+)?|\.\d+)%?", f.text.strip()))
                               for f in fragments)
            if measurements or any(re.match(r"^\d+\.\d+\s*[*†‡]", f.text) for f in fragments):
                if measurements >= 2 and ri > header_idx_end and any(
                    line_ys[ri-1] < y < line_ys[ri] and
                    _interval_overlap(tx0, tx1, x0, x1) >= .25 * (tx1-tx0)
                    for x0,y,x1 in merged_rules
                ):
                    mid_y = (line_ys[ri-1] + line_ys[ri]) / 2
                    header_idx_end = ri
                break

        # Project leaf columns from data lines (below midrule) so spanning headers don't bridge gaps
        proj_lines = frag_lines[header_idx_end:] if header_idx_end < len(frag_lines) else frag_lines
        if not proj_lines:
            proj_lines = frag_lines
        # Exclude single-fragment wide subheader lines when discovering leaf columns
        dense_grid = any(len(row) >= 6 for row in proj_lines)
        col_proj_ivs = [
            (f.bbox[0], f.bbox[2])
            for fl in proj_lines
            if len(fl) >= 2
            for f in fl
            # A spanning comment stays in the matrix but must not join
            # all underlying numeric columns into one interval.
            if not (dense_grid and f.bbox[2]-f.bbox[0] > .32*(tx1-tx0)
                    and len(f.text.split()) >= 4)
        ]
        if not col_proj_ivs:
            col_proj_ivs = [(f.bbox[0], f.bbox[2]) for fl in frag_lines for f in fl]
        col_intervals = _merge_intervals(col_proj_ivs, min_gap=2.0)
        if len(col_intervals) < 2:
            continue

        col_boxes = tuple((iv[0], ty0, iv[1], ty1) for iv in col_intervals)
        n_cols = len(col_boxes)

        # Voronoi column territories extend into half-gutters so centered multi-column headers are mapped cleanly.
        territories: list[tuple[float, float]] = []
        for c_idx in range(n_cols):
            left_bound = cand_bbox[0] if c_idx == 0 else (col_intervals[c_idx - 1][1] + col_intervals[c_idx][0]) / 2.0
            right_bound = cand_bbox[2] if c_idx == n_cols - 1 else (col_intervals[c_idx][1] + col_intervals[c_idx + 1][0]) / 2.0
            territories.append((left_bound, right_bound))

        cells: list[tuple[str, ...]] = []
        cell_boxes: list[tuple[BBox | None, ...]] = []
        spans: list[TableCellSpan] = []

        for r_idx, fl in enumerate(frag_lines):
            row_vals = [""] * n_cols
            row_bxs: list[BBox | None] = [None] * n_cols
            for frag in fl:
                fx0, fy0, fx1, fy1 = frag.bbox
                frag_w = max(1.0, fx1 - fx0)
                t_overlaps = [
                    (c_idx, _interval_overlap(fx0, fx1, terr[0], terr[1]))
                    for c_idx, terr in enumerate(territories)
                ]
                covered = [
                    c_idx for c_idx, ov in t_overlaps
                    if ov >= 6.0 and ((ov / frag_w) >= 0.20 or (ov / max(1, territories[c_idx][1]-territories[c_idx][0])) >= 0.70)
                ]
                if not covered:
                    fc = (fx0 + fx1) / 2.0
                    covered = [min(range(n_cols), key=lambda c: abs(fc - (col_boxes[c][0] + col_boxes[c][2]) / 2.0))]
                start_col = covered[0]
                if len(covered) > 1:
                    spans.append(
                        TableCellSpan(
                            row=r_idx,
                            col=start_col,
                            rowspan=1,
                            colspan=covered[-1] - start_col + 1,
                            text=frag.text,
                        )
                    )
                prev_txt = row_vals[start_col]
                row_vals[start_col] = f"{prev_txt} {frag.text}".strip() if prev_txt else frag.text
                prev_bx = row_bxs[start_col]
                row_bxs[start_col] = (
                    frag.bbox if prev_bx is None
                    else (min(prev_bx[0], fx0), min(prev_bx[1], fy0), max(prev_bx[2], fx1), max(prev_bx[3], fy1))
                )
            cells.append(tuple(row_vals))
            cell_boxes.append(tuple(row_bxs))

        data_slice = cells[header_idx_end:] if header_idx_end < len(cells) else cells
        if not any(sum(1 for c in row if clean_cell(c)) >= 2 for row in data_slice):
            # Reject single-column prose/caption bands accidentally spanned by horizontal rules
            continue

        snap_cand = TableSnapshot(
            page=page_layout.page,
            physical_page_id=page_layout.physical_page_id,
            bbox=cand_bbox,
            columns=col_boxes,
            cells=tuple(cells),
            cell_boxes=tuple(cell_boxes),
            page_width=w,
            page_height=h,
            extraction_method="booktabs_vector",
            header_row_count_hint=header_idx_end if mid_y is not None else None,
        )
        _, chk_data_rows, _ = _extract_header_and_data_rows(snap_cand, tuple(range(n_cols)))
        if any(sum(1 for c in row if clean_cell(c)) >= 2 for row in chk_data_rows):
            if _is_mixed_orientation_plot_box(cand_bbox, words, page_width=w):
                # Reject 2D vector plot frames whose Y-axis labels are rotated 90/270 deg next to upright ticks/legends
                continue
        else:
            # Reject header-only rule fragments with zero >=2-column data rows
            continue

        caption, table_label, unit_hint, text_above, section_text, body_above, body_below = (
            _find_caption_and_body_context(cand_bbox, page_layout.page, page_layout.blocks, h)
        )
        if _is_inside_figure_region(cand_bbox, page_layout.blocks, page_height=h, has_table_caption=bool(caption)):
            # Reject schematic figure sub-diagrams lying immediately above an unseparated Figure caption
            continue
        snapshots.append(
            TableSnapshot(
                page=page_layout.page,
                physical_page_id=page_layout.physical_page_id,
                bbox=cand_bbox,
                columns=col_boxes,
                cells=tuple(cells),
                cell_boxes=tuple(cell_boxes),
                page_width=w,
                page_height=h,
                text_above=text_above,
                section_text=section_text,
                table_index=next_table_idx,
                caption=caption,
                table_label=table_label,
                unit_hint=unit_hint,
                extraction_method="booktabs_vector",
                header_row_count_hint=header_idx_end if mid_y is not None else None,
                spans=tuple(spans),
                body_text_below=body_below,
                body_text_above=body_above,
            )
        )
        next_table_idx += 1

    return tuple(snapshots)


def _is_mixed_orientation_plot_box(
    tb: BBox,
    page_words: Sequence[WordBox],
    *,
    page_width: float = 0.0,
) -> bool:
    """Detect 2D vector plot frames mixing rotated axis labels (inside or along Y-axis) with upright tick/legend text."""
    rot_words = 0
    upright_words = 0
    margin_guard = 0.05 * page_width if page_width > 0.0 else 0.0
    for wb in page_words:
        cx = (wb.bbox[0] + wb.bbox[2]) / 2.0
        cy = (wb.bbox[1] + wb.bbox[3]) / 2.0
        if abs(wb.rotation) in (90, 270):
            in_box = (tb[0] - 2.0 <= cx <= tb[2] + 2.0 and tb[1] - 2.0 <= cy <= tb[3] + 2.0)
            on_y_axis = (
                wb.bbox[0] >= margin_guard
                and tb[0] - 22.0 <= wb.bbox[2] <= tb[0] + 2.0
                and tb[1] <= cy <= tb[3]
            )
            if in_box or on_y_axis:
                rot_words += 1
        elif tb[0] - 2.0 <= cx <= tb[2] + 2.0 and tb[1] - 2.0 <= cy <= tb[3] + 2.0:
            upright_words += 1
    total = rot_words + upright_words
    return rot_words >= 1 and upright_words >= 2 and total > 0 and (rot_words / total) < 0.70


def _is_inside_figure_region(
    table_bbox: BBox,
    blocks: Sequence[TextBlock],
    *,
    page_height: float,
    has_table_caption: bool = False,
) -> bool:
    """Return True when a candidate table box sits directly above a Figure caption with no prose/table barrier."""
    if has_table_caption or not blocks:
        return False
    tx0, ty0, tx1, ty1 = table_bbox
    tw = max(1.0, tx1 - tx0)
    h = max(1.0, page_height)
    for fc in blocks:
        ftxt = fc.text.strip()
        if not _FIGURE_CAPTION_RE.match(ftxt):
            continue
        if fc.bbox[1] < ty0 or (fc.bbox[1] - ty1) > 0.48 * h:
            continue
        if _interval_overlap(tx0, tx1, fc.bbox[0], fc.bbox[2]) < 0.40 * tw:
            continue
        band_x0 = min(tx0, fc.bbox[0]) - 2.0
        band_x1 = max(tx1, fc.bbox[2]) + 2.0
        has_barrier = False
        for b in blocks:
            if b is fc:
                continue
            btxt = b.text.strip()
            if not btxt or b.bbox[1] < ty1 - 1.0 or b.bbox[3] > fc.bbox[1] + 1.0:
                continue
            bw = max(1.0, b.bbox[2] - b.bbox[0])
            if _interval_overlap(band_x0, band_x1, b.bbox[0], b.bbox[2]) < 0.35 * bw:
                continue
            is_heading = (len(btxt) <= 80 and (bool(_ARABIC_HEADING_RE.match(btxt)) or bool(_ROMAN_HEADING_RE.match(btxt))))
            is_prose = (b.role == "body" and len(btxt) >= 80 and not _CAPTION_RE.match(btxt))
            if _TABLE_CAPTION_RE.match(btxt) or is_prose or is_heading:
                has_barrier = True
                break
        if not has_barrier:
            return True
    return False


def _deduplicate_overlapping_tables(tables: Sequence[TableSnapshot]) -> tuple[TableSnapshot, ...]:
    """Keep the most informative table when nested or partial sub-boxes overlap >= 65% of the smaller bbox."""
    if len(tables) <= 1:
        return tuple(tables)

    def _score(t: TableSnapshot) -> tuple[int, int, float]:
        non_empty = sum(1 for r in t.cells for c in r if clean_cell(c))
        area = max(1.0, (t.bbox[2] - t.bbox[0]) * (t.bbox[3] - t.bbox[1]))
        return (non_empty, len(t.cells) * max(1, len(t.columns)), area)

    kept: list[TableSnapshot] = []
    for cand in sorted(tables, key=_score, reverse=True):
        c_area = max(1.0, (cand.bbox[2] - cand.bbox[0]) * (cand.bbox[3] - cand.bbox[1]))
        overlaps_kept = False
        for k in kept:
            k_area = max(1.0, (k.bbox[2] - k.bbox[0]) * (k.bbox[3] - k.bbox[1]))
            inter = (
                _interval_overlap(cand.bbox[0], cand.bbox[2], k.bbox[0], k.bbox[2])
                * _interval_overlap(cand.bbox[1], cand.bbox[3], k.bbox[1], k.bbox[3])
            )
            if (inter / min(c_area, k_area)) >= 0.65:
                overlaps_kept = True
                break
        if not overlaps_kept:
            kept.append(cand)

    kept.sort(key=lambda t: (t.bbox[1], t.bbox[0]))
    return tuple(dataclasses.replace(t, table_index=i) for i, t in enumerate(kept))


def _extract_unruled_rows_below_header(
    page_words: Sequence[WordBox],
    header_bbox: BBox,
    col_boxes: Sequence[BBox],
    bottom_limit: float,
    *,
    page_height: float,
) -> tuple[tuple[tuple[str, ...], ...], tuple[tuple[BBox | None, ...], ...], float]:
    """Recover unruled data rows aligned under a boxed multi-column table header (semi-ruled tables)."""
    if not page_words or len(col_boxes) < 2 or bottom_limit <= header_bbox[3]:
        return (), (), header_bbox[3]

    n_cols = len(col_boxes)
    hx0, _, hx1, hy1 = header_bbox
    cand_words = [
        wb for wb in page_words
        if wb.bbox[1] >= hy1 - 1.5
        and wb.bbox[3] <= bottom_limit + 1.0
        and wb.bbox[0] >= hx0 - 10.0
        and wb.bbox[2] <= hx1 + 10.0
        and abs(wb.rotation) not in (90, 270)
    ]
    vis_lines = _cluster_words_into_lines(cand_words)
    if not vis_lines:
        return (), (), hy1

    line_heights = [max(4.0, max(w.bbox[3] for w in ln) - min(w.bbox[1] for w in ln)) for ln in vis_lines]
    med_lh = statistics.median(line_heights) if line_heights else 10.0

    territories: list[tuple[float, float]] = []
    for c_idx in range(n_cols):
        left_b = hx0 - 8.0 if c_idx == 0 else (col_boxes[c_idx - 1][2] + col_boxes[c_idx][0]) / 2.0
        right_b = hx1 + 8.0 if c_idx == n_cols - 1 else (col_boxes[c_idx][2] + col_boxes[c_idx + 1][0]) / 2.0
        territories.append((left_b, right_b))

    rows_out: list[tuple[str, ...]] = []
    boxes_out: list[tuple[BBox | None, ...]] = []
    prev_y1 = hy1
    max_y1 = hy1

    for ln in vis_lines:
        ly0 = min(w.bbox[1] for w in ln)
        ly1 = max(w.bbox[3] for w in ln)
        if (ly0 - prev_y1) > max(26.0, 2.4 * med_lh):
            break
        line_txt = " ".join(w.text for w in ln).strip()
        if not line_txt:
            continue
        if _CAPTION_RE.match(line_txt) or _ARABIC_HEADING_RE.match(line_txt):
            break
        frags = _merge_line_words_to_fragments(ln)
        if len(frags) == 1 and len(line_txt) >= 60 and (frags[0].bbox[2] - frags[0].bbox[0]) >= 0.70 * max(1.0, hx1 - hx0):
            # Continuous narrative paragraph bridging columns terminates the table
            break

        row_vals = [""] * n_cols
        row_bxs: list[BBox | None] = [None] * n_cols
        for frag in frags:
            fx0, fy0, fx1, fy1 = frag.bbox
            fc = (fx0 + fx1) / 2.0
            target_col = next(
                (idx for idx, (lb, rb) in enumerate(territories) if lb <= fc <= rb),
                min(range(n_cols), key=lambda idx: abs(fc - (col_boxes[idx][0] + col_boxes[idx][2]) / 2.0)),
            )
            row_vals[target_col] = f"{row_vals[target_col]} {frag.text}".strip() if row_vals[target_col] else frag.text
            prev_b = row_bxs[target_col]
            row_bxs[target_col] = (
                frag.bbox if prev_b is None
                else (min(prev_b[0], fx0), min(prev_b[1], fy0), max(prev_b[2], fx1), max(prev_b[3], fy1))
            )

        non_empty_cols = sum(1 for v in row_vals if clean_cell(v))
        if non_empty_cols < 2 and len(rows_out) == 0:
            # Avoid turning plain prose lines under a single-row callout box into a false table
            break
        if non_empty_cols >= 1:
            rows_out.append(tuple(row_vals))
            boxes_out.append(tuple(row_bxs))
            prev_y1 = ly1
            max_y1 = ly1

    if sum(1 for r in rows_out if sum(1 for c in r if clean_cell(c)) >= 2) < 1:
        return (), (), hy1
    return tuple(rows_out), tuple(boxes_out), min(page_height, max_y1 + 2.0)


# ---------------------------------------------------------------------------
# Module 5: Font Clustering & Multi-Style Scientific Section Tree
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScanCoverage:
    """Coverage record for deterministic page scanning."""

    total_pages: int
    scanned_pages: int
    failed_pages: tuple[int, ...] = ()
    corrupted_blocks: int = 0
    ocr_pages_attempted: int = 0


@dataclass(frozen=True)
class SectionEntry:
    """Single hierarchical section entry in the document tree."""

    title: str
    level: int
    start_page: int
    end_page: int
    kind: str
    source: str = "heading_font_cluster"
    anchor_text: str = ""
    block_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "level": self.level,
            "start_page": self.start_page,
            "end_page": self.end_page,
            "kind": self.kind,
            "source": self.source,
            "anchor_text": self.anchor_text,
        }


@dataclass(frozen=True)
class SectionIndex:
    """Immutable hierarchical section index across physical pages."""

    entries: tuple[SectionEntry, ...]
    coverage: ScanCoverage
    body_font_size: float = 10.0

    def entries_for_page(self, page: int) -> tuple[SectionEntry, ...]:
        return tuple(e for e in self.entries if e.start_page <= page <= e.end_page)

    def section_for_page(self, page: int) -> SectionEntry | None:
        covering = self.entries_for_page(page)
        if not covering:
            return None
        return max(covering, key=lambda e: (e.level, e.start_page))

    def is_same_section(self, page_a: int, page_b: int) -> bool:
        sa = self.section_for_page(page_a)
        sb = self.section_for_page(page_b)
        if sa is None or sb is None:
            return False
        return sa.title == sb.title and sa.level == sb.level

    def to_dict(self) -> dict[str, Any]:
        return {
            "body_font_size": round(self.body_font_size, 2),
            "coverage": dataclasses.asdict(self.coverage),
            "entries": [e.to_dict() for e in self.entries],
        }


def _classify_scientific_heading(
    block: TextBlock,
    *,
    body_font_size: float,
    is_first_page_top: bool,
    allow_document_title: bool = True,
    allow_unnumbered_font_fallback: bool = True,
) -> tuple[int, str] | None:
    """Detect section level and kind using numbering grammar + relative typography."""
    if block.health_status == "corrupted" or abs(block.rotation) in (90, 270):
        return None
    if block.role in (
        "running_header", "running_footer", "line_number",
        "margin_stamp", "footnote", "caption", "display_formula", "table",
    ):
        return None
    text = re.sub(r"\s+", " ", block.text).strip()
    if not text or len(text) > 120 or _CAPTION_RE.match(text):
        return None
    alpha_chars = re.findall(r"[A-Za-z\u4e00-\u9fff]", text)
    if len(alpha_chars) < 2:
        return None
    if text.endswith((".", "。", ",", ";", "?", "!")) and not re.match(r"^\d+\.\d+", text):
        # Likely prose sentence unless very large font title
        if block.avg_font_size < 1.25 * body_font_size:
            return None

    size_ratio = block.avg_font_size / max(1.0, body_font_size)
    norm = normalize_text(text)

    if allow_document_title and is_first_page_top and (size_ratio >= 1.25 or (block.is_bold and size_ratio >= 1.20)) and len(text) >= 8 and not _ARABIC_HEADING_RE.match(text) and norm not in _UNNUMBERED_SECTION_KEYWORDS:
        return (1, "document_title")

    if m := _APPENDIX_HEADING_RE.match(text):
        dot_depth = m.group(1).count(".") + 1
        return (min(3, dot_depth), "appendix")

    if block.is_bold and (m := re.match(r"^([A-Z](?:\.\d+)+)\s+\S", text)):
        return min(4, 1 + m.group(1).count(".")), "subsection"
    if m := _CN_CHAPTER_RE.match(text):
        return (1, "section")
    if m := _CN_SECTION_RE.match(text):
        return (1 if size_ratio >= 1.08 or block.is_bold else 2, "section")
    if m := _CN_SUBSECTION_RE.match(text):
        return (2, "subsection")

    if m := _ARABIC_HEADING_RE.match(text):
        num_str = m.group(1)
        first_num = int(num_str.split(".")[0])
        # Reject years (e.g. "2024 Global...") or large numbers pretending to be sections
        if first_num <= 30 and (size_ratio >= 1.03 or block.is_bold or norm.split(" ", 1)[-1] in _UNNUMBERED_SECTION_KEYWORDS):
            depth = min(4, num_str.count(".") + 1)
            return (depth, "section" if depth == 1 else "subsection")

    if m := _ROMAN_HEADING_RE.match(text):
        if size_ratio >= 1.03 or block.is_bold or text.isupper():
            return (1, "section")

    if m := _ALPHA_SUBHEADING_RE.match(text):
        if (size_ratio >= 1.02 or block.is_bold) and len(text) <= 80:
            return (2, "subsection")

    # Unnumbered structural academic sections
    if norm in _UNNUMBERED_SECTION_KEYWORDS and (size_ratio >= 1.02 or block.is_bold or text.isupper()):
        return (1, "backmatter" if norm in {"references", "bibliography", "acknowledgments", "acknowledgements", "参考文献", "致谢"} else "section")

    # Pure font-clustering fallback for unnumbered bold/large subheadings outside diagram/author zones
    toks = text.split()
    all_single_char_toks = bool(toks) and all(len(re.sub(r"[^A-Za-z0-9\u4e00-\u9fff]", "", t)) <= 1 for t in toks)
    if allow_unnumbered_font_fallback and len(alpha_chars) >= 4 and not all_single_char_toks:
        if size_ratio >= 1.22 and len(text) <= 90 and len(toks) <= 14:
            return (1, "section")
        if block.is_bold and size_ratio >= 1.08 and len(text) <= 70 and len(toks) <= 10:
            return (2, "subsection")

    return None


def _block_inside_any_box(block_bbox: BBox, boxes: Sequence[BBox], *, min_cov: float = 0.40) -> bool:
    bw = max(1.0, block_bbox[2] - block_bbox[0])
    bh = max(1.0, block_bbox[3] - block_bbox[1])
    b_area = bw * bh
    for box in boxes:
        iw = _interval_overlap(block_bbox[0], block_bbox[2], box[0], box[2])
        ih = _interval_overlap(block_bbox[1], block_bbox[3], box[1], box[3])
        if (iw * ih) / b_area >= min_cov:
            return True
    return False


def is_toc_page(text: str) -> bool:
    """Return True when a physical page is predominantly a Table of Contents page."""
    if not text or not text.strip():
        return False
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False
    has_toc_hdr = any(_TOC_HEADER_RE.match(ln) for ln in lines[:4])
    toc_hits = sum(1 for ln in lines if _TOC_LINE_RE.search(ln))
    if toc_hits >= 4:
        return True
    if has_toc_hdr:
        page_num_tail_hits = sum(
            1 for ln in lines
            if _TOC_LINE_RE.search(ln) or bool(re.search(r"\S\s+(?:\d{1,4}|[ivxlcdm]{1,6})\s*$", ln, re.IGNORECASE))
        )
        return page_num_tail_hits >= 2
    return False


def build_scientific_section_index(
    ordered_pages: Sequence[PageLayout],
    *,
    bookmarks: Sequence[tuple[str, int, int]] = (),
    failed_pages: Iterable[int] = (),
    corrupted_blocks: int = 0,
    ocr_pages_attempted: int = 0,
) -> tuple[SectionIndex, tuple[PageLayout, ...]]:
    """Build hierarchical SectionIndex and attach reading-order `section_path` to every block."""
    body_size = compute_body_font_size(ordered_pages)
    max_page = max((pg.page for pg in ordered_pages), default=0)
    failed = tuple(sorted(set(int(p) for p in failed_pages)))
    scanned = sum(1 for pg in ordered_pages if pg.blocks or pg.raw_text.strip())

    raw_entries: list[tuple[int, int, str, str, str, str, str | None]] = []
    # (page, level, title, kind, source, anchor, block_id)

    for title, page_num, level in bookmarks:
        if 1 <= page_num <= max(1, max_page):
            raw_entries.append((page_num, max(1, level), title.strip(), "bookmark", "bookmark", title.strip()[:80], None))

    updated_pages: list[PageLayout] = []
    active_stack: list[tuple[int, str]] = []
    seen_doc_title = False
    seen_structural_section = False

    for pg in ordered_pages:
        h = pg.height or 1.0
        fig_tbl_boxes: list[BBox] = [im.bbox for im in pg.images] + [tb.bbox for tb in pg.tables]
        # Vector diagrams can contain large text but no embedded image.
        # Local clusters of short rotated labels below a heading-like label
        # provide evidence without suppressing the real appendix heading.
        rotated = [b for b in pg.blocks if abs(b.rotation) in (90, 270) and len(b.text) < 50]
        pg_combined_text = pg.raw_text or "\n".join(b.text for b in pg.blocks if b.role not in ("running_header", "running_footer"))
        if is_toc_page(pg_combined_text):
            raw_entries.append((pg.page, 1, "Table of Contents", "toc", "toc_page_detector", "Table of Contents", None))
            updated_pages.append(
                dataclasses.replace(
                    pg,
                    blocks=tuple(
                        dataclasses.replace(b, section_path=tuple(t for _, t in active_stack))
                        for b in pg.blocks
                    ),
                )
            )
            continue
        new_blocks: list[TextBlock] = []
        for blk in pg.blocks:
            is_first_top = pg.page == 1 and (blk.bbox[1] / h) <= 0.35
            in_fig_or_tbl = _block_inside_any_box(blk.bbox, fig_tbl_boxes)
            if len(pg.vector_lines) >= 10 and len(rotated) >= 5:
                near = sum(1 for b in rotated if -10 <= b.bbox[1] - blk.bbox[3] <= 0.12 * h)
                in_fig_or_tbl |= near >= 4 and blk.avg_font_size > 1.5 * body_size
            in_author_zone = pg.page == 1 and seen_doc_title and not seen_structural_section and (blk.bbox[1] / h) <= 0.35
            cls = _classify_scientific_heading(
                blk,
                body_font_size=body_size,
                is_first_page_top=is_first_top,
                allow_document_title=not seen_doc_title,
                allow_unnumbered_font_fallback=(not in_fig_or_tbl) and (not in_author_zone),
            )
            if cls is not None:
                level, kind = cls
                if kind == "document_title":
                    seen_doc_title = True
                elif kind in ("section", "subsection", "appendix", "backmatter"):
                    seen_structural_section = True
                title = re.sub(r"\s+", " ", blk.text).strip()
                while active_stack and active_stack[-1][0] >= level:
                    active_stack.pop()
                active_stack.append((level, title))
                raw_entries.append((pg.page, level, title, kind, "heading_font_cluster", title[:80], blk.block_id))
                new_role = "title" if kind == "document_title" else "heading"
                new_blocks.append(
                    dataclasses.replace(
                        blk,
                        role=new_role,
                        section_path=tuple(t for _, t in active_stack),
                    )
                )
            else:
                new_blocks.append(
                    dataclasses.replace(blk, section_path=tuple(t for _, t in active_stack))
                )
        updated_pages.append(dataclasses.replace(pg, blocks=tuple(new_blocks)))

    # Deduplicate bookmark vs heading collisions on same page & title (invariant to numbering prefixes)
    def _strip_sec_prefix(t: str) -> str:
        s = re.sub(r"^\s*(?:第[一二三四五六七八九十百]+[章节]\s*|[一二三四五六七八九十]+[、.]\s*|[（(][一二三四五六七八九十]+[)）]\s*)", "", t)
        s = re.sub(r"^\s*(?:\d+(?:\.\d+){0,3}|[IVX]{1,5}|[A-Z])\.?\s+", "", s)
        return s.strip() or t.strip()

    seen: set[tuple[int, str]] = set()
    deduped: list[tuple[int, int, str, str, str, str, str | None]] = []
    for item in sorted(raw_entries, key=lambda x: (x[0], x[4] != "heading_font_cluster")):
        key = (item[0], normalize_text(_strip_sec_prefix(item[2])) or normalize_text(item[2]))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)

    entries: list[SectionEntry] = []
    for i, (start_p, level, title, kind, source, anchor, blk_id) in enumerate(deduped):
        end_p = max_page if max_page >= start_p else start_p
        for j in range(i + 1, len(deduped)):
            next_p, next_level = deduped[j][0], deduped[j][1]
            if next_level <= level and next_p > start_p:
                end_p = next_p - 1
                break
        entries.append(
            SectionEntry(
                title=title,
                level=level,
                start_page=start_p,
                end_page=max(start_p, end_p),
                kind=kind,
                source=source,
                anchor_text=anchor,
                block_id=blk_id,
            )
        )

    coverage = ScanCoverage(
        total_pages=max(len(ordered_pages), max_page),
        scanned_pages=scanned,
        failed_pages=failed,
        corrupted_blocks=corrupted_blocks,
        ocr_pages_attempted=ocr_pages_attempted,
    )
    return SectionIndex(tuple(entries), coverage, body_font_size=body_size), tuple(updated_pages)


# ---------------------------------------------------------------------------
# Module 6: GriTS & Scientific Cross-Page Table Stitcher
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FeatureScore:
    name: str
    passed: bool
    score: int
    value: float | None
    threshold: float | None
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "score": self.score,
            "value": round(self.value, 4) if self.value is not None else None,
            "threshold": self.threshold,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ColumnMapping:
    prev_col_index: int
    next_col_index: int
    prev_header: str
    next_header: str
    data_type: str
    unit: str | None
    x_iou: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "prev_col_index": self.prev_col_index,
            "next_col_index": self.next_col_index,
            "prev_header": self.prev_header,
            "next_header": self.next_header,
            "data_type": self.data_type,
            "unit": self.unit,
            "x_iou": round(self.x_iou, 4),
        }


@dataclass(frozen=True)
class InheritedBasis:
    caption: str | None = None
    caption_source_page: int | None = None
    table_label: str | None = None
    table_label_source_page: int | None = None
    section_title: str | None = None
    section_source_page: int | None = None
    unit: str | None = None
    unit_source_page: int | None = None
    header_source_page: int | None = None
    evidence_snippets: tuple[tuple[str, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "caption": self.caption,
            "caption_source_page": self.caption_source_page,
            "table_label": self.table_label,
            "table_label_source_page": self.table_label_source_page,
            "section_title": self.section_title,
            "section_source_page": self.section_source_page,
            "unit": self.unit,
            "unit_source_page": self.unit_source_page,
            "header_source_page": self.header_source_page,
            "evidence_snippets": dict(self.evidence_snippets),
        }


@dataclass(frozen=True)
class RowProvenance:
    merged_row_index: int
    source_page: int
    physical_page_id: str
    source_table_index: int
    source_row_index: int
    row_bbox: BBox
    cell_boxes: tuple[BBox | None, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "merged_row_index": self.merged_row_index,
            "source_page": self.source_page,
            "physical_page_id": self.physical_page_id,
            "source_table_index": self.source_table_index,
            "source_row_index": self.source_row_index,
            "row_bbox": [round(v, 2) for v in self.row_bbox],
        }


@dataclass(frozen=True)
class PostCheckResult:
    name: str
    passed: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "passed": self.passed, "detail": self.detail}


@dataclass(frozen=True)
class GriTSScore:
    grits_top: float
    grits_con: float
    rows_a: int
    cols_a: int
    rows_b: int
    cols_b: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "grits_top": round(self.grits_top, 4),
            "grits_con": round(self.grits_con, 4),
            "rows_a": self.rows_a,
            "cols_a": self.cols_a,
            "rows_b": self.rows_b,
            "cols_b": self.cols_b,
        }


@dataclass(frozen=True)
class PairStitchDecision:
    prev_page: int
    next_page: int
    prev_table_index: int
    next_table_index: int
    prev_physical_page_id: str
    next_physical_page_id: str
    prev_bbox: BBox
    next_bbox: BBox
    feature_scores: tuple[FeatureScore, ...]
    total_score: int
    confidence: Literal["high", "low", "reject"]
    hard_cutoffs: tuple[str, ...]
    post_checks: tuple[PostCheckResult, ...]
    post_checks_passed: bool
    merged: bool
    duplicate_header_rows_removed: int
    column_map: tuple[ColumnMapping, ...]
    inherited_basis: InheritedBasis | None
    grits: GriTSScore | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "prev_page": self.prev_page,
            "next_page": self.next_page,
            "prev_table_index": self.prev_table_index,
            "next_table_index": self.next_table_index,
            "prev_physical_page_id": self.prev_physical_page_id,
            "next_physical_page_id": self.next_physical_page_id,
            "prev_bbox": [round(v, 2) for v in self.prev_bbox],
            "next_bbox": [round(v, 2) for v in self.next_bbox],
            "feature_scores": [f.to_dict() for f in self.feature_scores],
            "total_score": self.total_score,
            "confidence": self.confidence,
            "hard_cutoffs": list(self.hard_cutoffs),
            "post_checks": [pc.to_dict() for pc in self.post_checks],
            "post_checks_passed": self.post_checks_passed,
            "merged": self.merged,
            "duplicate_header_rows_removed": self.duplicate_header_rows_removed,
            "column_map": [cm.to_dict() for cm in self.column_map],
            "inherited_basis": self.inherited_basis.to_dict() if self.inherited_basis else None,
            "grits": self.grits.to_dict() if self.grits else None,
        }


@dataclass(frozen=True)
class StitchedTable:
    table_id: str
    source_pages: tuple[int, ...]
    physical_anchors: tuple[tuple[int, str, int, BBox], ...]
    snapshot: TableSnapshot
    row_provenance: tuple[RowProvenance, ...]
    column_map: tuple[ColumnMapping, ...]
    inherited_basis: InheritedBasis
    header_rows: tuple[tuple[str, ...], ...]
    grits: GriTSScore
    duplicate_header_rows_removed: int = 0
    removed_duplicate_rows: tuple[dict[str, Any], ...] = ()
    post_checks: tuple[PostCheckResult, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        cells_matrix, span_unresolved = build_table_cell_matrix(
            self.snapshot.cells,
            self.snapshot.cell_boxes,
            len(self.header_rows),
            self.snapshot.page,
            self.snapshot.physical_page_id,
            spans=self.snapshot.spans,
            row_provenance=self.row_provenance,
            table_bbox=self.snapshot.bbox,
        )
        html_str = _table_to_html(
            self.header_rows,
            self.snapshot.cells[len(self.header_rows):],
            spans=self.snapshot.spans,
        )
        return {
            "table_id": self.table_id,
            "source_pages": list(self.source_pages),
            "physical_anchors": [
                {
                    "page": p,
                    "physical_page_id": pid,
                    "table_index": tidx,
                    "bbox": [round(v, 2) for v in bbox],
                }
                for p, pid, tidx, bbox in self.physical_anchors
            ],
            "caption": self.inherited_basis.caption or self.snapshot.caption,
            "header_rows": [list(r) for r in self.header_rows],
            "rows": [list(r) for r in self.snapshot.cells[len(self.header_rows):]],
            "cells": cells_matrix,
            "spans": [s.to_dict() for s in self.snapshot.spans],
            "span_unresolved": span_unresolved,
            "html": html_str,
            "merged_row_count": len(self.snapshot.cells),
            "header_row_count": len(self.header_rows),
            "column_count": len(self.snapshot.columns),
            "duplicate_header_rows_removed": self.duplicate_header_rows_removed,
            "post_checks_passed": True,
            "column_map": [cm.to_dict() for cm in self.column_map],
            "inherited_basis": self.inherited_basis.to_dict(),
            "grits": self.grits.to_dict(),
            "row_provenance": [rp.to_dict() for rp in self.row_provenance],
            "stitch_audit": {
                "column_mapping": [cm.next_col_index for cm in self.column_map],
                "removed_duplicate_rows": list(self.removed_duplicate_rows),
                "conservation_passed": True,
                "post_checks": [pc.to_dict() for pc in self.post_checks],
            },
        }


class _HtmlTableRoundtripParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self.spans = []
        self.filled = set()
        self._in_row = False
        self._in_cell = False
        self._cur_cell: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self._in_row = True
            self.rows.append([])
        elif tag in ("th", "td") and self._in_row:
            props = dict(attrs)
            r, c = len(self.rows)-1, len(self.rows[-1])
            while (r,c) in self.filled:
                self.rows[-1].append("")
                c += 1
            rs, cs = int(props.get("rowspan", 1)), int(props.get("colspan", 1))
            if not (1 <= rs <= 1000 and 1 <= cs <= 1000):
                raise ValueError("invalid span")
            self.spans.append((r,c,rs,cs))
            for i in range(r,r+rs):
                for j in range(c,c+cs):
                    if (i,j) in self.filled:
                        raise ValueError("overlapping span")
                    self.filled.add((i,j))
            self._in_cell = True
            self._cur_cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("th", "td") and self._in_cell:
            self.rows[-1].append("".join(self._cur_cell).strip())
            self._in_cell = False
        elif tag == "tr":
            self._in_row = False

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._cur_cell.append(data)


def _table_to_html(
    header_rows: Sequence[Sequence[str]],
    data_rows: Sequence[Sequence[str | None]],
    *,
    spans: Sequence[TableCellSpan] = (),
) -> str:
    """Serialize table matrix to escaped HTML preserving verified rowspan/colspan."""
    all_rows = [list(r) for r in header_rows] + [list(r) for r in data_rows]
    if not all_rows:
        return "<table></table>"
    ncols = max((len(r) for r in all_rows), default=0)
    span_map = {(sp.row, sp.col): sp for sp in spans}
    covered: set[tuple[int, int]] = set()
    for sp in spans:
        for dr in range(sp.rowspan):
            for dc in range(sp.colspan):
                if dr != 0 or dc != 0:
                    covered.add((sp.row + dr, sp.col + dc))

    def _render_section(r_indices: range, tag: str) -> list[str]:
        out_lines: list[str] = []
        for r in r_indices:
            row = all_rows[r]
            cells_html: list[str] = []
            for c in range(ncols):
                if (r, c) in covered:
                    continue
                sp = span_map.get((r, c))
                attrs = ""
                if sp is not None:
                    if sp.rowspan > 1:
                        attrs += f' rowspan="{sp.rowspan}"'
                    if sp.colspan > 1:
                        attrs += f' colspan="{sp.colspan}"'
                val = clean_cell(row[c] if c < len(row) else "")
                cells_html.append(f"<{tag}{attrs}>{html.escape(val)}</{tag}>")
            out_lines.append("<tr>" + "".join(cells_html) + "</tr>")
        return out_lines

    parts = ["<table>"]
    n_hdr = len(header_rows)
    if n_hdr > 0:
        parts.append("<thead>" + "".join(_render_section(range(n_hdr), "th")) + "</thead>")
    if n_hdr < len(all_rows):
        parts.append("<tbody>" + "".join(_render_section(range(n_hdr, len(all_rows)), "td")) + "</tbody>")
    parts.append("</table>")
    return "".join(parts)


def _verify_html_table_roundtrip(html_str: str, expected_rows: Sequence[Sequence[str | None]], cells=None) -> bool:
    parser = _HtmlTableRoundtripParser()
    try:
        parser.feed(html_str)
        parser.close()
    except Exception:
        return False
    if cells is not None and parser.spans != [(c.get("row"),c.get("column"),c.get("rowspan"),c.get("colspan")) for c in cells]:
        return False
    expected = [[clean_cell(c) for c in row] for row in expected_rows]
    width = max(map(len, expected), default=0)
    if len(parser.filled) != width * len(expected) or len(expected) != len(parser.rows):
        return False
    return all(len(row) <= width and [clean_cell(x) for x in row]+[""]*(width-len(row)) == exp+[""]*(width-len(exp))
               for row,exp in zip(parser.rows,expected))


def build_table_cell_matrix(
    cells: Sequence[Sequence[str | None]],
    cell_boxes: Sequence[Sequence[BBox | None]],
    header_row_count: int,
    default_page: int,
    default_physical_page_id: str,
    *,
    spans: Sequence[TableCellSpan] = (),
    row_provenance: Sequence[RowProvenance] = (),
    table_bbox: BBox = (0.0, 0.0, 1.0, 1.0),
    span_evidence: str = "vector_and_alignment",
) -> tuple[list[dict[str, Any]], bool]:
    """Build structured per-cell matrix with header_path, real provenance bbox, and unresolved-span flag."""
    if not cells:
        return [], False
    ncols = max((len(r) for r in cells), default=0)
    hdr_rows = [[clean_cell(c) for c in cells[r]] for r in range(min(header_row_count, len(cells)))]
    # Build hierarchical header_path per leaf column
    expanded_hdr = [list(r[:ncols]) + [""] * max(0, ncols - len(r)) for r in hdr_rows]
    if len(expanded_hdr) >= 2:
        carry = ""
        for c in range(1, ncols):
            if expanded_hdr[0][c]:
                carry = expanded_hdr[0][c]
            elif carry and expanded_hdr[1][c]:
                expanded_hdr[0][c] = carry
    header_paths: list[list[str]] = []
    for c in range(ncols):
        path: list[str] = []
        for r in range(len(expanded_hdr)):
            v = expanded_hdr[r][c]
            if v and (not path or normalize_text(v) != normalize_text(path[-1])):
                path.append(v)
        header_paths.append(path)

    span_map = {(sp.row, sp.col): sp for sp in spans}
    covered: set[tuple[int, int]] = set()
    for sp in spans:
        for dr in range(sp.rowspan):
            for dc in range(sp.colspan):
                if dr != 0 or dc != 0:
                    covered.add((sp.row + dr, sp.col + dc))

    # Flag potential unresolved vertical span if a non-first data column has blank directly under a value
    # while col 0 has text and no explicit rowspan covers it.
    span_unresolved = False
    for r in range(header_row_count + 1, len(cells)):
        if len(cells[r]) >= 2 and not clean_cell(cells[r][0]) and clean_cell(cells[r - 1][0]) and (r - 1, 0) not in span_map:
            span_unresolved = True
            break

    matrix: list[dict[str, Any]] = []
    for r_idx, row in enumerate(cells):
        rp = row_provenance[r_idx] if r_idx < len(row_provenance) else None
        pg = rp.source_page if rp else default_page
        pid = rp.physical_page_id if rp else default_physical_page_id
        for c_idx in range(ncols):
            if (r_idx, c_idx) in covered:
                continue
            raw_val = row[c_idx] if c_idx < len(row) else ""
            raw_txt = clean_cell(raw_val)
            sp = span_map.get((r_idx, c_idx))
            c_box = (
                cell_boxes[r_idx][c_idx]
                if r_idx < len(cell_boxes) and c_idx < len(cell_boxes[r_idx]) and cell_boxes[r_idx][c_idx] is not None
                else (rp.row_bbox if rp else table_bbox)
            )
            matrix.append({
                "row": r_idx,
                "column": c_idx,
                "rowspan": sp.rowspan if sp else 1,
                "colspan": sp.colspan if sp else 1,
                "header_path": header_paths[c_idx] if c_idx < len(header_paths) else [],
                "raw_text": raw_txt,
                "sources": [{
                    "page": pg,
                    "physical_page_id": pid,
                    "bbox": [round(v, 2) for v in c_box],
                }],
                "span_evidence": span_evidence if sp else "cell_grid_alignment",
                "verification_state": "NATIVE_UNVERIFIED",
            })
    return matrix, span_unresolved


@dataclass(frozen=True)
class StitchResult:
    decisions: tuple[PairStitchDecision, ...]
    stitched_tables: tuple[StitchedTable, ...]
    page_tables: Mapping[int, tuple[TableSnapshot, ...]]
    low_confidence_candidates: tuple[PairStitchDecision, ...]
    rejected_candidates: tuple[PairStitchDecision, ...]


def _lcs_length(a: str, b: str) -> int:
    if not a or not b:
        return 0
    if a == b:
        return len(a)
    a_s, b_s = a[:120], b[:120]
    prev = [0] * (len(b_s) + 1)
    for ch_a in a_s:
        curr = [0] * (len(b_s) + 1)
        for j, ch_b in enumerate(b_s, 1):
            curr[j] = (prev[j - 1] + 1) if ch_a == ch_b else max(prev[j], curr[j - 1])
        prev = curr
    return prev[-1]


def _cell_text_similarity(a: str, b: str) -> float:
    na, nb = normalize_text(a), normalize_text(b)
    if not na and not nb:
        return 1.0
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    return (2.0 * _lcs_length(na, nb)) / (len(na[:120]) + len(nb[:120]))


def _align_1d_weighted(sim_matrix: Sequence[Sequence[float]]) -> tuple[float, list[tuple[int, int]]]:
    m = len(sim_matrix)
    n = len(sim_matrix[0]) if m else 0
    if m == 0 or n == 0:
        return 0.0, []
    dp = [[0.0] * (n + 1) for _ in range(m + 1)]
    for i in range(1, m + 1):
        row_sim = sim_matrix[i - 1]
        for j in range(1, n + 1):
            dp[i][j] = max(dp[i - 1][j - 1] + row_sim[j - 1], dp[i - 1][j], dp[i][j - 1])
    pairs: list[tuple[int, int]] = []
    i, j = m, n
    while i > 0 and j > 0:
        if dp[i][j] == dp[i - 1][j]:
            i -= 1
        elif dp[i][j] == dp[i][j - 1]:
            j -= 1
        else:
            pairs.append((i - 1, j - 1))
            i -= 1
            j -= 1
    pairs.reverse()
    return dp[m][n], pairs


def compute_grits(
    grid_a: Sequence[Sequence[str | None]],
    grid_b: Sequence[Sequence[str | None]],
) -> GriTSScore:
    """Compute Factored 2D-LCS GriTS-Top and GriTS-Con between two 2D cell grids."""
    rows_a = len(grid_a)
    cols_a = max((len(r) for r in grid_a), default=0)
    rows_b = len(grid_b)
    cols_b = max((len(r) for r in grid_b), default=0)
    total_a, total_b = rows_a * cols_a, rows_b * cols_b
    if total_a == 0 and total_b == 0:
        return GriTSScore(1.0, 1.0, 0, 0, 0, 0)
    if total_a == 0 or total_b == 0:
        return GriTSScore(0.0, 0.0, rows_a, cols_a, rows_b, cols_b)

    norm_a = [[normalize_text((row[c] or "") if c < len(row) else "") for c in range(cols_a)] for row in grid_a]
    norm_b = [[normalize_text((row[c] or "") if c < len(row) else "") for c in range(cols_b)] for row in grid_b]

    if cols_a == cols_b:
        col_pairs = [(c, c) for c in range(cols_a)]
    else:
        sample_rows = min(rows_a, rows_b, 8)
        col_sim = [
            [
                sum(_cell_text_similarity(norm_a[r][ca], norm_b[r][cb]) for r in range(sample_rows)) / max(1, sample_rows)
                for cb in range(cols_b)
            ]
            for ca in range(cols_a)
        ]
        _, col_pairs = _align_1d_weighted(col_sim)

    row_top, row_con = [], []
    for ra in range(rows_a):
        tr, cr = [], []
        for rb in range(rows_b):
            t_sum = 0.0
            c_sum = 0.0
            for ca, cb in col_pairs:
                va, vb = norm_a[ra][ca], norm_b[rb][cb]
                t_sum += 1.0 if bool(va) == bool(vb) else 0.5
                c_sum += _cell_text_similarity(va, vb)
            tr.append(t_sum)
            cr.append(c_sum)
        row_top.append(tr)
        row_con.append(cr)

    top_best, _ = _align_1d_weighted(row_top)
    con_best, _ = _align_1d_weighted(row_con)
    denom = float(total_a + total_b)
    return GriTSScore(
        grits_top=max(0.0, min(1.0, (2.0 * top_best) / denom)),
        grits_con=max(0.0, min(1.0, (2.0 * con_best) / denom)),
        rows_a=rows_a,
        cols_a=cols_a,
        rows_b=rows_b,
        cols_b=cols_b,
    )


def _cell_data_type(raw: str | None) -> str:
    text = unicodedata.normalize("NFKC", (raw or "")).strip()
    if not text or _DASH_EMPTY_RE.fullmatch(text):
        return "empty"
    if _PERCENT_CELL_RE.fullmatch(text):
        return "percent"
    if _MEAN_SD_RE.fullmatch(text):
        return "mean_sd"
    if _CI_RANGE_RE.fullmatch(text):
        return "ci_range"
    if _PVALUE_RE.fullmatch(text):
        return "pvalue"
    if parse_numeric_value(text) is not None:
        return "numeric"
    if _DATE_CELL_RE.fullmatch(text):
        return "date"
    return "text"


def _row_looks_like_scientific_header(row: Sequence[str | None], row_idx: int) -> bool:
    nonempty = [clean_cell(c) for c in row if clean_cell(c)]
    if not nonempty:
        return False
    for cell in nonempty:
        dt = _cell_data_type(cell)
        if dt in ("numeric", "percent", "mean_sd", "ci_range", "pvalue"):
            # Allow bare integer year like 2024 ONLY if short header token >= 1900
            val = parse_numeric_value(cell)
            if val is not None and val == int(val) and 1900 <= int(val) <= 2100:
                continue
            return False
    if row_idx == 0:
        return all(len(c) <= 48 for c in nonempty)
    if row_idx <= 2:
        # Sub-header row typically omits col 0 or repeats concise unit/metric labels
        first_empty = not clean_cell(row[0] if row else "")
        short_all = all(len(c) <= 32 for c in nonempty)
        return short_all and (first_empty or len(nonempty) >= 2)
    return False


def _extract_header_and_data_rows(
    snapshot: TableSnapshot,
    eff_cols: tuple[int, ...],
) -> tuple[tuple[tuple[str, ...], ...], tuple[tuple[str, ...], ...], tuple[int, ...]]:
    projected = [tuple(clean_cell(row[c] if c < len(row) else "") for c in eff_cols) for row in snapshot.cells]
    first_nonempty = 0
    while first_nonempty < len(projected) and all(not c for c in projected[first_nonempty]):
        first_nonempty += 1

    if snapshot.header_row_count_hint == 0:
        return (), tuple(projected), tuple(range(len(projected)))
    if snapshot.header_row_count_hint is not None and snapshot.header_row_count_hint > 0:
        header_end = min(len(projected), snapshot.header_row_count_hint)
        if header_end > first_nonempty:
            return (
                tuple(projected[first_nonempty:header_end]),
                tuple(projected[header_end:]),
                tuple(range(header_end, len(projected))),
            )

    header_end = first_nonempty
    for rel_idx in range(min(3, len(projected) - first_nonempty)):
        abs_idx = first_nonempty + rel_idx
        if _row_looks_like_scientific_header(projected[abs_idx], rel_idx):
            header_end = abs_idx + 1
        else:
            break

    if header_end > first_nonempty:
        return (
            tuple(projected[first_nonempty:header_end]),
            tuple(projected[header_end:]),
            tuple(range(header_end, len(projected))),
        )
    return (), tuple(projected), tuple(range(len(projected)))


def _collapse_header_columns(header_rows: Sequence[Sequence[str]], num_cols: int) -> tuple[str, ...]:
    if not header_rows:
        return tuple("" for _ in range(num_cols))
    expanded = [list(row[:num_cols]) + [""] * max(0, num_cols - len(row)) for row in header_rows]
    if len(expanded) >= 2:
        carry = ""
        for c in range(1, num_cols):
            if expanded[0][c]:
                carry = expanded[0][c]
            elif carry and expanded[1][c]:
                expanded[0][c] = carry
    collapsed: list[str] = []
    for c in range(num_cols):
        parts: list[str] = []
        for r in range(len(expanded)):
            val = expanded[r][c].strip()
            if val and (not parts or normalize_text(val) != normalize_text(parts[-1])):
                parts.append(val)
        collapsed.append(" / ".join(parts))
    return tuple(collapsed)


def _header_unit_token(header: str) -> str | None:
    m = _UNIT_IN_TEXT_RE.search(header)
    if m:
        return normalize_text(m.group(1))
    norm = normalize_text(header)
    if "%" in norm or "％" in norm:
        return "%"
    return None


def _effective_column_indices(snapshot: TableSnapshot) -> tuple[int, ...]:
    if snapshot.columns:
        indices = tuple(
            idx for idx, col in enumerate(snapshot.columns)
            if (col[2] - col[0]) >= MIN_EFFECTIVE_COLUMN_WIDTH_PT
            or any(idx < len(row) and clean_cell(row[idx]) for row in snapshot.cells)
        )
        if indices:
            return indices
        return tuple(range(len(snapshot.columns)))
    max_cols = max((len(row) for row in snapshot.cells), default=0)
    return tuple(range(max_cols))


def _column_interval_norm(snapshot: TableSnapshot, col_idx: int) -> tuple[float, float] | None:
    if snapshot.page_width <= 0:
        return None
    width = snapshot.page_width
    if col_idx < len(snapshot.columns):
        col = snapshot.columns[col_idx]
        x0, x1 = float(col[0]), float(col[2])
        if x1 <= x0:
            return None
        if col_idx + 1 < len(snapshot.columns):
            next_x0 = float(snapshot.columns[col_idx + 1][0])
            if x0 < next_x0 < x1:
                x1 = next_x0
        elif snapshot.cell_boxes:
            unmerged = [
                row[col_idx]
                for row in snapshot.cell_boxes
                if col_idx < len(row) and row[col_idx] is not None
            ]
            if unmerged:
                x0 = max(x0, min(b[0] for b in unmerged))
        return (x0 / width, x1 / width)
    if snapshot.cell_boxes:
        boxes = [
            row[col_idx]
            for row in snapshot.cell_boxes
            if col_idx < len(row) and row[col_idx] is not None and row[col_idx][2] > row[col_idx][0]
        ]
        if boxes:
            xs0 = sorted(float(b[0]) for b in boxes)
            xs1 = sorted(float(b[2]) for b in boxes)
            mid = len(xs0) // 2
            if xs1[mid] > xs0[mid]:
                return (xs0[mid] / width, xs1[mid] / width)
    return None


def _infer_column_data_types(data_rows: Sequence[Sequence[str]], num_cols: int) -> tuple[str, ...]:
    types: list[str] = []
    for c in range(num_cols):
        counts: Counter[str] = Counter()
        for row in data_rows:
            if c < len(row):
                dt = _cell_data_type(row[c])
                if dt != "empty":
                    counts[dt] += 1
        types.append(counts.most_common(1)[0][0] if counts else "empty")
    return tuple(types)


def _extract_numeric_multiset(rows: Sequence[Sequence[str]]) -> Counter[Decimal]:
    counts: Counter[Decimal] = Counter()
    for row in rows:
        for cell in row:
            val = parse_numeric_value(cell)
            if val is not None:
                counts[val] += 1
    return counts


def _row_bbox_from_snapshot(snapshot: TableSnapshot, row_idx: int) -> BBox | None:
    if row_idx < len(snapshot.cell_boxes):
        boxes = [b for b in snapshot.cell_boxes[row_idx] if b is not None]
        if boxes:
            return (
                min(b[0] for b in boxes),
                min(b[1] for b in boxes),
                max(b[2] for b in boxes),
                max(b[3] for b in boxes),
            )
    return None


def _bbox_within_page(bbox: BBox, page_width: float, page_height: float) -> bool:
    if page_width <= 0 or page_height <= 0:
        return False
    tol = 3.0
    return (
        bbox[2] > bbox[0]
        and bbox[3] > bbox[1]
        and bbox[0] >= -tol
        and bbox[1] >= -tol
        and bbox[2] <= page_width + tol
        and bbox[3] <= page_height + tol
    )


def _extract_table_context(snapshot: TableSnapshot, sections: SectionIndex) -> dict[str, Any]:
    local_text = "\n".join(ln.strip() for ln in (snapshot.section_text or "").splitlines() if ln.strip())
    above_text = "\n".join(ln.strip() for ln in (snapshot.text_above or "").splitlines() if ln.strip())
    caption = snapshot.caption.strip()
    table_label = snapshot.table_label

    if not caption:
        for line in reversed(local_text.splitlines()):
            if _CAPTION_RE.match(line) or _CONTINUATION_MARKER_RE.search(line):
                caption = line
                break
    if not table_label:
        for src in (caption, local_text):
            m = _TABLE_LABEL_RE.search(src)
            if m:
                table_label = normalize_text(m.group(1) or m.group(2))
                break

    has_cont_marker = bool(_CONTINUATION_MARKER_RE.search(caption) or _CONTINUATION_MARKER_RE.search(local_text))
    if not has_cont_marker and snapshot.table_index == 0:
        has_cont_marker = bool(_CONTINUATION_MARKER_RE.search(above_text))

    unit_hint = snapshot.unit_hint
    if not unit_hint:
        um = _UNIT_IN_TEXT_RE.search(caption) or _UNIT_IN_TEXT_RE.search(local_text)
        if um:
            unit_hint = um.group(1)

    page_entries = sections.entries_for_page(snapshot.page)
    sec_entry = sections.section_for_page(snapshot.page)

    # Detect distinct new caption title without continuation marker
    stripped_caption = normalize_text(_CONTINUATION_MARKER_RE.sub("", caption))
    return {
        "caption": caption,
        "stripped_caption": stripped_caption,
        "table_label": table_label,
        "has_continuation_marker": has_cont_marker,
        "unit_hint": unit_hint,
        "page_entries": page_entries,
        "section_entry": sec_entry,
        "local_text": local_text,
    }


def _compatible_col_types(dt_a: str, dt_b: str) -> bool:
    if dt_a == dt_b:
        return True
    if "empty" in (dt_a, dt_b):
        return True
    numeric_family = {"numeric", "percent", "mean_sd", "ci_range", "pvalue"}
    return dt_a in numeric_family and dt_b in numeric_family and (
        {dt_a, dt_b} <= {"numeric", "mean_sd"} or {dt_a, dt_b} <= {"numeric", "pvalue"}
    )


class ScientificTableStitcher:
    """Domain-agnostic cross-page table stitcher with 8 features, hard cutoffs, and 5 post-checks."""

    def stitch(
        self,
        pages: Mapping[int, tuple[TableSnapshot, ...]],
        sections: SectionIndex,
    ) -> StitchResult:
        sorted_pages = sorted(p for p in pages if isinstance(p, int) and p >= 1)
        failed_pages = set(sections.coverage.failed_pages)

        decisions: list[PairStitchDecision] = []
        stitched_tables: list[StitchedTable] = []
        active_chains: dict[int, dict[str, Any]] = {}
        absorbed_first_pages: set[int] = set()
        root_override_last: dict[int, TableSnapshot] = {}

        # 0. Evaluate same-page cross-column continuations (left column bottom -> right column top)
        working_pages: dict[int, list[TableSnapshot]] = {p: list(pages.get(p, ())) for p in sorted_pages}
        same_page_chains: list[dict[str, Any]] = []
        for p in sorted_pages:
            tbls = working_pages.get(p, [])
            if len(tbls) < 2:
                continue
            # Detection is y-major. A right-column continuation is typically
            # encountered before its left-column parent in that order.
            i = 0
            while i < len(tbls):
                t_left = tbls[i]
                pw = t_left.page_width or 1.0
                ph = t_left.page_height or 1.0
                if (
                    t_left.bbox[2] <= 0.53 * pw
                    and (t_left.bbox[3] / ph) >= PREV_BOTTOM_Y_MIN
                ):
                    choices = [(j, t) for j, t in enumerate(tbls) if j != i
                               and t.bbox[0] >= .47*pw and t.bbox[1] <= NEXT_TOP_Y_MAX * ph]
                else:
                    choices = []
                for j, t_right in choices:
                    dec, payload = self._evaluate_pair(
                        t_left, t_right, sections,
                        failed_pages=failed_pages, inherited_chain=None,
                        expected_prev_page=p, expected_next_page=p,
                        same_page_cross_column=True,
                    )
                    decisions.append(dec)
                    if dec.merged and payload is not None:
                        ib_cc = dec.inherited_basis
                        merged_cc = dataclasses.replace(
                            t_left,
                            cells=tuple(tuple(r) for r in payload["merged_cells"]),
                            cell_boxes=tuple(tuple(b) for b in payload["merged_cell_boxes"]),
                            caption=ib_cc.caption or t_left.caption,
                            header_row_count_hint=len(payload["effective_header_rows"]),
                        )
                        tbls[i] = merged_cc
                        tbls.pop(j)
                        i -= int(j < i)
                        same_page_chains.append({
                            "root_page": p,
                            "root_table_index": t_left.table_index,
                            "root_snapshot": t_left,
                            "merged_snapshot": merged_cc,
                            "source_pages": [p],
                            "physical_anchors": [
                                (t_left.page, t_left.physical_page_id, t_left.table_index, t_left.bbox),
                                (t_right.page, t_right.physical_page_id, t_right.table_index, t_right.bbox),
                            ],
                            "header_rows": payload["effective_header_rows"],
                            "row_provenance": payload["row_provenance"],
                            "column_map": dec.column_map,
                            "inherited_basis": ib_cc,
                            "decisions": [dec],
                            "removed_duplicate_rows": payload["removed_duplicate_rows"],
                            "post_checks": dec.post_checks,
                        })
                        break
                i += 1

        for idx in range(len(sorted_pages) - 1):
            prev_page, next_page = sorted_pages[idx], sorted_pages[idx + 1]
            prev_tables, next_tables = working_pages.get(prev_page, []), working_pages.get(next_page, [])
            if not prev_tables or not next_tables:
                continue
            prev_snap, next_snap = prev_tables[-1], next_tables[0]
            inherited_chain = active_chains.get(prev_page) if len(prev_tables) == 1 else None

            decision, payload = self._evaluate_pair(
                prev_snap,
                next_snap,
                sections,
                failed_pages=failed_pages,
                inherited_chain=inherited_chain,
                expected_prev_page=prev_page,
                expected_next_page=next_page,
            )
            decisions.append(decision)

            if decision.merged and payload is not None:
                if inherited_chain is not None:
                    chain = inherited_chain
                    chain["source_pages"].append(next_page)
                    chain["physical_anchors"].append(
                        (next_snap.page, next_snap.physical_page_id, next_snap.table_index, next_snap.bbox)
                    )
                    chain["fragments"].append(next_snap)
                    chain["merged_cells"].extend(payload["next_kept_rows"])
                    chain["merged_cell_boxes"].extend(payload["next_kept_boxes"])
                    base_idx = len(chain["row_provenance"])
                    for off, rp in enumerate(payload["next_row_provenance"]):
                        chain["row_provenance"].append(dataclasses.replace(rp, merged_row_index=base_idx + off))
                    chain["column_map"] = decision.column_map
                    chain["inherited_basis"] = decision.inherited_basis
                    chain["decisions"].append(decision)
                    chain["removed_duplicate_rows"].extend(payload["removed_duplicate_rows"])
                    chain["post_checks"] = decision.post_checks
                    active_chains[next_page] = chain
                else:
                    chain = {
                        "root_page": prev_page,
                        "root_table_index": prev_snap.table_index,
                        "root_snapshot": prev_snap,
                        "source_pages": [prev_page, next_page],
                        "physical_anchors": [
                            (prev_snap.page, prev_snap.physical_page_id, prev_snap.table_index, prev_snap.bbox),
                            (next_snap.page, next_snap.physical_page_id, next_snap.table_index, next_snap.bbox),
                        ],
                        "fragments": [prev_snap, next_snap],
                        "header_rows": payload["effective_header_rows"],
                        "eff_cols": payload["eff_cols"],
                        "merged_cells": list(payload["merged_cells"]),
                        "merged_cell_boxes": list(payload["merged_cell_boxes"]),
                        "row_provenance": list(payload["row_provenance"]),
                        "column_map": decision.column_map,
                        "inherited_basis": decision.inherited_basis,
                        "decisions": [decision],
                        "removed_duplicate_rows": list(payload["removed_duplicate_rows"]),
                        "post_checks": decision.post_checks,
                    }
                    active_chains[next_page] = chain
                absorbed_first_pages.add(next_page)

        for cc in same_page_chains:
            if cc["root_page"] not in active_chains and not any(
                c["root_page"] == cc["root_page"] and c["root_table_index"] == cc["root_table_index"]
                for c in active_chains.values()
            ):
                root_snap = cc["root_snapshot"]
                merged_cc = cc["merged_snapshot"]
                stitched_tables.append(
                    StitchedTable(
                        table_id=f"stitch_p{cc['root_page']}_col_t{cc['root_table_index']}",
                        source_pages=tuple(cc["source_pages"]),
                        physical_anchors=tuple(cc["physical_anchors"]),
                        snapshot=merged_cc,
                        row_provenance=tuple(cc["row_provenance"]),
                        column_map=cc["column_map"],
                        inherited_basis=cc["inherited_basis"],
                        header_rows=tuple(cc["header_rows"]),
                        grits=compute_grits(merged_cc.cells, root_snap.cells),
                        duplicate_header_rows_removed=sum(d.duplicate_header_rows_removed for d in cc["decisions"]),
                        removed_duplicate_rows=tuple(cc["removed_duplicate_rows"]),
                        post_checks=cc["post_checks"],
                    )
                )

        seen_roots: set[tuple[int, int]] = set()
        for chain in active_chains.values():
            root_key = (chain["root_page"], chain["root_table_index"])
            if root_key in seen_roots:
                continue
            seen_roots.add(root_key)
            root_snap: TableSnapshot = chain["root_snapshot"]
            merged_cells = tuple(tuple(r) for r in chain["merged_cells"])
            merged_boxes = tuple(tuple(b) for b in chain["merged_cell_boxes"])
            eff_cols: tuple[int, ...] = chain["eff_cols"]
            merged_cols = tuple(root_snap.columns[c] for c in eff_cols if c < len(root_snap.columns))
            ib: InheritedBasis = chain["inherited_basis"]
            merged_snapshot = TableSnapshot(
                page=root_snap.page,
                physical_page_id=root_snap.physical_page_id,
                bbox=root_snap.bbox,
                columns=merged_cols or root_snap.columns,
                cells=merged_cells,
                cell_boxes=merged_boxes,
                page_width=root_snap.page_width,
                page_height=root_snap.page_height,
                text_above=root_snap.text_above,
                section_text=root_snap.section_text,
                table_index=root_snap.table_index,
                caption=ib.caption or root_snap.caption,
                table_label=ib.table_label or root_snap.table_label,
                unit_hint=ib.unit or root_snap.unit_hint,
                extraction_method=root_snap.extraction_method,
                header_row_count_hint=len(chain["header_rows"]),
                spans=root_snap.spans,
                caption_id=root_snap.caption_id,
                row_source_pages=tuple(
                    (rp.source_page, rp.physical_page_id, rp.source_table_index, rp.source_row_index, rp.row_bbox)
                    for rp in chain["row_provenance"]
                ),
                col_source_indices=eff_cols,
            )
            root_override_last[chain["root_page"]] = merged_snapshot
            removed_dup = sum(d.duplicate_header_rows_removed for d in chain["decisions"])
            table_id = f"stitch_p{chain['source_pages'][0]}_to_p{chain['source_pages'][-1]}_t{chain['root_table_index']}"
            stitched_tables.append(
                StitchedTable(
                    table_id=table_id,
                    source_pages=tuple(chain["source_pages"]),
                    physical_anchors=tuple(chain["physical_anchors"]),
                    snapshot=merged_snapshot,
                    row_provenance=tuple(chain["row_provenance"]),
                    column_map=chain["column_map"],
                    inherited_basis=ib,
                    header_rows=tuple(chain["header_rows"]),
                    grits=compute_grits(merged_cells, root_snap.cells),
                    duplicate_header_rows_removed=removed_dup,
                    removed_duplicate_rows=tuple(chain["removed_duplicate_rows"]),
                    post_checks=chain["post_checks"],
                )
            )

        out_pages: dict[int, tuple[TableSnapshot, ...]] = {}
        for page_num in sorted_pages:
            orig = list(working_pages.get(page_num, ()))
            if page_num in absorbed_first_pages and orig:
                orig = orig[1:]
            if page_num in root_override_last and orig:
                orig[-1] = root_override_last[page_num]
            out_pages[page_num] = tuple(orig)

        low_conf = tuple(d for d in decisions if d.confidence == "low")
        rejected = tuple(d for d in decisions if d.confidence == "reject" or (not d.merged and d.confidence == "high"))
        return StitchResult(tuple(decisions), tuple(stitched_tables), out_pages, low_conf, rejected)

    def _evaluate_pair(
        self,
        prev_snap: TableSnapshot,
        next_snap: TableSnapshot,
        sections: SectionIndex,
        *,
        failed_pages: set[int],
        inherited_chain: dict[str, Any] | None,
        expected_prev_page: int,
        expected_next_page: int,
        same_page_cross_column: bool = False,
    ) -> tuple[PairStitchDecision, dict[str, Any] | None]:
        hard_cutoffs: list[str] = []

        if prev_snap.page != expected_prev_page or next_snap.page != expected_next_page:
            hard_cutoffs.append("unverified_skipped_page:page_key_mismatch")
        if not same_page_cross_column and next_snap.page - prev_snap.page != 1:
            hard_cutoffs.append(f"unverified_skipped_page:gap_{prev_snap.page}_to_{next_snap.page}")
        if prev_snap.page in failed_pages or next_snap.page in failed_pages:
            hard_cutoffs.append("unverified_skipped_page:failed_page")
        if not prev_snap.physical_page_id or not next_snap.physical_page_id:
            hard_cutoffs.append("unverified_skipped_page:missing_physical_page_id")
        elif not same_page_cross_column and prev_snap.physical_page_id == next_snap.physical_page_id:
            hard_cutoffs.append("unverified_skipped_page:duplicate_physical_page_id")

        prev_eff = _effective_column_indices(prev_snap)
        next_eff = _effective_column_indices(next_snap)
        prev_eff_set, next_eff_set = set(prev_eff), set(next_eff)
        if any(c not in prev_eff_set and clean_cell(val) for row in prev_snap.cells for c, val in enumerate(row)) or any(
            c not in next_eff_set and clean_cell(val) for row in next_snap.cells for c, val in enumerate(row)
        ):
            hard_cutoffs.append("irreversible_column_mapping:unmapped_nonempty_cells")

        n_prev, n_next = len(prev_eff), len(next_eff)
        dims_valid = (
            prev_snap.page_width > 0 and prev_snap.page_height > 0
            and next_snap.page_width > 0 and next_snap.page_height > 0
        )
        if not dims_valid:
            hard_cutoffs.append("unverifiable_page_dimensions")
            prev_bottom_norm, next_top_norm = 0.0, 1.0
        else:
            prev_bottom_norm = prev_snap.bbox[3] / prev_snap.page_height
            next_top_norm = next_snap.bbox[1] / next_snap.page_height

        # F1 & F2: Page edge geometry
        f1_pass = dims_valid and prev_bottom_norm >= PREV_BOTTOM_Y_MIN
        f1 = FeatureScore("prev_bottom_near_end", f1_pass, 1 if f1_pass else 0, prev_bottom_norm if dims_valid else None, PREV_BOTTOM_Y_MIN, f"prev_bottom_y={prev_bottom_norm:.4f}")
        f2_pass = dims_valid and next_top_norm <= NEXT_TOP_Y_MAX
        f2 = FeatureScore("next_top_near_start", f2_pass, 1 if f2_pass else 0, next_top_norm if dims_valid else None, NEXT_TOP_Y_MAX, f"next_top_y={next_top_norm:.4f}")

        # F4: Grid column bijection
        f4_pass = n_prev == n_next and n_prev >= 1
        if not f4_pass:
            hard_cutoffs.append(f"irreversible_column_mapping:col_count_{n_prev}_vs_{n_next}")
        f4 = FeatureScore("grid_structure", f4_pass, 1 if f4_pass else 0, float(n_prev) if f4_pass else 0.0, 1.0, f"effective_cols prev={n_prev} next={n_next}")

        # F3: Column x alignment (for cross-column same-page continuations, compare column-local normalized intervals)
        col_ious: list[float] = []
        order_monotone = True
        col_geom_valid = True
        if f4_pass and dims_valid:
            p_ivs = [_column_interval_norm(prev_snap, c) for c in prev_eff]
            n_ivs = [_column_interval_norm(next_snap, c) for c in next_eff]
            if any(iv is None for iv in p_ivs) or any(iv is None for iv in n_ivs):
                col_geom_valid = False
                hard_cutoffs.append("irreversible_column_mapping:missing_column_geometry")
                min_align = 0.0
                min_iou = 0.0
            else:
                p_list = [iv for iv in p_ivs if iv is not None]
                n_list = [iv for iv in n_ivs if iv is not None]
                if same_page_cross_column:
                    # Normalize each fragment's columns relative to its own table bbox width
                    pw_t = max(1e-6, (prev_snap.bbox[2] - prev_snap.bbox[0]) / prev_snap.page_width)
                    nw_t = max(1e-6, (next_snap.bbox[2] - next_snap.bbox[0]) / next_snap.page_width)
                    px0_t = prev_snap.bbox[0] / prev_snap.page_width
                    nx0_t = next_snap.bbox[0] / next_snap.page_width
                    p_list = [((iv[0] - px0_t) / pw_t, (iv[1] - px0_t) / pw_t) for iv in p_list]
                    n_list = [((iv[0] - nx0_t) / nw_t, (iv[1] - nx0_t) / nw_t) for iv in n_list]
                pc = [(iv[0] + iv[1]) / 2.0 for iv in p_list]
                nc = [(iv[0] + iv[1]) / 2.0 for iv in n_list]
                if any(pc[i] >= pc[i + 1] for i in range(len(pc) - 1)) or any(nc[i] >= nc[i + 1] for i in range(len(nc) - 1)):
                    order_monotone = False
                    hard_cutoffs.append("irreversible_column_mapping:non_monotone_column_order")
                for piv, niv in zip(p_list, n_list, strict=True):
                    col_ious.append(interval_iou(piv, niv))
                min_iou = min(col_ious) if col_ious else 0.0
                min_align = min(
                    1.0 if (iou >= COLUMN_X_IOU_MIN or interval_containment(piv, niv) >= COLUMN_X_CONTAINMENT_MIN) else iou
                    for iou, piv, niv in zip(col_ious, p_list, n_list, strict=True)
                )
        else:
            col_geom_valid = False
            min_iou = 0.0
            min_align = 0.0

        f3_pass = dims_valid and f4_pass and col_geom_valid and order_monotone and min_align >= COLUMN_X_IOU_MIN
        f3 = FeatureScore("column_x_alignment", f3_pass, 1 if f3_pass else 0, min_iou, COLUMN_X_IOU_MIN, f"min_x_iou={min_iou:.4f}")

        # Headers & Contexts
        prev_headers_raw, prev_data_rows, prev_data_indices = _extract_header_and_data_rows(prev_snap, prev_eff)
        next_headers_raw, next_data_rows, next_data_indices = _extract_header_and_data_rows(next_snap, next_eff)

        prev_had_own_header = bool(prev_headers_raw)
        effective_prev_headers = prev_headers_raw
        if not effective_prev_headers and inherited_chain is not None and len(inherited_chain["eff_cols"]) == n_prev:
            effective_prev_headers = tuple(inherited_chain["header_rows"])

        prev_col_headers = _collapse_header_columns(effective_prev_headers, n_prev)
        next_col_headers = _collapse_header_columns(next_headers_raw, n_next)

        prev_ctx = _extract_table_context(prev_snap, sections)
        next_ctx = _extract_table_context(next_snap, sections)
        root_basis: InheritedBasis | None = inherited_chain["inherited_basis"] if inherited_chain else None

        # Hard cutoff: intervening prose text separating tables
        if prev_snap.body_text_below:
            hard_cutoffs.append("intervening_prose_below_prev_table")
        if next_snap.body_text_above:
            hard_cutoffs.append("intervening_prose_above_next_table")

        # Hard cutoff: distinct table number / new explicit caption without continuation match
        prev_lbl = prev_ctx["table_label"] or (root_basis.table_label if root_basis else None)
        next_lbl = next_ctx["table_label"]
        if next_lbl and prev_lbl and next_lbl != prev_lbl:
            hard_cutoffs.append(f"new_note_or_table:label_{prev_lbl}_vs_{next_lbl}")
        elif next_lbl and not prev_lbl and not next_ctx["has_continuation_marker"]:
            hard_cutoffs.append(f"new_note_or_table:novel_label_{next_lbl}")
        elif next_ctx["stripped_caption"] and not next_ctx["has_continuation_marker"]:
            prev_stripped = prev_ctx["stripped_caption"] or normalize_text(_CONTINUATION_MARKER_RE.sub("", root_basis.caption or "")) if root_basis else prev_ctx["stripped_caption"]
            if not prev_stripped or next_ctx["stripped_caption"] != prev_stripped:
                hard_cutoffs.append("new_note_or_table:novel_caption")

        # Hard cutoff: new section heading starting on next_page above next_snap
        next_above_norm = normalize_text(next_snap.section_text or next_snap.text_above or "")
        for entry in next_ctx["page_entries"]:
            if entry.start_page == next_snap.page and entry.source == "heading_font_cluster":
                if next_above_norm and normalize_text(entry.title) in next_above_norm:
                    hard_cutoffs.append(f"new_note_or_table:section_{normalize_text(entry.title)[:24]}")
                    break

        # Hard cutoff: table-level or column-level unit conflict
        prev_unit = prev_ctx["unit_hint"] or (root_basis.unit if root_basis else None)
        next_unit = next_ctx["unit_hint"]
        if prev_unit and next_unit and normalize_text(prev_unit) != normalize_text(next_unit):
            hard_cutoffs.append(f"period_or_unit_conflict:{prev_unit}_vs_{next_unit}")

        prev_col_units = tuple(_header_unit_token(h) for h in prev_col_headers)
        next_col_units = tuple(_header_unit_token(h) for h in next_col_headers)
        if f4_pass and effective_prev_headers and next_headers_raw:
            for i in range(n_prev):
                pu, nu = prev_col_units[i], next_col_units[i]
                if pu and nu and pu != nu:
                    hard_cutoffs.append(f"period_or_unit_conflict:col{i}_{pu}_vs_{nu}")
                ph, nh = normalize_text(prev_col_headers[i]), normalize_text(next_col_headers[i])
                if ph and nh and ph != nh and _cell_text_similarity(ph, nh) < 0.45:
                    hard_cutoffs.append(f"key_column_semantic_conflict:col{i}_{ph[:16]}_vs_{nh[:16]}")

        # F5: Header semantics (repeated headers match OR valid continuation without repeated header)
        has_prev_h, has_next_h = bool(effective_prev_headers), bool(next_headers_raw)
        no_col_conflict = not any(
            c.startswith(("key_column_semantic_conflict", "period_or_unit_conflict")) for c in hard_cutoffs
        )
        no_table_break = not any(
            c.startswith(("new_note_or_table", "intervening_prose")) for c in hard_cutoffs
        )
        same_section = any(e.start_page <= prev_snap.page and e.end_page >= next_snap.page for e in prev_ctx["page_entries"]) or not prev_ctx["page_entries"]

        if f4_pass and has_prev_h and has_next_h:
            # Support full header match or leaf-row match when multi-row header only repeats last row
            p_set = {normalize_text(h) for h in prev_col_headers if normalize_text(h)}
            n_set = {normalize_text(h) for h in next_col_headers if normalize_text(h)}
            leaf_p = {normalize_text(c) for c in effective_prev_headers[-1] if normalize_text(c)}
            leaf_n = {normalize_text(c) for c in next_headers_raw[-1] if normalize_text(c)}
            jacc_full = (len(p_set & n_set) / len(p_set | n_set)) if (p_set | n_set) else 0.0
            jacc_leaf = (len(leaf_p & leaf_n) / len(leaf_p | leaf_n)) if (leaf_p | leaf_n) else 0.0
            header_jacc = max(jacc_full, jacc_leaf)
            f5_pass = header_jacc >= HEADER_JACCARD_MIN and no_col_conflict
            f5_detail = f"header_jaccard={header_jacc:.4f}"
        elif f4_pass and has_prev_h and not has_next_h:
            has_anchor = bool(prev_lbl or prev_ctx["caption"] or any(normalize_text(h) for h in prev_col_headers))
            f5_pass = has_anchor and no_table_break and (next_ctx["has_continuation_marker"] or same_section)
            header_jacc = 1.0 if f5_pass else 0.0
            f5_detail = "inherited_header_headerless_continuation" if f5_pass else "missing_continuation_anchor"
        else:
            f5_pass = False
            header_jacc = 0.0
            f5_detail = "no_inheritable_header"
        f5 = FeatureScore("header_semantics", f5_pass, 1 if f5_pass else 0, header_jacc, HEADER_JACCARD_MIN, f5_detail)

        # F6: Column basis signature (data types & units) + key-column dtype compatibility
        prev_dtypes = _infer_column_data_types(prev_data_rows, n_prev)
        next_dtypes = _infer_column_data_types(next_data_rows, n_next)
        if f4_pass and n_prev > 0 and prev_dtypes[0] != "empty" and next_dtypes[0] != "empty":
            if not _compatible_col_types(prev_dtypes[0], next_dtypes[0]):
                hard_cutoffs.append(f"key_column_semantic_mismatch:{prev_dtypes[0]}_vs_{next_dtypes[0]}")
                no_col_conflict = False
        col_sig_rate = 0.0
        if f4_pass and n_prev > 0:
            can_inherit = (not has_next_h) and f5_pass
            matched = 0
            for i in range(n_prev):
                dt_ok = _compatible_col_types(prev_dtypes[i], next_dtypes[i])
                if prev_dtypes[i] != "empty" and next_dtypes[i] != "empty":
                    dt_ok = _compatible_col_types(prev_dtypes[i], next_dtypes[i])
                unit_ok = (prev_col_units[i] == next_col_units[i]) or can_inherit or (prev_col_units[i] is None and next_col_units[i] is None)
                if dt_ok and unit_ok:
                    matched += 1
            col_sig_rate = matched / n_prev
        f6_pass = f4_pass and no_col_conflict and col_sig_rate >= COLUMN_SIGNATURE_MATCH_MIN
        f6 = FeatureScore("column_basis_signature", f6_pass, 1 if f6_pass else 0, col_sig_rate, COLUMN_SIGNATURE_MATCH_MIN, f"col_sig_rate={col_sig_rate:.4f}")

        # F7: Section & logical table provenance
        has_logical_anchor = bool(
            prev_lbl or prev_ctx["caption"] or prev_ctx["section_entry"] is not None
            or (inherited_chain is not None)
        )
        f7_pass = has_logical_anchor and (same_section or next_ctx["has_continuation_marker"]) and no_table_break
        f7 = FeatureScore("section_provenance", f7_pass, 1 if f7_pass else 0, 1.0 if f7_pass else 0.0, 1.0, f"same_section={same_section}, anchor={has_logical_anchor}")

        # F8: Continuation row evidence (explicit marker OR first 3 non-empty data rows match prev types)
        row_match_rate: float | None = None
        if next_ctx["has_continuation_marker"] and no_table_break:
            f8_pass = True
            row_match_rate = 1.0
            f8_detail = "explicit_continuation_marker"
        elif f4_pass and prev_data_rows and next_data_rows:
            sample_next = [r for r in next_data_rows if any(_cell_data_type(c) != "empty" for c in r)][:3]
            if not sample_next:
                f8_pass, row_match_rate, f8_detail = False, 0.0, "no_nonempty_continuation_rows"
            else:
                prev_type_sets = [set() for _ in range(n_prev)]
                for row in prev_data_rows[-8:]:
                    for c in range(n_prev):
                        dt = _cell_data_type(row[c])
                        if dt != "empty":
                            prev_type_sets[c].add(dt)
                matches, total_cells = 0, 0
                for row in sample_next:
                    for c in range(n_prev):
                        dt = _cell_data_type(row[c])
                        if dt == "empty":
                            continue
                        total_cells += 1
                        if any(_compatible_col_types(dt, pt) for pt in prev_type_sets[c]):
                            matches += 1
                row_match_rate = (matches / total_cells) if total_cells > 0 else 0.0
                f8_pass = total_cells > 0 and row_match_rate >= CONTINUATION_ROW_MATCH_MIN
                f8_detail = f"nonempty_row_type_match={row_match_rate:.4f}"
        else:
            f8_pass, row_match_rate, f8_detail = False, 0.0, "no_continuation_evidence"
        f8 = FeatureScore("continuation_row_evidence", f8_pass, 1 if f8_pass else 0, row_match_rate, CONTINUATION_ROW_MATCH_MIN, f8_detail)

        feature_scores = (f1, f2, f3, f4, f5, f6, f7, f8)
        total_score = sum(f.score for f in feature_scores)
        unique_cutoffs = tuple(dict.fromkeys(hard_cutoffs))

        if unique_cutoffs:
            confidence: Literal["high", "low", "reject"] = "reject"
        elif total_score == HIGH_CONFIDENCE_SCORE:
            confidence = "high"
        elif total_score >= LOW_CONFIDENCE_MIN_SCORE:
            confidence = "low"
        else:
            confidence = "reject"

        col_map: tuple[ColumnMapping, ...] = ()
        if f4_pass:
            col_map = tuple(
                ColumnMapping(
                    prev_col_index=prev_eff[i],
                    next_col_index=next_eff[i],
                    prev_header=prev_col_headers[i],
                    next_header=next_col_headers[i] if has_next_h else prev_col_headers[i],
                    data_type=prev_dtypes[i] if prev_dtypes[i] != "empty" else next_dtypes[i],
                    unit=prev_col_units[i] or next_col_units[i] or prev_unit,
                    x_iou=col_ious[i] if i < len(col_ious) else 0.0,
                )
                for i in range(n_prev)
            )

        inherited_basis = self._build_inherited_basis(
            prev_snap, next_snap, prev_ctx, next_ctx,
            root_basis=root_basis, prev_had_own_header=prev_had_own_header,
        )

        post_checks: tuple[PostCheckResult, ...] = ()
        post_checks_passed = False
        merged = False
        dup_removed = 0
        payload: dict[str, Any] | None = None
        grits: GriTSScore | None = None

        if confidence == "high" and not unique_cutoffs:
            post_checks, post_checks_passed, dup_removed, payload = self._run_post_checks(
                prev_snap=prev_snap,
                next_snap=next_snap,
                prev_eff=prev_eff,
                next_eff=next_eff,
                effective_prev_headers=effective_prev_headers,
                next_headers_raw=next_headers_raw,
                next_data_rows=next_data_rows,
                next_data_indices=next_data_indices,
                column_map=col_map,
                inherited_basis=inherited_basis,
                next_ctx=next_ctx,
            )
            if post_checks_passed:
                merged = True
                grits = compute_grits(payload["merged_cells"], prev_snap.cells)

        decision = PairStitchDecision(
            prev_page=prev_snap.page,
            next_page=next_snap.page,
            prev_table_index=prev_snap.table_index,
            next_table_index=next_snap.table_index,
            prev_physical_page_id=prev_snap.physical_page_id,
            next_physical_page_id=next_snap.physical_page_id,
            prev_bbox=prev_snap.bbox,
            next_bbox=next_snap.bbox,
            feature_scores=feature_scores,
            total_score=total_score,
            confidence=confidence,
            hard_cutoffs=unique_cutoffs,
            post_checks=post_checks,
            post_checks_passed=post_checks_passed,
            merged=merged,
            duplicate_header_rows_removed=dup_removed,
            column_map=col_map,
            inherited_basis=inherited_basis,
            grits=grits,
        )
        return decision, payload if merged else None

    @staticmethod
    def _build_inherited_basis(
        prev_snap: TableSnapshot,
        next_snap: TableSnapshot,
        prev_ctx: dict[str, Any],
        next_ctx: dict[str, Any],
        *,
        root_basis: InheritedBasis | None,
        prev_had_own_header: bool,
    ) -> InheritedBasis:
        root_snippets = dict(root_basis.evidence_snippets) if root_basis else {}
        snippets: list[tuple[str, str]] = []

        if root_basis and root_basis.caption:
            caption, cap_page = root_basis.caption, root_basis.caption_source_page
            snippets.append(("caption", root_snippets.get("caption", caption)))
        elif prev_ctx["caption"]:
            caption, cap_page = prev_ctx["caption"], prev_snap.page
            snippets.append(("caption", caption))
        elif next_ctx["caption"]:
            caption, cap_page = next_ctx["caption"], next_snap.page
            snippets.append(("caption", caption))
        else:
            caption, cap_page = None, None

        if root_basis and root_basis.table_label:
            tbl_lbl, lbl_page = root_basis.table_label, root_basis.table_label_source_page
            snippets.append(("table_label", root_snippets.get("table_label", tbl_lbl)))
        elif prev_ctx["table_label"]:
            tbl_lbl, lbl_page = prev_ctx["table_label"], prev_snap.page
            snippets.append(("table_label", tbl_lbl))
        else:
            tbl_lbl, lbl_page = None, None

        sec_entry: SectionEntry | None = prev_ctx["section_entry"]
        if root_basis and root_basis.section_title:
            sec_title, sec_page = root_basis.section_title, root_basis.section_source_page
            snippets.append(("section", root_snippets.get("section", sec_title)))
        elif sec_entry is not None:
            sec_title, sec_page = sec_entry.title, sec_entry.start_page
            snippets.append(("section", sec_entry.anchor_text or sec_entry.title))
        else:
            sec_title, sec_page = None, None

        if root_basis and root_basis.unit:
            unit, unit_page = root_basis.unit, root_basis.unit_source_page
            snippets.append(("unit", root_snippets.get("unit", unit)))
        elif prev_ctx["unit_hint"]:
            unit, unit_page = prev_ctx["unit_hint"], prev_snap.page
            snippets.append(("unit", prev_ctx["unit_hint"]))
        else:
            unit, unit_page = None, None

        hdr_page = root_basis.header_source_page if (root_basis and root_basis.header_source_page) else (prev_snap.page if prev_had_own_header else None)
        return InheritedBasis(
            caption=caption,
            caption_source_page=cap_page,
            table_label=tbl_lbl,
            table_label_source_page=lbl_page,
            section_title=sec_title,
            section_source_page=sec_page,
            unit=unit,
            unit_source_page=unit_page,
            header_source_page=hdr_page,
            evidence_snippets=tuple(snippets),
        )

    @staticmethod
    def _run_post_checks(
        *,
        prev_snap: TableSnapshot,
        next_snap: TableSnapshot,
        prev_eff: tuple[int, ...],
        next_eff: tuple[int, ...],
        effective_prev_headers: tuple[tuple[str, ...], ...],
        next_headers_raw: tuple[tuple[str, ...], ...],
        next_data_rows: tuple[tuple[str, ...], ...],
        next_data_indices: tuple[int, ...],
        column_map: tuple[ColumnMapping, ...],
        inherited_basis: InheritedBasis,
        next_ctx: dict[str, Any],
    ) -> tuple[tuple[PostCheckResult, ...], bool, int, dict[str, Any]]:
        # PC2: Provable duplicate header removal only (exact full match OR exact trailing leaf header row match)
        dup_removed = 0
        removed_duplicate_rows: list[dict[str, Any]] = []
        if next_headers_raw:
            raw_next_hdr = next_snap.cells[: len(next_headers_raw)]
            has_data_nums = bool(_extract_numeric_multiset(
                tuple(tuple(clean_cell(c) for c in r) for r in raw_next_hdr)
            ))
            full_match = (
                len(next_headers_raw) == len(effective_prev_headers)
                and all(
                    all(normalize_text(p) == normalize_text(n) for p, n in zip(pr, nr, strict=True))
                    for pr, nr in zip(effective_prev_headers, next_headers_raw, strict=True)
                )
            )
            leaf_match = (
                len(next_headers_raw) == 1
                and len(effective_prev_headers) >= 1
                and all(normalize_text(p) == normalize_text(n) for p, n in zip(effective_prev_headers[-1], next_headers_raw[0], strict=True))
            )
            if (full_match or leaf_match) and not has_data_nums:
                dup_removed = len(next_headers_raw)
                for r_off in range(dup_removed):
                    rb = _row_bbox_from_snapshot(next_snap, r_off)
                    removed_duplicate_rows.append({
                        "source_page": next_snap.page,
                        "physical_page_id": next_snap.physical_page_id,
                        "source_row_index": r_off,
                        "matched_header_row_index": (len(effective_prev_headers) - 1) if leaf_match else r_off,
                        "cells": [clean_cell(c) for c in next_headers_raw[r_off]],
                        "source_bbox": [round(v, 2) for v in rb] if rb else None,
                    })
                next_kept_rows = list(next_data_rows)
                next_kept_indices = list(next_data_indices)
                pc2 = PostCheckResult("provable_duplicate_header_removal_only", True, f"removed {dup_removed} duplicate header row(s)")
            else:
                next_kept_rows = list(next_data_rows)
                next_kept_indices = list(next_data_indices)
                pc2 = PostCheckResult("provable_duplicate_header_removal_only", False, "next_header_not_provably_identical")
        else:
            next_kept_rows = list(next_data_rows)
            next_kept_indices = list(next_data_indices)
            pc2 = PostCheckResult("provable_duplicate_header_removal_only", True, "0_rows_removed")

        prev_projected = [tuple(clean_cell(row[c] if c < len(row) else "") for c in prev_eff) for row in prev_snap.cells]
        prev_boxes = [
            tuple(
                prev_snap.cell_boxes[r][c] if r < len(prev_snap.cell_boxes) and c < len(prev_snap.cell_boxes[r]) else None
                for c in prev_eff
            )
            for r in range(len(prev_snap.cells))
        ]
        next_kept_boxes = [
            tuple(
                next_snap.cell_boxes[sr][c] if sr < len(next_snap.cell_boxes) and c < len(next_snap.cell_boxes[sr]) else None
                for c in next_eff
            )
            for sr in next_kept_indices
        ]
        merged_cells = prev_projected + next_kept_rows
        merged_boxes = prev_boxes + next_kept_boxes

        # PC1: Row & numeric value conservation
        expected_rows = len(prev_snap.cells) + len(next_snap.cells) - dup_removed
        expected_raw = [tuple(clean_cell(c) for c in r) for r in prev_snap.cells] + [
            tuple(clean_cell(c) for c in next_snap.cells[sr]) for sr in next_kept_indices
        ]
        exp_nums = _extract_numeric_multiset(expected_raw)
        act_nums = _extract_numeric_multiset(merged_cells)
        per_row_ok = len(merged_cells) == expected_rows == len(expected_raw) and all(
            _extract_numeric_multiset((rr,)) == _extract_numeric_multiset((mr,))
            and Counter(normalize_text(c) for c in rr if clean_cell(c))
            == Counter(normalize_text(c) for c in mr if clean_cell(c))
            for rr, mr in zip(expected_raw, merged_cells, strict=True)
        )
        pc1 = PostCheckResult(
            "row_and_value_conservation",
            per_row_ok and exp_nums == act_nums,
            f"rows={len(merged_cells)}/{expected_rows}, numeric_tokens={sum(act_nums.values())}/{sum(exp_nums.values())}",
        )

        # PC3: Ordered bijective column map
        p_idx = [cm.prev_col_index for cm in column_map]
        n_idx = [cm.next_col_index for cm in column_map]
        bijective = (
            len(column_map) == len(prev_eff) == len(next_eff)
            and p_idx == list(prev_eff)
            and n_idx == list(next_eff)
        )
        pc3 = PostCheckResult("ordered_semantic_key_col_map", bijective, f"cols={len(column_map)}, bijective={bijective}")

        # PC4: Physical page & per-row bbox provenance
        row_prov: list[RowProvenance] = []
        next_row_prov: list[RowProvenance] = []
        missing_bbox = False
        out_of_bounds = False

        for r_idx in range(len(prev_snap.cells)):
            rb = _row_bbox_from_snapshot(prev_snap, r_idx)
            if rb is None:
                missing_bbox = True
                continue
            if not _bbox_within_page(rb, prev_snap.page_width, prev_snap.page_height):
                out_of_bounds = True
            row_prov.append(RowProvenance(len(row_prov), prev_snap.page, prev_snap.physical_page_id, prev_snap.table_index, r_idx, rb, prev_boxes[r_idx]))

        for k_idx, sr in enumerate(next_kept_indices):
            rb = _row_bbox_from_snapshot(next_snap, sr)
            if rb is None:
                missing_bbox = True
                continue
            if not _bbox_within_page(rb, next_snap.page_width, next_snap.page_height):
                out_of_bounds = True
            rp = RowProvenance(len(row_prov), next_snap.page, next_snap.physical_page_id, next_snap.table_index, sr, rb, next_kept_boxes[k_idx])
            row_prov.append(rp)
            next_row_prov.append(rp)

        pc4_ok = not missing_bbox and not out_of_bounds and len(row_prov) == len(merged_cells)
        pc4 = PostCheckResult("physical_page_and_bbox_provenance", pc4_ok, f"traced_rows={len(row_prov)}/{len(merged_cells)}, missing_bbox={missing_bbox}")

        # PC5: Evidenced caption / section / unit / header provenance inheritance
        snip_map = {k: v for k, v in inherited_basis.evidence_snippets if v and str(v).strip()}
        anchors_ok = (
            (inherited_basis.caption is None or (inherited_basis.caption_source_page is not None and "caption" in snip_map))
            and (inherited_basis.section_title is None or (inherited_basis.section_source_page is not None and "section" in snip_map))
            and (inherited_basis.unit is None or (inherited_basis.unit_source_page is not None and "unit" in snip_map))
        )
        has_provenance = any(
            x is not None for x in (inherited_basis.caption, inherited_basis.section_title, inherited_basis.header_source_page)
        )
        no_unit_conflict = (
            next_ctx["unit_hint"] is None
            or inherited_basis.unit is None
            or normalize_text(next_ctx["unit_hint"]) == normalize_text(inherited_basis.unit)
        )
        html_rt_ok = _verify_html_table_roundtrip(
            _table_to_html(effective_prev_headers, merged_cells[len(effective_prev_headers):]),
            merged_cells,
        )
        pc5 = PostCheckResult(
            "evidenced_caption_and_unit_inheritance",
            anchors_ok and has_provenance and no_unit_conflict and html_rt_ok,
            f"caption@{inherited_basis.caption_source_page}, section@{inherited_basis.section_source_page}, unit@{inherited_basis.unit_source_page}, html_rt={html_rt_ok}",
        )

        post_checks = (pc1, pc2, pc3, pc4, pc5)
        return post_checks, all(pc.passed for pc in post_checks), dup_removed, {
            "effective_header_rows": effective_prev_headers,
            "eff_cols": prev_eff,
            "merged_cells": merged_cells,
            "merged_cell_boxes": merged_boxes,
            "next_kept_rows": next_kept_rows,
            "next_kept_boxes": next_kept_boxes,
            "row_provenance": row_prov,
            "next_row_provenance": next_row_prov,
            "removed_duplicate_rows": removed_duplicate_rows,
        }


def key_column_alignment_matches(
    decision: PairStitchDecision,
    expected_key_cols: Sequence[str],
) -> bool:
    """Verify expected key column headers appear in exact order on BOTH prev_header and next_header."""
    if not expected_key_cols or not decision.column_map:
        return False
    prev_headers = [normalize_text(cm.prev_header) for cm in decision.column_map]
    next_headers = [normalize_text(cm.next_header) for cm in decision.column_map]
    expected_norm = [normalize_text(h) for h in expected_key_cols if normalize_text(h)]
    if not expected_norm:
        return False
    cursor = 0
    for exp in expected_norm:
        found = False
        while cursor < len(prev_headers):
            p_h = prev_headers[cursor]
            n_h = next_headers[cursor]
            prev_match = bool(p_h and (exp in p_h or p_h in exp))
            next_match = bool(n_h and (exp in n_h or n_h in exp))
            if prev_match and next_match:
                found = True
                cursor += 1
                break
            cursor += 1
        if not found:
            return False
    return True


# ---------------------------------------------------------------------------
# Module 7: Selective OCR Protocol (Budgeted, Isolated, Crop-Capable)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OcrBox:
    text: str
    bbox: BBox
    confidence: float = 0.0
    score_kind: str = "RAW_ENGINE_SPECIFIC"

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "bbox": [round(v, 2) for v in self.bbox],
            "confidence": round(self.confidence, 4),
            "score_kind": self.score_kind,
        }


@dataclass(frozen=True)
class OcrPage:
    page: int
    text: str
    boxes: tuple[OcrBox, ...] = ()
    confidence: float = 0.0
    det_score: float | None = None
    rec_score: float | None = None
    score_kind: str = "RAW_ENGINE_SPECIFIC"
    calibrated_score: float | None = None
    dpi: int = 200
    error: str | None = None
    failure_reason: str | None = None
    engine_name: str = "unavailable"
    physical_page_id: str | None = None
    region_bbox: BBox | None = None
    elapsed_ms: float = 0.0
    promoted_to_verified: bool = False
    adapter_invoked: bool = False

    def __post_init__(self) -> None:
        if self.promoted_to_verified is not False:
            raise ValueError("OCR output must remain isolated (promoted_to_verified must be False)")
        if self.error and self.failure_reason is None:
            object.__setattr__(self, "failure_reason", self.error)
        elif self.failure_reason and self.error is None:
            object.__setattr__(self, "error", self.failure_reason)

    @property
    def ok(self) -> bool:
        return self.failure_reason is None and self.error is None

    def to_dict(self) -> dict[str, Any]:
        return {
            "page": self.page,
            "physical_page_id": self.physical_page_id or f"pdf-page-{self.page:06d}",
            "region_bbox": [round(v, 2) for v in self.region_bbox] if self.region_bbox else None,
            "text": self.text,
            "boxes": [b.to_dict() for b in self.boxes],
            "confidence": round(self.confidence, 4),
            "det_score": round(self.det_score, 4) if self.det_score is not None else None,
            "rec_score": round(self.rec_score, 4) if self.rec_score is not None else None,
            "score_kind": self.score_kind,
            "calibrated_score": self.calibrated_score,
            "dpi": self.dpi,
            "failure_reason": self.failure_reason,
            "engine_name": self.engine_name,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "promoted_to_verified": False,
        }


class OcrEngine(Protocol):
    name: str
    def is_available(self) -> bool: ...
    def recognize(self, path: Path, page: int, *, timeout_seconds: float, region_bbox: BBox | None = None) -> OcrPage: ...


class UnavailableOcrEngine:
    name: str = "unavailable"

    def is_available(self) -> bool:
        return False

    def recognize(self, path: Path, page: int, *, timeout_seconds: float, region_bbox: BBox | None = None) -> OcrPage:
        return OcrPage(
            page=page, text="", failure_reason="ocr_engine_unavailable",
            engine_name=self.name, physical_page_id=f"page:{page}", region_bbox=region_bbox,
        )


class PdfRenderSession:
    """Thread-safe context manager caching a single pypdfium2 PdfDocument across multi-region OCR crops."""

    def __init__(self, path: Path, pdf_doc: Any) -> None:
        self.path = path
        self._doc: Any = pdf_doc
        self._lock = threading.RLock()
        self._closed = False

    @classmethod
    def open(cls, path: Path, password: str = "") -> PdfRenderSession:
        import pypdfium2 as pdfium  # type: ignore[import-not-found]
        return cls(path, pdfium.PdfDocument(str(path), password=password or None))

    def __enter__(self) -> PdfRenderSession:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            doc = self._doc
            self._doc = None
            if doc is not None:
                doc.close()

    def render_region(self, page: int, *, dpi: int, region_bbox: BBox | None = None) -> Any:
        with self._lock:
            if self._closed or self._doc is None:
                raise RuntimeError(f"PdfRenderSession for {self.path} is closed")
            if page < 1 or page > len(self._doc):
                raise IndexError(f"page_out_of_range:{page}")
            pdf_page = self._doc[page - 1]
            pw, ph = pdf_page.get_size()
            scale = dpi / 72.0
            pil_img = pdf_page.render(scale=scale).to_pil()
            if region_bbox is not None and pw > 0 and ph > 0:
                iw, ih = pil_img.size
                x0, y0, x1, y1 = region_bbox
                crop_box = (
                    max(0, int((x0 / pw) * iw)),
                    max(0, int((y0 / ph) * ih)),
                    min(iw, int((x1 / pw) * iw)),
                    min(ih, int((y1 / ph) * ih)),
                )
                if crop_box[2] > crop_box[0] and crop_box[3] > crop_box[1]:
                    pil_img = pil_img.crop(crop_box)
            return pil_img


def _render_pdf_region_pil(
    path: Path,
    page: int,
    *,
    dpi: int,
    region_bbox: BBox | None = None,
    render_session: PdfRenderSession | None = None,
) -> Any:
    if render_session is not None:
        return render_session.render_region(page, dpi=dpi, region_bbox=region_bbox)
    with PdfRenderSession.open(path) as sess:
        return sess.render_region(page, dpi=dpi, region_bbox=region_bbox)


def _map_ocr_px_bbox_to_page(
    u0: float,
    v0: float,
    u1: float,
    v1: float,
    *,
    dpi: int,
    region_bbox: BBox | None,
) -> BBox:
    """Back-map OCR pixel coordinates into PDF_TOP_LEFT_POINTS page coordinates."""
    scale = 72.0 / max(72, dpi)
    ox = region_bbox[0] if region_bbox is not None else 0.0
    oy = region_bbox[1] if region_bbox is not None else 0.0
    return (ox + u0 * scale, oy + v0 * scale, ox + u1 * scale, oy + v1 * scale)


class TesseractOcrEngine:
    name: str = "tesseract_cli"
    _supports_render_session: bool = True

    def __init__(self, binary_path: str | Path | None = None, *, lang: str = "chi_sim+eng", dpi: int = 200) -> None:
        self._binary = str(binary_path) if binary_path is not None else shutil.which("tesseract")
        self._lang = lang
        self._languages_checked = False
        self._dpi = dpi

    def is_available(self) -> bool:
        return bool(self._binary and Path(self._binary).is_file()) and bool(importlib.util.find_spec("pypdfium2"))

    def recognize(
        self,
        path: Path,
        page: int,
        *,
        timeout_seconds: float,
        region_bbox: BBox | None = None,
        render_session: PdfRenderSession | None = None,
    ) -> OcrPage:
        started = time.perf_counter()
        if not self.is_available() or not self._binary:
            return OcrPage(page=page, text="", failure_reason="ocr_engine_unavailable", engine_name=self.name, region_bbox=region_bbox)
        try:
            pil_img = _render_pdf_region_pil(path, page, dpi=self._dpi, region_bbox=region_bbox, render_session=render_session)
        except Exception as exc:
            return OcrPage(page=page, text="", failure_reason=f"ocr_render_failed:{type(exc).__name__}", engine_name=self.name, region_bbox=region_bbox)

        if not self._languages_checked:
            try:
                langs = subprocess.run([self._binary, "--list-langs"], capture_output=True, text=True,
                                       encoding="utf-8", errors="replace", timeout=min(2., timeout_seconds))
                available = set(langs.stdout.splitlines())
                if langs.returncode == 0:
                    self._lang = "+".join(l for l in self._lang.split("+") if l in available)
                self._languages_checked = True
            except (OSError, subprocess.TimeoutExpired):
                pass
        if not self._lang:
            return OcrPage(page=page, text="", failure_reason="ocr_languages_missing",
                           engine_name=self.name, region_bbox=region_bbox)
        with tempfile.TemporaryDirectory(prefix="sci_ocr_") as tmp_dir:
            img_path = Path(tmp_dir) / f"p{page}.png"
            pil_img.save(img_path, format="PNG")
            rem = max(0.05, float(timeout_seconds) - (time.perf_counter() - started))
            try:
                proc = subprocess.run(
                    [self._binary, str(img_path), "stdout", "-l", self._lang, "--psm", "6", "tsv"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=rem, check=False,
                )
            except subprocess.TimeoutExpired:
                return OcrPage(page=page, text="", failure_reason="ocr_timeout", engine_name=self.name, region_bbox=region_bbox)
            if proc.returncode != 0:
                return OcrPage(page=page, text="", failure_reason=f"ocr_nonzero_exit:{proc.returncode}", engine_name=self.name, region_bbox=region_bbox)

            boxes, words, confs = [], [], []
            for line in proc.stdout.splitlines()[1:]:
                parts = line.split("\t")
                if len(parts) < 12 or not parts[11].strip():
                    continue
                try:
                    u0, v0, bw, bh = float(parts[6]), float(parts[7]), float(parts[8]), float(parts[9])
                    conf = max(0.0, min(100.0, float(parts[10]))) / 100.0
                except ValueError:
                    continue
                word = parts[11].strip()
                mapped_box = _map_ocr_px_bbox_to_page(u0, v0, u0 + bw, v0 + bh, dpi=self._dpi, region_bbox=region_bbox)
                boxes.append(OcrBox(word, mapped_box, conf))
                words.append(word)
                confs.append(conf)
            mean_c = (sum(confs) / len(confs)) if confs else 0.0
            return OcrPage(
                page=page,
                text=" ".join(words),
                boxes=tuple(boxes),
                confidence=mean_c,
                rec_score=mean_c,
                dpi=self._dpi,
                engine_name=self.name,
                physical_page_id=f"pdf-page-{page:06d}",
                region_bbox=region_bbox,
                elapsed_ms=(time.perf_counter() - started) * 1000.0,
                adapter_invoked=True,
            )


class RapidOcrEngine:
    name: str = "rapidocr_onnxruntime"
    _supports_render_session: bool = True

    def __init__(self, *, dpi: int = 200) -> None:
        self._dpi = dpi
        self._runner: Any = None

    def is_available(self) -> bool:
        return bool(importlib.util.find_spec("rapidocr_onnxruntime")) and bool(importlib.util.find_spec("pypdfium2"))

    def recognize(
        self,
        path: Path,
        page: int,
        *,
        timeout_seconds: float,
        region_bbox: BBox | None = None,
        render_session: PdfRenderSession | None = None,
    ) -> OcrPage:
        started = time.perf_counter()
        if not self.is_available():
            return OcrPage(page=page, text="", failure_reason="ocr_engine_unavailable", engine_name=self.name, region_bbox=region_bbox)
        try:
            import numpy as np  # type: ignore[import-not-found]
            from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]
            if self._runner is None:
                self._runner = RapidOCR()
            pil_img = _render_pdf_region_pil(path, page, dpi=self._dpi, region_bbox=region_bbox, render_session=render_session)
            result, _ = self._runner(np.asarray(pil_img))
        except Exception as exc:
            fallback = TesseractOcrEngine(dpi=self._dpi)
            remaining = timeout_seconds - (time.perf_counter() - started)
            if fallback.is_available() and remaining > 0:
                return fallback.recognize(path, page, timeout_seconds=remaining, region_bbox=region_bbox,
                                          render_session=render_session)
            return OcrPage(page=page, text="", failure_reason=f"ocr_execution_failed:{type(exc).__name__}", engine_name=self.name, region_bbox=region_bbox)

        elapsed_ms = (time.perf_counter() - started) * 1000.0
        if elapsed_ms > timeout_seconds * 1000.0:
            return OcrPage(page=page, text="", failure_reason="ocr_timeout", engine_name=self.name, region_bbox=region_bbox, elapsed_ms=elapsed_ms)

        boxes, lines, confs = [], [], []
        for poly, txt, score in result or ():
            xs = [float(pt[0]) for pt in poly]
            ys = [float(pt[1]) for pt in poly]
            conf = float(score)
            mapped_box = _map_ocr_px_bbox_to_page(min(xs), min(ys), max(xs), max(ys), dpi=self._dpi, region_bbox=region_bbox)
            boxes.append(OcrBox(str(txt), mapped_box, conf))
            lines.append(str(txt))
            confs.append(conf)
        mean_c = (sum(confs) / len(confs)) if confs else 0.0
        return OcrPage(
            page=page,
            text="\n".join(lines),
            boxes=tuple(boxes),
            confidence=mean_c,
            rec_score=mean_c,
            dpi=self._dpi,
            engine_name=self.name,
            physical_page_id=f"pdf-page-{page:06d}",
            region_bbox=region_bbox,
            elapsed_ms=elapsed_ms,
            adapter_invoked=True,
        )


def detect_offline_ocr_engine() -> tuple[OcrEngine, dict[str, Any]]:
    rapid = RapidOcrEngine()
    if rapid.is_available():
        return rapid, {"available": True, "selected_engine": rapid.name}
    tess = TesseractOcrEngine()
    if tess.is_available():
        return tess, {"available": True, "selected_engine": tess.name}
    unavail = UnavailableOcrEngine()
    return unavail, {"available": False, "selected_engine": unavail.name}


def run_selective_ocr_shadow(
    path: Path,
    targets: Sequence[tuple[int, BBox | None]],
    *,
    engine: OcrEngine,
    timeout_seconds: float = DEFAULT_OCR_TIMEOUT_SECONDS,
    budget: DeadlineBudget | None = None,
) -> tuple[OcrPage, ...]:
    """Execute bounded single-worker OCR on candidate pages or cropped bboxes under deadline budget."""
    global _ACTIVE_HUNG_THREAD
    deduped = list(dict.fromkeys(targets))
    if not deduped:
        return ()
    results: list[OcrPage] = []
    page_budget_used: set[int] = set()
    region_count = 0
    render_sess: PdfRenderSession | None = None
    if getattr(engine, "_supports_render_session", False) and importlib.util.find_spec("pypdfium2"):
        try:
            render_sess = PdfRenderSession.open(path, getattr(engine, "_password", ""))
        except Exception:
            render_sess = None
    try:
        with _SINGLE_WORKER_LOCK:
            for page_num, bbox in deduped:
                capped = (len(page_budget_used) >= MAX_OCR_PAGES if bbox is None
                          else region_count >= MAX_OCR_REGIONS)
                if bbox is None:
                    page_budget_used.add(page_num)
                else:
                    region_count += 1
                if capped or (budget is not None and not budget.can_afford_ocr()):
                    results.append(
                        OcrPage(
                            page=page_num,
                            text="",
                            failure_reason="SKIPPED_BUDGET",
                            engine_name=engine.name,
                            physical_page_id=f"pdf-page-{page_num:06d}",
                            region_bbox=bbox,
                            adapter_invoked=False,
                        )
                    )
                    continue

                if _ACTIVE_HUNG_THREAD is not None and _ACTIVE_HUNG_THREAD.is_alive():
                    results.append(OcrPage(page=page_num, text="", failure_reason="ocr_worker_busy_after_timeout", engine_name=engine.name, region_bbox=bbox))
                    continue
                _ACTIVE_HUNG_THREAD = None
                holder: dict[str, Any] = {"res": None, "err": None}
                done = threading.Event()
                eff_timeout = min(timeout_seconds, max(0.2, budget.remaining_hard() - budget.final_reserve_seconds)) if budget else timeout_seconds

                def _worker() -> None:
                    try:
                        if render_sess is not None and getattr(engine, "_supports_render_session", False):
                            holder["res"] = engine.recognize(path, page_num, timeout_seconds=eff_timeout, region_bbox=bbox, render_session=render_sess)  # type: ignore[call-arg]
                        else:
                            holder["res"] = engine.recognize(path, page_num, timeout_seconds=eff_timeout, region_bbox=bbox)
                    except BaseException as exc:  # noqa: BLE001
                        holder["err"] = exc
                    finally:
                        done.set()

                t0 = time.monotonic()
                th = threading.Thread(target=_worker, name=f"sci-ocr-p{page_num}", daemon=True)
                th.start()
                finished = done.wait(timeout=eff_timeout)
                elapsed_s = time.monotonic() - t0
                if budget is not None:
                    budget.ocr_cost_history_sec.append(elapsed_s)

                if not finished:
                    if th.is_alive():
                        _ACTIVE_HUNG_THREAD = th
                    results.append(OcrPage(page=page_num, text="", failure_reason="ocr_timeout", engine_name=engine.name, region_bbox=bbox, adapter_invoked=True))
                elif holder["err"] is not None:
                    results.append(OcrPage(page=page_num, text="", failure_reason=f"ocr_error:{type(holder['err']).__name__}", engine_name=engine.name, region_bbox=bbox, adapter_invoked=True))
                elif isinstance(holder["res"], OcrPage):
                    res = holder["res"]
                    if res.page != page_num:
                        results.append(OcrPage(page=page_num, text="", failure_reason="ocr_page_mismatch", engine_name=res.engine_name, region_bbox=bbox, adapter_invoked=True))
                    else:
                        results.append(dataclasses.replace(res, promoted_to_verified=False, adapter_invoked=True))
    finally:
        if render_sess is not None and (_ACTIVE_HUNG_THREAD is None or not _ACTIVE_HUNG_THREAD.is_alive()):
            render_sess.close()
    return tuple(results)


# ---------------------------------------------------------------------------
# Module 8: PDF Backend Adapters & Two-Axis Preflight
# ---------------------------------------------------------------------------


def _pkg_version(mod_name: str) -> str | None:
    if not importlib.util.find_spec(mod_name):
        return None
    try:
        mod = __import__(mod_name)
        return str(getattr(mod, "__version__", "installed"))
    except Exception:
        return "installed"


def probe_environment() -> dict[str, Any]:
    """Report available Python PDF/OCR libraries (with versions) and container CLI binaries."""
    libs: dict[str, Any] = {}
    for name in ("fitz", "pdfplumber", "pypdf", "pdfminer", "pypdfium2", "rapidocr_onnxruntime", "PIL"):
        ver = _pkg_version(name)
        libs[name] = {"available": ver is not None, "version": ver}
    return {
        "python_libs": libs,
        "cli_tools": {
            cmd: shutil.which(cmd)
            for cmd in ("pdftotext", "pdffonts", "pdfinfo", "pdftoppm", "tesseract", "fc-list")
        },
    }


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _extract_reader_font_risks(reader: Any) -> dict[int, float]:
    risks: dict[int, float] = {}
    for idx, page in enumerate(reader.pages, 1):
        res = page.get("/Resources")
        if not res or "/Font" not in res:
            risks[idx] = 0.0
            continue
        font_dict = res["/Font"].get_object()
        page_risk = 0.0
        for fref in font_dict.values():
            fobj = fref.get_object()
            subtype = str(fobj.get("/Subtype", ""))
            base_font = str(fobj.get("/BaseFont", "")).lower()
            has_tounicode = "/ToUnicode" in fobj
            has_std_enc = str(fobj.get("/Encoding", "")) in ("/WinAnsiEncoding", "/MacRomanEncoding", "/StandardEncoding")
            if any(tok in base_font for tok in ("symbol", "mtextra", "wingdings", "zapfdingbats")):
                page_risk = max(page_risk, 0.55 if not has_tounicode else 0.15)
            elif subtype == "/Type3" and not has_tounicode:
                page_risk = max(page_risk, 0.60)
            elif not has_tounicode and not has_std_enc and subtype == "/Type0":
                page_risk = max(page_risk, 0.45)
            elif not has_tounicode:
                page_risk = max(page_risk, 0.20)
        risks[idx] = page_risk
    return risks


def _extract_reader_bookmarks(reader: Any) -> tuple[tuple[str, int, int], ...]:
    bookmarks: list[tuple[str, int, int]] = []
    outline = getattr(reader, "outline", None)
    if outline:
        def _walk(items: Any, level: int) -> None:
            for it in items:
                if isinstance(it, list):
                    _walk(it, level + 1)
                else:
                    t = getattr(it, "title", None)
                    if t:
                        try:
                            pg = reader.get_destination_page_number(it)
                            if pg is not None and pg >= 0:
                                bookmarks.append((str(t).strip(), int(pg) + 1, level))
                        except Exception:
                            pass
        _walk(outline, 1)
    return tuple(bookmarks)


def _inspect_pdf_document_once(
    path: Path | str,
    *,
    password: str = "",
) -> tuple[PreflightReport, dict[int, float], tuple[tuple[str, int, int], ...]]:
    """Open PDF once (via pypdf when available) to return PreflightReport, per-page font_risks, and bookmarks."""
    path = Path(path)
    if not path.is_file():
        return PreflightReport("CORRUPT_PDF", "DENIED", "DENIED", "unreadable_pdf", "", 0, "file_not_found"), {}, ()
    sha = _file_sha256(path)
    try:
        with path.open("rb") as stream:
            header = stream.read(1024)
        if b"%PDF-" not in header:
            return PreflightReport("CORRUPT_PDF", "DENIED", "DENIED", "unreadable_pdf", sha, 0, "missing_pdf_header"), {}, ()
    except OSError as exc:
        return PreflightReport("CORRUPT_PDF", "DENIED", "DENIED", "unreadable_pdf", sha, 0, f"io_error:{type(exc).__name__}"), {}, ()

    if importlib.util.find_spec("pypdf"):
        try:
            from pypdf import PasswordType, PdfReader
            from pypdf.constants import UserAccessPermissions as UAP
            reader = PdfReader(str(path))
            if not reader.is_encrypted:
                n_pages = len(reader.pages)
                if n_pages == 0:
                    return PreflightReport("CORRUPT_PDF", "DENIED", "DENIED", "unreadable_pdf", sha, 0, "zero_pages"), {}, ()
                pf = PreflightReport("UNENCRYPTED", "ALLOWED", "ALLOWED", "readable", sha, n_pages)
                return pf, _extract_reader_font_risks(reader), _extract_reader_bookmarks(reader)

            try:
                pt = reader.decrypt(password)
            except NotImplementedError:
                return PreflightReport("UNSUPPORTED_ENCRYPTION", "DENIED", "DENIED", "encrypted_password_required", sha, 0, "unsupported_encryption"), {}, ()
            except Exception:
                return PreflightReport("CORRUPT_PDF", "DENIED", "DENIED", "unreadable_pdf", sha, 0, "decrypt_corrupt"), {}, ()

            if int(pt) == int(PasswordType.NOT_DECRYPTED):
                auth = "PASSWORD_REQUIRED" if not password else "PASSWORD_INVALID"
                return PreflightReport(auth, "DENIED", "DENIED", "encrypted_password_required", sha, 0, auth.lower()), {}, ()

            n_pages = len(reader.pages)
            if int(pt) == int(PasswordType.OWNER_PASSWORD):
                pf = PreflightReport("UNLOCKED_OWNER_PASSWORD", "ALLOWED", "ALLOWED", "owner_restricted_opened", sha, n_pages, "unlocked_owner_password")
                return pf, _extract_reader_font_risks(reader), _extract_reader_bookmarks(reader)

            uap = int(getattr(reader, "user_access_permissions", 0))
            extract_ok = bool(uap & int(UAP.EXTRACT)) or bool(uap & int(UAP.EXTRACT_TEXT_AND_GRAPHICS))
            render_ok = bool(uap & int(UAP.PRINT)) or bool(uap & int(UAP.PRINT_TO_REPRESENTATION))
            extract_perm: Literal["ALLOWED", "DENIED", "UNKNOWN"] = "ALLOWED" if extract_ok else "DENIED"
            render_perm: Literal["ALLOWED", "DENIED", "UNKNOWN"] = "ALLOWED" if render_ok else "DENIED"
            auth_st = "UNLOCKED_USER_PASSWORD" if password else "UNLOCKED_EMPTY_USER_PASSWORD"
            if not extract_ok:
                return PreflightReport(auth_st, extract_perm, render_perm, "permission_denied", sha, n_pages, "extract_permission_denied"), {}, ()
            pf = PreflightReport(auth_st, extract_perm, render_perm, "owner_restricted_opened", sha, n_pages, "empty_password_authenticated")
            return pf, _extract_reader_font_risks(reader), _extract_reader_bookmarks(reader)
        except Exception as exc:
            return PreflightReport("CORRUPT_PDF", "DENIED", "DENIED", "unreadable_pdf", sha, 0, f"pypdf_open_failed:{type(exc).__name__}"), {}, ()

    if importlib.util.find_spec("fitz"):
        try:
            import fitz  # type: ignore[import-not-found]
            doc = fitz.open(str(path))
            try:
                n_pages = len(doc)
                locked = doc.needs_pass
                auth_code = doc.authenticate(password) if locked else 0
                if locked and not auth_code:
                    auth = "PASSWORD_REQUIRED" if not password else "PASSWORD_INVALID"
                    return PreflightReport(auth, "DENIED", "DENIED", "encrypted_password_required", sha, 0, auth.lower()), {}, ()
                # Empty-password encrypted documents can open without needs_pass.
                # PDF permissions are signed bit masks, including negative values.
                encrypted = locked or bool((doc.metadata or {}).get("encryption"))
                if encrypted or not (doc.permissions & fitz.PDF_PERM_COPY):
                    owner = bool(auth_code & 4)
                    allowed = owner or bool(doc.permissions & fitz.PDF_PERM_COPY)
                    auth = "UNLOCKED_OWNER_PASSWORD" if owner else (
                        "UNLOCKED_USER_PASSWORD" if password else "UNLOCKED_EMPTY_USER_PASSWORD")
                    return PreflightReport(auth, "ALLOWED" if allowed else "DENIED", "UNKNOWN",
                        "owner_restricted_opened" if allowed else "permission_denied", sha, n_pages), {}, ()
                if n_pages == 0:
                    return PreflightReport("CORRUPT_PDF", "DENIED", "DENIED", "unreadable_pdf", sha, 0, "zero_pages"), {}, ()
                return PreflightReport("UNENCRYPTED", "ALLOWED", "ALLOWED", "readable", sha, n_pages), {}, ()
            finally:
                doc.close()
        except Exception as exc:
            return PreflightReport("CORRUPT_PDF", "DENIED", "DENIED", "unreadable_pdf", sha, 0, f"fitz_open_failed:{type(exc).__name__}"), {}, ()

    return PreflightReport("CORRUPT_PDF", "UNKNOWN", "UNKNOWN", "unreadable_pdf", sha, 0, "permission_backend_missing"), {}, ()


def preflight_pdf(path: Path | str, *, password: str = "") -> PreflightReport:
    """Two-axis PDF preflight: auth/password state + extract/render permissions + SHA-256."""
    pf, _, _ = _inspect_pdf_document_once(path, password=password)
    return pf


def classify_pdf_readability(path: Path, *, password: str = "") -> tuple[str, str | None]:
    """Backward-compatible wrapper returning `(legacy_status, detail)`."""
    rep = preflight_pdf(path, password=password)
    return rep.legacy_status, rep.detail


def _inspect_pdf_font_tounicode_risk(path: Path, *, password: str = "") -> dict[int, float]:
    """Inspect per-page PDF font dictionaries for missing /ToUnicode or risky Type3/Symbol fonts."""
    _, risks, _ = _inspect_pdf_document_once(path, password=password)
    return risks


def _group_words_to_blocks(
    words: Sequence[WordBox],
    *,
    page: int,
    physical_page_id: str,
    page_width: float,
    page_height: float,
    extraction_method: str,
    rules: Sequence[VectorLine] = (),
) -> tuple[TextBlock, ...]:
    """Assemble page words into geometric paragraph blocks cleanly respecting column gutters."""
    vis_lines = _cluster_words_into_lines(words)
    if not vis_lines:
        return ()

    # Split a visual line at wide horizontal column gutters BEFORE forming paragraphs
    gutter_thresh = max(14.0, 0.03 * max(1.0, page_width))
    # A narrow gutter is credible only when both sides carry text on
    # several distinct lines. Ordinary word spaces and wide headings survive.
    gaps = []
    for row, line in enumerate(vis_lines):
        for left, right in zip(line, line[1:]):
            lo, hi = left.bbox[2], right.bbox[0]
            if (hi - lo >= max(7, 0.8 * min(left.font_size, right.font_size))
                    and lo - line[0].bbox[0] >= 0.16 * page_width
                    and line[-1].bbox[2] - hi >= 0.16 * page_width):
                gaps.append((row, lo, hi))
    gutters = {round((lo + hi) / 2, 2) for _, lo, hi in gaps if hi - lo < gutter_thresh
               and len({i for i, a, b in gaps if a + 2 <= (lo + hi) / 2 <= b - 2}) >= 3}
    barriers = [(min(r.x0, r.x1), r.y0, max(r.x0, r.x1)) for r in rules
                if r.is_horizontal and abs(r.x1 - r.x0) >= max(60, 0.16 * page_width)]
    line_segments: list[TextLine] = []
    for ln in vis_lines:
        seg_start = 0
        for i in range(len(ln) - 1):
            heading_prefix = (i == seg_start and ln[i].is_bold and ln[i+1].is_bold
                              and re.fullmatch(r"(?:[A-Z]|[0-9]+)(?:\.[0-9]+)*\.?", ln[i].text)
                              and ln[i+1].bbox[0] - ln[i].bbox[2] <= 1.6 * ln[i].font_size)
            if not heading_prefix and (
                ln[i + 1].bbox[0] - ln[i].bbox[2] >= gutter_thresh
                or any(ln[i].bbox[2] + 2 <= x <= ln[i+1].bbox[0] - 2 for x in gutters)
                or abs(ln[i + 1].rotation - ln[i].rotation) > 15.0
            ):
                part = ln[seg_start : i + 1]
                line_segments.append(_make_text_line(part))
                seg_start = i + 1
        line_segments.append(_make_text_line(ln[seg_start:]))

    # Group consecutive vertically adjacent segments with horizontal overlap into blocks
    # Guard: never merge rotated with upright lines, and never glue a wide line spanning >= 2 sibling blocks onto one sibling.
    blocks_raw: list[list[TextLine]] = []
    for seg in sorted(line_segments, key=lambda s: (s.bbox[1], s.bbox[0])):
        seg_xc = (seg.bbox[0] + seg.bbox[2]) / 2.0
        seg_w = max(1.0, seg.bbox[2] - seg.bbox[0])
        vert_cands: list[list[TextLine]] = []
        for blk_lines in reversed(blocks_raw):
            prev = blk_lines[-1]
            line_h = max(6.0, prev.bbox[3] - prev.bbox[1])
            dy = seg.bbox[1] - prev.bbox[3]
            if -0.3 * line_h <= dy <= 0.9 * line_h and seg.rotation == prev.rotation:
                ov = _interval_overlap(prev.bbox[0], prev.bbox[2], seg.bbox[0], seg.bbox[2])
                if any(prev.bbox[3] - 1 <= y <= seg.bbox[1] + 1 and
                       x0 <= seg_xc <= x1 for x0, y, x1 in barriers):
                    continue
                if seg.is_bold and ((_ARABIC_HEADING_RE.match(seg.text) and _ARABIC_HEADING_RE.match(prev.text))
                                    or re.match(r"^[A-Z]\.\d+(?:\s|$)", seg.text)):
                    continue
                if ov > 0.0:
                    vert_cands.append(blk_lines)
        placed = False
        if len(vert_cands) < 2:
            for blk_lines in vert_cands:
                prev = blk_lines[-1]
                prev_w = max(1.0, prev.bbox[2] - prev.bbox[0])
                if seg_w > 1.8 * prev_w and (seg_w - prev_w) > 45.0 and seg.bbox[0] < prev.bbox[0] - 20.0:
                    continue
                ov = _interval_overlap(prev.bbox[0], prev.bbox[2], seg.bbox[0], seg.bbox[2])
                min_w = max(1.0, min(prev_w, seg_w))
                if ov / min_w >= 0.35 or (prev.bbox[0] - 8.0 <= seg_xc <= prev.bbox[2] + 8.0):
                    # Split if font size jumps sharply (heading -> body)
                    if abs(seg.font_size - prev.font_size) <= 1.5 and seg.is_bold == prev.is_bold:
                        blk_lines.append(seg)
                        placed = True
                        break
        if not placed:
            blocks_raw.append([seg])

    blocks_raw.sort(key=lambda bl: (bl[0].bbox[1], bl[0].bbox[0]))
    out: list[TextBlock] = []
    for idx, bl in enumerate(blocks_raw, 1):
        bx0 = min(l.bbox[0] for l in bl)
        by0 = min(l.bbox[1] for l in bl)
        bx1 = max(l.bbox[2] for l in bl)
        by1 = max(l.bbox[3] for l in bl)
        avg_sz = sum(l.font_size for l in bl) / len(bl)
        is_bold = sum(1 for l in bl if l.is_bold) >= max(1, (len(bl) + 1) // 2)
        rot = bl[0].rotation
        text = "\n".join(l.text for l in bl)
        out.append(
            TextBlock(
                block_id=f"p{page}_b{idx:02d}",
                page=page,
                physical_page_id=physical_page_id,
                bbox=(bx0, by0, bx1, by1),
                text=text,
                lines=tuple(bl),
                avg_font_size=avg_sz,
                is_bold=is_bold,
                rotation=rot,
                extraction_method=extraction_method,
                confidence=None,
            )
        )
    return tuple(out)


def _make_text_line(words: Sequence[WordBox]) -> TextLine:
    text = " ".join(w.text for w in words).strip()
    bx0 = min(w.bbox[0] for w in words)
    by0 = min(w.bbox[1] for w in words)
    bx1 = max(w.bbox[2] for w in words)
    by1 = max(w.bbox[3] for w in words)
    avg_sz = sum(w.font_size for w in words) / len(words)
    bold = sum(1 for w in words if w.is_bold) >= max(1, (len(words) + 1) // 2)
    rot = 90.0 if any(abs(w.rotation) in (90, 270) for w in words) else 0.0
    return TextLine(text=text, bbox=(bx0, by0, bx1, by1), font_size=avg_sz, is_bold=bold, rotation=rot)


def _fitz_word_label(text, spans, x0, x1):
    """Retain a word boundary for lowered, smaller alphabetic qualifiers.

    MuPDF words may join a label and its subscript even though the underlying
    spans are distinct. Leave numeric indices, ordinary styling and CJK alone.
    """
    for left, right in zip(spans, spans[1:]):
        a, b = left["text"].split(), right["text"].split()
        if not a or not b or a[-1] + b[0] != text:
            continue
        size = left["size"]
        if (x0 < right["bbox"][0] < x1 and right["size"] <= 0.80 * size
                and left.get("origin") and right.get("origin")
                and right["origin"][1] - left["origin"][1] >= 0.08 * size
                and re.fullmatch(r"[A-Za-z]{2,}", a[-1]) and re.fullmatch(r"[A-Za-z]{2,}", b[0])):
            return a[-1] + " " + b[0]
    return text


def _extract_pages_with_fitz(path: Path, *, password: str = "", precomputed_font_risks=None) -> tuple[tuple[PageLayout, ...], tuple[tuple[str, int, int], ...]]:
    import fitz  # type: ignore[import-not-found]
    font_risks = precomputed_font_risks if precomputed_font_risks is not None else _inspect_pdf_font_tounicode_risk(path, password=password)
    doc = fitz.open(str(path))
    try:
        if doc.needs_pass:
            doc.authenticate(password)
        bookmarks = tuple((str(t), int(p), int(l)) for l, t, p in doc.get_toc() if p >= 1)
        pages: list[PageLayout] = []
        for idx, page in enumerate(doc, 1):
            pw, ph = float(page.rect.width), float(page.rect.height)
            pid = f"pdf-page-{idx:06d}"
            obj_id = f"pdfobj:{page.xref}" if getattr(page, "xref", None) else f"page:{idx}"
            rotation = page.rotation
            # Text, images and drawings are returned in unrotated coordinates.
            # Work in that frame; rotate the complete layout for page display.
            def visible(box):
                return tuple(fitz.Rect(box) * page.rotation_matrix) if rotation else tuple(box)
            raw_dict = page.get_text("dict")
            blocks: list[TextBlock] = []
            words: list[WordBox] = []
            images: list[ImageRegion] = []
            blk_counter = 0

            for b in raw_dict.get("blocks", []):
                btype = b.get("type", 0)
                bbox = tuple(float(v) for v in b.get("bbox", (0, 0, 0, 0)))
                if bbox[2] <= bbox[0] or bbox[3] <= bbox[1]:
                    continue
                if btype == 1:
                    images.append(ImageRegion(f"p{idx:04d}-img{len(images)+1:04d}", idx, pid, visible(bbox), int(b.get("width", 0)), int(b.get("height", 0))))
                    continue
                if btype != 0:
                    continue
                tlines: list[TextLine] = []
                for ln in b.get("lines", []):
                    spans: list[TextSpan] = []
                    for sp in ln.get("spans", []):
                        stxt = sp.get("text", "")
                        sb = tuple(float(v) for v in sp.get("bbox", (0, 0, 0, 0)))
                        flags = int(sp.get("flags", 0))
                        font_name = str(sp.get("font", ""))
                        is_bold = bool(flags & 16) or _font_is_bold(font_name)
                        is_italic = bool(flags & 2) or ("italic" in font_name.lower())
                        orig = sp.get("origin")
                        spans.append(TextSpan(stxt, sb, float(sp.get("size", 10.0)), font_name, is_bold, is_italic, float(orig[1]) if orig else None))
                    ltxt = reconstruct_line_from_spans(spans)
                    if not ltxt.strip():
                        continue
                    lb = tuple(float(v) for v in ln.get("bbox", (0, 0, 0, 0)))
                    sizes = [s.font_size for s in spans if s.text.strip()]
                    avg_sz = sum(sizes) / len(sizes) if sizes else 10.0
                    bold = any(s.is_bold for s in spans if s.text.strip())
                    dir_v = ln.get("dir", (1.0, 0.0))
                    rot = 90.0 if abs(dir_v[1]) > abs(dir_v[0]) else 0.0
                    tlines.append(TextLine(ltxt, visible(lb), avg_sz, bold, False, rot, spans[0].font_name if spans else "", tuple(spans)))
                if not tlines:
                    continue
                blk_counter += 1
                avg_sz = sum(l.font_size for l in tlines) / len(tlines)
                is_bold = sum(1 for l in tlines if l.is_bold) >= max(1, (len(tlines) + 1) // 2)
                rot = tlines[0].rotation
                blocks.append(
                    TextBlock(
                        block_id=f"p{idx:04d}-b{blk_counter:04d}",
                        page=idx,
                        physical_page_id=pid,
                        bbox=visible(bbox),
                        text="\n".join(l.text for l in tlines),
                        lines=tuple(tlines),
                        avg_font_size=avg_sz,
                        is_bold=is_bold,
                        rotation=rot,
                        extraction_method="pymupdf_dict",
                        confidence=None,
                    )
                )

            # Word block IDs exclude some image blocks in certain MuPDF versions.
            line_by_id = {(b.get("number", bi), li): ln
                          for bi, b in enumerate(raw_dict.get("blocks", []))
                          for li, ln in enumerate(b.get("lines", []))}
            for w_item in page.get_text("words"):
                wx0, wy0, wx1, wy1, wtxt = float(w_item[0]), float(w_item[1]), float(w_item[2]), float(w_item[3]), str(w_item[4])
                if wtxt.strip():
                    ln = line_by_id.get((w_item[5], w_item[6]), {})
                    item_spans = ln.get("spans", [])
                    direction = ln.get("dir", (1,0))
                    if abs(direction[1]) < .5:
                        wtxt = _fitz_word_label(wtxt, item_spans, wx0, wx1)
                    words.append(WordBox(wtxt, visible((wx0, wy0, wx1, wy1)),
                        float(item_spans[0]["size"]) if item_spans else 10.0,
                        any(sp.get("flags",0) & 16 for sp in item_spans),
                        (rotation + (90 if abs(direction[1]) > .5 else 0)) % 180))

            vlines: list[VectorLine] = []
            for drw in page.get_drawings():
                for item in drw.get("items", []):
                    kind = item[0]
                    if kind == "l":
                        p0, p1 = item[1], item[2]
                        vlines.append(VectorLine(float(p0.x), float(p0.y), float(p1.x), float(p1.y)))
                    elif kind == "re":
                        rect = item[1]
                        if rect.height <= 3.5 or rect.width <= 3.5:
                            vlines.append(VectorLine(float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1)))

            if rotation:
                vlines = [VectorLine(*visible((min(l.x0,l.x1),min(l.y0,l.y1),max(l.x0,l.x1),max(l.y0,l.y1)))) for l in vlines]
            pg_layout = PageLayout(
                page=idx, physical_page_id=pid, width=pw, height=ph,
                blocks=tuple(blocks), words=tuple(words), vector_lines=tuple(vlines),
                images=tuple(images), raw_text=page.get_text("text") or "", extraction_method="pymupdf_dict",
                pdf_object_id=obj_id, rotation=int(getattr(page, "rotation", 0)), font_risk=font_risks.get(idx, 0.0),
            )
            booktabs = extract_booktabs_tables_from_page(pg_layout)
            pages.append(dataclasses.replace(pg_layout, tables=booktabs))
        return tuple(pages), bookmarks
    finally:
        doc.close()


def _pdfplumber_fallback_x_tol(page: Any) -> float:
    sizes = [float(c["size"]) for c in (getattr(page, "chars", None) or ()) if c.get("text", "").strip() and float(c.get("size", 0.0)) > 4.0]
    if not sizes:
        return 1.6
    sizes.sort()
    med = sizes[len(sizes) // 2]
    return max(0.8, min(2.4, 0.16 * med))


def _pdfplumber_extract_words_adaptive(page: Any) -> list[dict[str, Any]]:
    for attrs in (["fontname", "size", "upright"], ["fontname", "size"]):
        try:
            return page.extract_words(x_tolerance_ratio=0.16, extra_attrs=attrs) or []
        except TypeError:
            try:
                return page.extract_words(x_tolerance=_pdfplumber_fallback_x_tol(page), extra_attrs=attrs) or []
            except Exception:
                continue
        except Exception:
            continue
    return []


def _pdfplumber_extract_text_adaptive(page: Any) -> str:
    try:
        return page.extract_text(x_tolerance_ratio=0.16) or ""
    except TypeError:
        return page.extract_text(x_tolerance=_pdfplumber_fallback_x_tol(page)) or ""


def _pdfplumber_extract_table_adaptive(tbl: Any, page: Any) -> list[list[Any]]:
    try:
        return tbl.extract(x_tolerance_ratio=0.16) or []
    except TypeError:
        try:
            return tbl.extract(x_tolerance=_pdfplumber_fallback_x_tol(page)) or []
        except TypeError:
            return tbl.extract() or []


def _extract_pages_with_pdfplumber(
    path: Path,
    *,
    password: str = "",
    precomputed_font_risks: dict[int, float] | None = None,
    precomputed_bookmarks: Sequence[tuple[str, int, int]] | None = None,
) -> tuple[tuple[PageLayout, ...], tuple[tuple[str, int, int], ...]]:
    import pdfplumber  # type: ignore[import-not-found]
    font_risks = precomputed_font_risks if precomputed_font_risks is not None else _inspect_pdf_font_tounicode_risk(path, password=password)
    bookmarks: list[tuple[str, int, int]] = list(precomputed_bookmarks) if precomputed_bookmarks is not None else []
    if precomputed_bookmarks is None and importlib.util.find_spec("pypdf"):
        try:
            from pypdf import PdfReader
            reader = PdfReader(str(path))
            if reader.is_encrypted:
                reader.decrypt(password)
            bookmarks.extend(_extract_reader_bookmarks(reader))
        except Exception:
            pass

    pages: list[PageLayout] = []
    with pdfplumber.open(str(path), password=password or None) as pdf:
        for idx, page in enumerate(pdf.pages, 1):
            pw, ph = float(page.width), float(page.height)
            p_obj = getattr(page, "page_obj", None)
            pageid = getattr(p_obj, "pageid", None)
            pid = f"pdf-page-{idx:06d}"
            obj_id = f"pdfobj:{pageid}" if pageid is not None else f"page:{idx}"

            raw_words = _pdfplumber_extract_words_adaptive(page)
            words: list[WordBox] = []
            for w in raw_words:
                fn = str(w.get("fontname", ""))
                sz = float(w.get("size", 10.0))
                is_bold = _font_is_bold(fn)
                rot = 90.0 if w.get("upright") is False else 0.0
                words.append(WordBox(str(w["text"]), (float(w["x0"]), float(w["top"]), float(w["x1"]), float(w["bottom"])), sz, is_bold, rot))

            vlines: list[VectorLine] = []
            for ln in getattr(page, "lines", []) or []:
                vlines.append(VectorLine(float(ln["x0"]), float(ln["top"]), float(ln["x1"]), float(ln["bottom"])))
            for rc in getattr(page, "rects", []) or []:
                rw, rh = float(rc["x1"]) - float(rc["x0"]), float(rc["bottom"]) - float(rc["top"])
                if rh <= 3.5 or rw <= 3.5:
                    vlines.append(VectorLine(float(rc["x0"]), float(rc["top"]), float(rc["x1"]), float(rc["bottom"])))

            blocks = _group_words_to_blocks(words, page=idx, physical_page_id=pid, page_width=pw,
                                            page_height=ph, extraction_method="pdfplumber_layout", rules=vlines)
            images: list[ImageRegion] = []
            for img in getattr(page, "images", []) or []:
                ib = (float(img["x0"]), float(img["top"]), float(img["x1"]), float(img["bottom"]))
                if ib[2] > ib[0] and ib[3] > ib[1]:
                    images.append(ImageRegion(f"p{idx:04d}-img{len(images)+1:04d}", idx, pid, ib))

            pg_layout = PageLayout(
                page=idx, physical_page_id=pid, width=pw, height=ph,
                blocks=blocks, words=tuple(words), vector_lines=tuple(vlines),
                images=tuple(images), raw_text=_pdfplumber_extract_text_adaptive(page),
                extraction_method="pdfplumber_layout",
                pdf_object_id=obj_id, rotation=int(getattr(page, "rotation", 0) or 0), font_risk=font_risks.get(idx, 0.0),
            )
            booktabs_pre = extract_booktabs_tables_from_page(pg_layout, existing_tables=())

            lattice_snaps: list[TableSnapshot] = []
            try:
                found_tbls = page.find_tables() or []
            except Exception:
                found_tbls = []
            for tbl_idx, tbl in enumerate(found_tbls):
                cols = tuple(tuple(float(v) for v in col.bbox) for col in tbl.columns)
                if len(cols) < 2:
                    # Reject empty diagram frames and degenerate 1-col frames so booktabs X-projection can recover columns
                    continue
                if len(cols) >= 12:
                    col_ws = sorted(max(0.0, c[2] - c[0]) for c in cols)
                    if col_ws[len(col_ws) // 2] < 16.0:
                        # Reject pixel/heatmap micro-grids (e.g., attention matrix plots) masquerading as 20+ column tables
                        continue
                raw_cells = _pdfplumber_extract_table_adaptive(tbl, page)
                if not raw_cells:
                    continue
                tb = tuple(float(v) for v in tbl.bbox)
                if _is_mixed_orientation_plot_box(tb, words, page_width=pw):
                    # Reject 2D vector plot frames mixing rotated axis labels with upright ticks/legends
                    continue
                orig_area = max(1.0, (tb[2] - tb[0]) * (tb[3] - tb[1]))
                if any(
                    (
                        (_interval_overlap(tb[0], tb[2], bt.bbox[0], bt.bbox[2])
                         * _interval_overlap(tb[1], tb[3], bt.bbox[1], bt.bbox[3])) / orig_area
                    ) >= 0.70
                    and (len(bt.columns) > len(cols) or ((bt.bbox[2] - bt.bbox[0]) * (bt.bbox[3] - bt.bbox[1])) > 1.25 * orig_area)
                    for bt in booktabs_pre
                ):
                    # Skip nested interior sub-boxes already spanned by a wider booktabs table
                    continue
                cboxes = tuple(
                    tuple(tuple(float(v) for v in box) if box is not None else None for box in row.cells)
                    for row in tbl.rows
                )
                ext_method = "lattice_table"
                header_hint: int | None = None
                col_indices = tuple(range(len(cols)))
                tentative = TableSnapshot(
                    page=idx, physical_page_id=pid, bbox=tb, columns=cols,
                    cells=tuple(tuple(c or "" for c in row) for row in raw_cells),
                    page_width=pw, page_height=ph,
                )
                _, data_rows_chk, _ = _extract_header_and_data_rows(tentative, col_indices)
                has_data_rows = any(sum(1 for c in r if clean_cell(c)) >= 2 for r in data_rows_chk)
                if len(raw_cells) == 1 or (1 < len(raw_cells) <= 3 and not has_data_rows):
                    if sum(1 for r in raw_cells for c in r if clean_cell(c)) < 2:
                        continue
                    later_tops = [
                        float(ft.bbox[1])
                        for ft in found_tbls[tbl_idx + 1:]
                        if float(ft.bbox[1]) >= tb[3] - 1.0
                        and _interval_overlap(tb[0], tb[2], float(ft.bbox[0]), float(ft.bbox[2])) > 0.0
                    ]
                    bottom_limit = min(later_tops) if later_tops else ph
                    unruled_rows, unruled_boxes, exp_y1 = _extract_unruled_rows_below_header(
                        words, tb, cols, bottom_limit, page_height=ph
                    )
                    if not unruled_rows:
                        continue
                    header_hint = len(raw_cells)
                    raw_cells = list(raw_cells) + list(unruled_rows)
                    cboxes = cboxes + unruled_boxes
                    tb = (tb[0], tb[1], tb[2], max(tb[3], exp_y1))
                    ext_method = "semi_ruled_table"
                else:
                    if not has_data_rows:
                        # Drop empty/header-only or single-column legend lattice frames with no >=2-col data rows
                        continue
                total_cells = sum(len(r) for r in raw_cells)
                non_empty_cells = sum(1 for r in raw_cells for c in r if clean_cell(c))
                min_density = 0.35 if len(cols) >= 12 else 0.15
                if non_empty_cells < 2 or (non_empty_cells / max(1, total_cells)) < min_density:
                    continue
                cap, tlbl, uhint, tabove, sabove, b_above, b_below = _find_caption_and_body_context(tb, idx, blocks, ph)
                if _is_inside_figure_region(tb, blocks, page_height=ph, has_table_caption=bool(cap)):
                    continue
                lattice_snaps.append(
                    TableSnapshot(
                        page=idx, physical_page_id=pid, bbox=tb, columns=cols,
                        cells=tuple(tuple(c for c in row) for row in raw_cells),
                        cell_boxes=cboxes, page_width=pw, page_height=ph,
                        text_above=tabove, section_text=sabove, table_index=len(lattice_snaps),
                        caption=cap, table_label=tlbl, unit_hint=uhint,
                        extraction_method=ext_method,
                        header_row_count_hint=header_hint,
                        body_text_below=b_below, body_text_above=b_above,
                    )
                )

            deduped_tables = _deduplicate_overlapping_tables(tuple(lattice_snaps) + booktabs_pre)
            pages.append(dataclasses.replace(pg_layout, tables=deduped_tables))
    return tuple(pages), tuple(bookmarks)


def _extract_pages_with_pypdf(
    path: Path,
    *,
    password: str = "",
    precomputed_font_risks: dict[int, float] | None = None,
    precomputed_bookmarks: Sequence[tuple[str, int, int]] | None = None,
) -> tuple[tuple[PageLayout, ...], tuple[tuple[str, int, int], ...]]:
    from pypdf import PdfReader
    font_risks = precomputed_font_risks if precomputed_font_risks is not None else _inspect_pdf_font_tounicode_risk(path, password=password)
    reader = PdfReader(str(path))
    if reader.is_encrypted:
        reader.decrypt(password)
    bookmarks = tuple(precomputed_bookmarks) if precomputed_bookmarks is not None else _extract_reader_bookmarks(reader)
    pages: list[PageLayout] = []
    for idx, page in enumerate(reader.pages, 1):
        box = page.mediabox
        pw, ph = float(box.width), float(box.height)
        pid = f"pdf-page-{idx:06d}"
        obj_id = f"pdfobj:{page.indirect_reference.idnum}" if getattr(page, "indirect_reference", None) else f"page:{idx}"
        raw = page.extract_text() or ""
        blocks: list[TextBlock] = []
        if raw.strip():
            blocks.append(TextBlock(f"p{idx}_b01", idx, pid, (0., 0., pw, ph), raw.strip(),
                                    extraction_method="pypdf_text", confidence=None))
        pages.append(PageLayout(idx, pid, pw, ph, blocks=tuple(blocks), raw_text=raw, extraction_method="pypdf_text", pdf_object_id=obj_id, font_risk=font_risks.get(idx, 0.0)))
    return tuple(pages), bookmarks


def extract_pdf_pages(path: Path, *, password: str = "", precomputed_font_risks=None,
                      precomputed_bookmarks=None, backend="auto", failures=None):
    """Choose a tested layout backend first. Permission is checked before dispatch."""
    attempts = failures if failures is not None else []
    for name in (("pdfplumber", "fitz", "pypdf") if backend == "auto" else (backend,)):
        if not importlib.util.find_spec(name):
            continue
        try:
            if name == "fitz":
                pages, bm = _extract_pages_with_fitz(path, password=password,
                    precomputed_font_risks=precomputed_font_risks)
                return pages, bm or tuple(precomputed_bookmarks or ())
            extract = _extract_pages_with_pdfplumber if name == "pdfplumber" else _extract_pages_with_pypdf
            return extract(path, password=password, precomputed_font_risks=precomputed_font_risks,
                           precomputed_bookmarks=precomputed_bookmarks)
        except (PermissionError, TimeoutError):
            raise
        except Exception as exc:
            attempts.append(f"{name}:{type(exc).__name__}")
            if backend != "auto":
                raise
    raise RuntimeError("No usable PDF backend: " + ", ".join(attempts))


# ---------------------------------------------------------------------------
# Module 9: End-to-End Document Orchestration & Output Contract Assembly
# ---------------------------------------------------------------------------


def estimate_tokens(
    text: str,
    *,
    tokenizer: Callable[[str], int] | None = None,
    allow_heuristic: bool = True,
) -> tuple[int | None, str]:
    """Count tokens via actual model tokenizer or explicit deterministic heuristic fallback."""
    if not isinstance(text, str):
        return None, "invalid_input"
    if tokenizer is not None:
        try:
            count = tokenizer(text)
            if isinstance(count, int) and count >= 0:
                return count, "model_tokenizer"
        except Exception:
            return None, "tokenizer_error"
    if not allow_heuristic:
        return None, "unavailable_no_model_tokenizer"

    tokens = 0
    ascii_run = 0
    for ch in text:
        code = ord(ch)
        if ch.isspace():
            if ascii_run:
                tokens += (ascii_run + 2) // 3
                ascii_run = 0
        elif code < 128 and (ch.isalnum() or ch == "_"):
            ascii_run += 1
        else:
            if ascii_run:
                tokens += (ascii_run + 2) // 3
                ascii_run = 0
            tokens += 1
    if ascii_run:
        tokens += (ascii_run + 2) // 3
    return tokens, "deterministic_heuristic_no_model_tokenizer"


def build_token_budget_plan(
    markdown: str,
    *,
    max_chunk_tokens: int = 12000,
    response_limit: int = 16384,
) -> dict[str, Any]:
    """Partition emitted Markdown along HTML-comment block anchors for Harbor 16,384-token response budgeting."""
    total_toks, tok_kind = estimate_tokens(markdown or "", allow_heuristic=True)
    total_est = int(total_toks or 0)
    exceeds = total_est > response_limit
    if not markdown:
        return {
            "estimated_total_tokens": 0,
            "estimation_kind": tok_kind,
            "response_token_limit": response_limit,
            "exceeds_single_response_budget": False,
            "chunks": [],
        }

    anchor_matches = [m.start() for m in re.finditer(r"(?=<!-- block:)", markdown)]
    starts = anchor_matches if anchor_matches else [0]
    if starts[0] != 0:
        starts.insert(0, 0)
    spans = [(starts[i], starts[i + 1] if i + 1 < len(starts) else len(markdown)) for i in range(len(starts))]

    chunks: list[dict[str, Any]] = []
    cur_start = 0
    cur_end = 0
    cur_tokens = 0
    cur_blocks = 0

    for s, e in spans:
        piece = markdown[s:e]
        p_toks, _ = estimate_tokens(piece, allow_heuristic=True)
        p_est = int(p_toks or 0)
        if cur_blocks > 0 and (cur_tokens + p_est) > max_chunk_tokens:
            chunks.append({
                "chunk_id": len(chunks) + 1,
                "start_char": cur_start,
                "end_char": cur_end,
                "estimated_tokens": cur_tokens,
                "block_count": cur_blocks,
            })
            cur_start = s
            cur_end = e
            cur_tokens = p_est
            cur_blocks = 1
        else:
            if cur_blocks == 0:
                cur_start = s
            cur_end = e
            cur_tokens += p_est
            cur_blocks += 1
    if cur_blocks > 0:
        chunks.append({
            "chunk_id": len(chunks) + 1,
            "start_char": cur_start,
            "end_char": cur_end,
            "estimated_tokens": cur_tokens,
            "block_count": cur_blocks,
        })

    return {
        "estimated_total_tokens": total_est,
        "estimation_kind": tok_kind,
        "response_token_limit": response_limit,
        "exceeds_single_response_budget": exceeds,
        "chunks": chunks,
    }


def detect_prompt_injection_blocks(pages: Sequence[PageLayout]) -> list[dict[str, Any]]:
    """Audit extracted text blocks for untrusted PDF-embedded prompt-injection patterns without altering content."""
    flagged: list[dict[str, Any]] = []
    for pg in pages:
        for blk in pg.blocks:
            if blk.role in ("running_header", "running_footer", "line_number", "margin_stamp") or blk.health_status == "corrupted":
                continue
            m = _PROMPT_INJECTION_RE.search(blk.text or "")
            if m:
                flagged.append({
                    "code": "prompt_injection_suspect",
                    "page": blk.page,
                    "physical_page_id": blk.physical_page_id,
                    "block_id": blk.block_id,
                    "bbox": [round(v, 2) for v in blk.bbox],
                    "extraction_method": blk.extraction_method,
                    "confidence": None,
                    "attempted_methods": [blk.extraction_method],
                    "resolved": False,
                    "detail": f"Detected untrusted instruction-like phrase in PDF text: {m.group(0)!r}",
                })
    return flagged


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".part", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _append_checkpoint(work_dir: Path | None, record: Mapping[str, Any]) -> None:
    if work_dir is None:
        return
    work_dir.mkdir(parents=True, exist_ok=True)
    cp_path = work_dir / "checkpoint.jsonl"
    with cp_path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _compute_content_sha256(payload: Mapping[str, Any]) -> str:
    stable = {
        "status": payload.get("status"),
        "pages": payload.get("pages"),
        "blocks": payload.get("blocks"),
        "noise_blocks": payload.get("noise_blocks"),
        "tables": payload.get("tables"),
        "stitched_tables": payload.get("stitched_tables"),
        "sections": payload.get("sections"),
        "uncertainty": payload.get("uncertainty"),
        "degradations": payload.get("degradations"),
        "markdown": payload.get("markdown"),
        "sources": payload.get("sources"),
        "relations": payload.get("relations"),
        "modifications": payload.get("modifications"),
        "answers": {m["field"]: payload.get(m["field"]) for m in payload.get("modifications", [])
                    if m.get("action") == "answer_from_evidence"},
    }
    raw = json.dumps(stable, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _md_anchor_block(block_id: str, page: int, pid: str, bbox: Sequence[float], *, method: str | None = None, status: str | None = None) -> str:
    b_str = ",".join(f"{float(v):.1f}" for v in bbox[:4])
    extra = f"method:{method}" if method else f"status:{status or 'unknown'}"
    return f"<!-- block:{block_id} page:{page} physical_page_id:{pid} bbox:{b_str} {extra} -->"


def _md_anchor_table(table_id: str, source_pages: Sequence[int]) -> str:
    p_str = f"{source_pages[0]}-{source_pages[-1]}" if len(source_pages) > 1 else str(source_pages[0])
    return f"<!-- block:{table_id} pages:{p_str} coordinate_space:PDF_TOP_LEFT_POINTS -->"


def _table_to_markdown(
    headers: Sequence[Sequence[str]],
    rows: Sequence[Sequence[str]],
    *,
    caption: str = "",
    provenance_tag: str = "",
) -> str:
    all_rows = list(headers) + list(rows)
    if not all_rows:
        return ""
    ncols = max(len(r) for r in all_rows)
    col_labels = _collapse_header_columns(headers, ncols) if headers else tuple(f"Col {i+1}" for i in range(ncols))

    def _esc(s: str | None) -> str:
        txt = (s or "").replace("\\", "\\\\").replace("|", "\\|").replace("\r\n", "\n").replace("\r", "\n")
        return re.sub(r"\s*\n\s*", "<br>", txt).strip()

    lines: list[str] = []
    if caption:
        lines.append(f"**{caption}** {provenance_tag}".strip())
    elif provenance_tag:
        lines.append(provenance_tag)
    lines.append("| " + " | ".join(_esc(h) or f"Col {i+1}" for i, h in enumerate(col_labels)) + " |")
    lines.append("| " + " | ".join("---" for _ in range(ncols)) + " |")
    data = rows if headers else all_rows
    for row in data:
        padded = list(row) + [""] * max(0, ncols - len(row))
        lines.append("| " + " | ".join(_esc(c) for c in padded[:ncols]) + " |")
    return "\n".join(lines)


def _mark_blocks_inside_tables(pages: Sequence[PageLayout]) -> tuple[PageLayout, ...]:
    """Tag raw text blocks enclosed inside detected table bounds as `role='table'` to avoid prose duplication."""
    out: list[PageLayout] = []
    protected_roles = frozenset({
        "caption", "footnote", "running_header", "running_footer", "line_number", "margin_stamp",
    })
    for pg in pages:
        if not pg.tables:
            out.append(pg)
            continue
        new_blocks: list[TextBlock] = []
        for blk in pg.blocks:
            if blk.role in protected_roles:
                new_blocks.append(blk)
                continue
            bw = max(1.0, blk.bbox[2] - blk.bbox[0])
            bh = max(1.0, blk.bbox[3] - blk.bbox[1])
            b_area = bw * bh
            inside_table = any(
                (_interval_overlap(blk.bbox[0], blk.bbox[2], tbl.bbox[0] - 2.0, tbl.bbox[2] + 2.0)
                 * _interval_overlap(blk.bbox[1], blk.bbox[3], tbl.bbox[1] - 2.0, tbl.bbox[3] + 2.0))
                / b_area >= 0.65
                for tbl in pg.tables
            )
            new_blocks.append(dataclasses.replace(blk, role="table") if inside_table else blk)
        out.append(dataclasses.replace(pg, blocks=tuple(new_blocks)))
    return tuple(out)


def _classify_page_content_axis(pg: PageLayout, ocr_by_page: Mapping[int, Sequence[OcrPage]]) -> tuple[str, tuple[str, ...], str]:
    """Classify per-page content axis (`NORMAL`, `PURE_SCAN`, `MIXED_SCAN`, etc.) and object tags."""
    emitted = [
        b for b in pg.blocks
        if b.role not in ("running_header", "running_footer", "line_number", "margin_stamp")
    ]
    healthy_chars = sum(len(re.sub(r"\s+", "", b.text)) for b in emitted if b.health_status != "corrupted")
    corrupt_blocks = sum(1 for b in emitted if b.health_status in ("corrupted", "warning"))
    has_ocr_ok = any(o.ok and o.text.strip() for o in ocr_by_page.get(pg.page, ()))

    tags: list[str] = []
    if pg.tables:
        tags.append("NATIVE_TABLE")
    for b in emitted:
        if b.role == "display_formula":
            tags.append("DISPLAY_FORMULA")
            break
    for b in emitted:
        if b.role == "caption" and _TABLE_LABEL_RE.search(b.text) and not pg.tables and pg.images:
            tags.append("IMAGE_TABLE")
            break
    if pg.images and healthy_chars < 20:
        tags.append("IMAGE_TEXT")

    if healthy_chars < 20 and pg.images:
        content_cls = "OCRED_SCAN" if has_ocr_ok else "PURE_SCAN"
    elif healthy_chars < 20 and not pg.images:
        content_cls = "EMPTY_OR_NONTEXT"
    elif corrupt_blocks > 0 or pg.font_risk >= 0.45:
        content_cls = "TEXT_LAYER_SUSPECT"
    elif pg.images and any(t in ("IMAGE_TABLE", "IMAGE_TEXT") for t in tags):
        content_cls = "MIXED_SCAN"
    else:
        content_cls = "NORMAL"

    cov = "completed" if content_cls == "NORMAL" else ("failed" if content_cls in ("PURE_SCAN", "EMPTY_OR_NONTEXT") and not has_ocr_ok else "partial")
    return content_cls, tuple(dict.fromkeys(tags)), cov


def run_parsing_pipeline_on_layouts(
    pages: Sequence[PageLayout],
    *,
    bookmarks: Sequence[tuple[str, int, int]] = (),
    pdf_path: Path | None = None,
    ocr_engine: OcrEngine | None = None,
    readability_status: str = "readable",
    readability_detail: str | None = None,
    preflight: PreflightReport | None = None,
    budget: DeadlineBudget | None = None,
    work_dir: Path | None = None,
    out_path: Path | None = None,
    md_out: Path | None = None,
    structure_out: Path | None = None,
    case_id: str = "",
    output_contract: Any = None,
) -> dict[str, Any]:
    """Run the pure deterministic parsing, stitching, health-check, and serialization pipeline."""
    active_budget = budget or DeadlineBudget()
    degradations: list[dict[str, Any]] = []
    modifications: list[dict[str, Any]] = []

    # 1. Noise classification, health scoring & table-region tagging
    localized = [_localize_glyph_faults(pg) for pg in pages]
    classified_pages = _mark_blocks_inside_tables(tuple(
        _assign_captions(_recover_borderless(pg)) for pg in classify_page_noise_and_roles(localized)
    ))

    # 2. Reading-order reconstruction per page (XY-Cut + ambiguity diagnostics)
    ordered_list: list[PageLayout] = []
    ambiguous_pages: list[int] = []
    for pg in classified_pages:
        ordered_blks, is_uncertain = xy_cut_order_with_diagnostics(pg.blocks, pg.width, pg.height)
        if is_uncertain:
            ambiguous_pages.append(pg.page)
        ordered_list.append(dataclasses.replace(pg, blocks=ordered_blks))
    ordered_pages = tuple(ordered_list)

    # 3. Identify unreliable regions (scanned pages, corrupted text blocks, image tables, complex formulas)
    unreliable_regions: list[dict[str, Any]] = []
    ocr_targets: list[tuple[int, BBox | None]] = []
    corrupted_count = 0

    for p_num in ambiguous_pages:
        pg_obj = next((p for p in ordered_pages if p.page == p_num), None)
        pid = pg_obj.physical_page_id if pg_obj else f"pdf-page-{p_num:06d}"
        unreliable_regions.append({
            "code": "reading_order_uncertain",
            "page": p_num,
            "physical_page_id": pid,
            "block_id": f"p{p_num}_page",
            "bbox": [0.0, 0.0, round(pg_obj.width, 2) if pg_obj else 1.0, round(pg_obj.height, 2) if pg_obj else 1.0],
            "extraction_method": pg_obj.extraction_method if pg_obj else "synthetic",
            "confidence": None,
            "attempted_methods": [pg_obj.extraction_method if pg_obj else "xy_cut"],
            "resolved": False,
            "detail": "Multi-column/overlapping blocks required tie-break fallback.",
        })

    for pg in ordered_pages:
        if pg.extraction_method == "pypdf_text":
            unreliable_regions.append({"code":"page_level_only", "page":pg.page,
                "physical_page_id":pg.physical_page_id, "block_id":f"p{pg.page}_page",
                "bbox":[0,0,pg.width,pg.height], "detail":"Only page-level text and location available."})
        used_caps = {t.caption_id for t in pg.tables}
        for b in pg.blocks:
            if b.role == "caption" and _TABLE_CAPTION_RE.match(b.text) and b.block_id not in used_caps:
                unreliable_regions.append({"code":"table_caption_unmatched", "page":pg.page,
                    "physical_page_id":pg.physical_page_id, "block_id":b.block_id,
                    "bbox":list(b.bbox), "detail":"No independent table matched this caption."})
        healthy_chars = sum(
            len(re.sub(r"\s+", "", b.text))
            for b in pg.blocks
            if b.role not in ("running_header", "running_footer", "line_number", "margin_stamp")
            and b.health_status != "corrupted"
        )
        if healthy_chars < 20 and pg.images:
            ocr_targets.append((pg.page, None))
            unreliable_regions.append({
                "code": "unreadable_scanned_no_ocr",
                "page": pg.page,
                "physical_page_id": pg.physical_page_id,
                "block_id": f"p{pg.page}_page",
                "bbox": [0.0, 0.0, round(pg.width, 2), round(pg.height, 2)],
                "extraction_method": pg.extraction_method,
                "confidence": None,
                "attempted_methods": [pg.extraction_method],
                "resolved": False,
                "detail": f"Low healthy text density ({healthy_chars} chars) with {len(pg.images)} embedded image(s).",
            })

        for blk in pg.blocks:
            if blk.health_status == "corrupted":
                corrupted_count += 1
                ocr_targets.append((pg.page, blk.bbox))
                unreliable_regions.append({
                    "code": "font_encoding_corrupted",
                    "page": blk.page,
                    "physical_page_id": blk.physical_page_id,
                    "block_id": blk.block_id,
                    "bbox": [round(v, 2) for v in blk.bbox],
                    "extraction_method": blk.extraction_method,
                    "confidence": None,
                    "attempted_methods": [blk.extraction_method],
                    "resolved": False,
                    "detail": blk.health_detail or "Encoding corruption detected.",
                })
            elif (
                blk.health_status == "warning"
                and blk.verification_state == "SUSPECT"
                and any(k in (blk.health_detail or "") for k in ("cid_tokens:", "pua_chars:", "replacement_fffd:", "control_chars:"))
            ):
                unreliable_regions.append({
                    "code": "partial_symbol_encoding_suspect",
                    "page": blk.page,
                    "physical_page_id": blk.physical_page_id,
                    "block_id": blk.block_id,
                    "bbox": [round(v, 2) for v in blk.bbox],
                    "extraction_method": blk.extraction_method,
                    "confidence": None,
                    "attempted_methods": [blk.extraction_method],
                    "resolved": False,
                    "detail": blk.health_detail or "Minor isolated glyph encoding defect.",
                })
            elif _PROMPT_INJECTION_RE.search(blk.text or ""):
                m_inj = _PROMPT_INJECTION_RE.search(blk.text or "")
                unreliable_regions.append({
                    "code": "prompt_injection_suspect",
                    "page": blk.page,
                    "physical_page_id": blk.physical_page_id,
                    "block_id": blk.block_id,
                    "bbox": [round(v, 2) for v in blk.bbox],
                    "extraction_method": blk.extraction_method,
                    "confidence": None,
                    "attempted_methods": [blk.extraction_method],
                    "resolved": False,
                    "detail": f"Untrusted instruction-like phrase preserved verbatim as data: {m_inj.group(0)!r}" if m_inj else "prompt_injection_suspect",
                })
            elif blk.role == "display_formula":
                unreliable_regions.append({
                    "code": "complex_formula_layout_uncertain",
                    "page": blk.page,
                    "physical_page_id": blk.physical_page_id,
                    "block_id": blk.block_id,
                    "bbox": [round(v, 2) for v in blk.bbox],
                    "extraction_method": blk.extraction_method,
                    "confidence": None,
                    "attempted_methods": [blk.extraction_method],
                    "resolved": False,
                    "detail": "2D display formula layout preserved with uncertainty notice.",
                })

        for blk in pg.blocks:
            if re.match(r"^(?:Eq(?:uation)?\.?|式)\s*\(?\d+", blk.text, re.I):
                for img in pg.images:
                    if (0 <= max(blk.bbox[1]-img.bbox[3], img.bbox[1]-blk.bbox[3]) <= 40 and
                            _interval_overlap(blk.bbox[0],blk.bbox[2],img.bbox[0],img.bbox[2]) > 0):
                        unreliable_regions.append({"code":"raster_formula_unparsed", "page":pg.page,
                            "physical_page_id":pg.physical_page_id, "block_id":img.image_id,
                            "bbox":list(img.bbox), "detail":"Possible image equation. Preserve its region for review."})
            if blk.role == "caption" and _TABLE_LABEL_RE.search(blk.text):
                for img in pg.images:
                    if _interval_overlap(blk.bbox[0], blk.bbox[2], img.bbox[0], img.bbox[2]) <= 0:
                        continue
                    if 0.0 <= (img.bbox[1] - blk.bbox[3]) <= 40.0 or 0.0 <= (blk.bbox[1] - img.bbox[3]) <= 40.0:
                        has_overlapping_table = any(
                            _interval_overlap(t.bbox[1], t.bbox[3], img.bbox[1], img.bbox[3]) > 10.0
                            and _interval_overlap(t.bbox[0],t.bbox[2],img.bbox[0],img.bbox[2]) > 10
                            for t in pg.tables
                        )
                        if not has_overlapping_table:
                            ocr_targets.append((pg.page, img.bbox))
                            unreliable_regions.append({
                                "code": "image_table_unparsed",
                                "page": pg.page,
                                "physical_page_id": pg.physical_page_id,
                                "block_id": img.image_id,
                                "bbox": [round(v, 2) for v in img.bbox],
                                "extraction_method": "embedded_raster",
                                "confidence": None,
                                "attempted_methods": ["embedded_raster"],
                                "resolved": False,
                                "detail": f"Raster image adjacent to table caption '{blk.text[:60]}' lacks vector cells.",
                            })

    # 4. Bounded selective OCR shadow pass
    ocr_results: tuple[OcrPage, ...] = ()
    if ocr_targets and pdf_path is not None and ocr_engine is not None and ocr_engine.is_available():
        ocr_results = run_selective_ocr_shadow(pdf_path, ocr_targets, engine=ocr_engine, budget=active_budget)
        recovered_keys: set[tuple[int, BBox | None]] = set()
        for oidx, ores in enumerate(ocr_results):
            if ores.failure_reason == "SKIPPED_BUDGET":
                degradations.append({
                    "code": "SKIPPED_BUDGET",
                    "scope": ores.physical_page_id or f"pdf-page-{ores.page:06d}",
                    "detail": "OCR skipped to preserve deadline finalization reserve.",
                })
            elif not ores.ok:
                degradations.append({
                    "code": "ocr_timeout" if ores.failure_reason == "ocr_timeout" else "ocr_failed",
                    "scope": ores.physical_page_id or f"pdf-page-{ores.page:06d}",
                    "detail": ores.failure_reason or "ocr_failed",
                })
            elif ores.text.strip():
                recovered_keys.add((ores.page, ores.region_bbox))
                unreliable_regions.append({
                    "code": "ocr_shadow_unverified",
                    "page": ores.page,
                    "physical_page_id": ores.physical_page_id or f"pdf-page-{ores.page:06d}",
                    "block_id": f"p{ores.page}_ocr{oidx}",
                    "bbox": [round(v, 2) for v in (ores.region_bbox or next((0.,0.,p.width,p.height) for p in ordered_pages if p.page==ores.page))],
                    "extraction_method": f"ocr_{'region' if ores.region_bbox else 'page'}",
                    "confidence": round(ores.confidence, 4),
                    "attempted_methods": [ores.engine_name],
                    "resolved": False,
                    "detail": f"Shadow OCR recovered {len(ores.text)} chars via {ores.engine_name} (promoted_to_verified=False).",
                })
        if recovered_keys:
            unreliable_regions = [
                ur for ur in unreliable_regions
                if not (
                    ur["code"] == "unreadable_scanned_no_ocr"
                    and (ur["page"], None) in recovered_keys
                )
            ]

    # 5. Hierarchical section tree
    section_index, ordered_pages = build_scientific_section_index(
        ordered_pages,
        bookmarks=bookmarks,
        corrupted_blocks=corrupted_count,
        ocr_pages_attempted=len(ocr_results),
    )

    # 6. Cross-page & same-page cross-column table stitching
    raw_page_tables = {}
    for pg in ordered_pages:
        safe_tables = []
        for t in pg.tables:
            def safe_text(text):
                return _BAD_CELL_RE.sub("[unreadable]", text or "")
            bad = [(i,j) for i,row in enumerate(t.cells) for j,value in enumerate(row)
                   if _BAD_CELL_RE.search(value or "")]
            if bad or _BAD_CELL_RE.search(t.caption):
                unreliable_regions.append({"code":"table_encoding_suspect","page":pg.page,
                    "physical_page_id":pg.physical_page_id,"block_id":f"p{pg.page}_t{t.table_index}",
                    "bbox":list(t.bbox),"cells":bad, "detail":"Unreadable symbols masked in table."})
                t = dataclasses.replace(t, cells=tuple(tuple(safe_text(x) for x in row) for row in t.cells),
                    spans=tuple(dataclasses.replace(sp,text=safe_text(sp.text)) for sp in t.spans),
                    caption=safe_text(t.caption))
            safe_tables.append(t)
        raw_page_tables[pg.page] = tuple(safe_tables)
    stitch_result = ScientificTableStitcher().stitch(raw_page_tables, section_index)

    for dec in stitch_result.low_confidence_candidates:
        unreliable_regions.append({
            "code": "table_stitch_low_confidence",
            "page": dec.next_page,
            "physical_page_id": dec.next_physical_page_id,
            "block_id": f"p{dec.prev_page}_t{dec.prev_table_index}_p{dec.next_page}_t{dec.next_table_index}",
            "bbox": [round(v, 2) for v in dec.next_bbox],
            "extraction_method": "table_stitcher",
            "confidence": None,
            "attempted_methods": ["table_stitcher"],
            "resolved": False,
            "detail": f"Table pair scored {dec.total_score}/8; kept separate.",
        })

    # 7. Assemble clean structured Markdown (with HTML-comment round-trip anchors), blocks, noise_blocks, tables, pages
    sources: list[dict[str, Any]] = []
    all_blocks_out: list[dict[str, Any]] = []
    noise_blocks_out: list[dict[str, Any]] = []
    footnotes_out: list[dict[str, Any]] = []
    captions_out: list[dict[str, Any]] = []
    formulas_out: list[dict[str, Any]] = []
    pages_meta_out: list[dict[str, Any]] = []
    md_parts: list[str] = []

    stitched_by_root = {(st.source_pages[0], st.snapshot.table_index): st for st in stitch_result.stitched_tables}
    ocr_by_page: dict[int, list[OcrPage]] = {}
    for ores in ocr_results:
        if ores.ok and ores.text.strip():
            ocr_by_page.setdefault(ores.page, []).append(ores)

    for pg in ordered_pages:
        content_cls, obj_tags, cov_status = _classify_page_content_axis(pg, ocr_by_page)
        pages_meta_out.append({
            "page": pg.page,
            "page_index": pg.page - 1,
            "physical_page_id": pg.physical_page_id,
            "pdf_object_id": pg.pdf_object_id or pg.physical_page_id,
            "printed_page_label": pg.printed_page_label,
            "page_rect": [0.0, 0.0, round(pg.width, 2), round(pg.height, 2)],
            "rotation": pg.rotation,
            "extraction_method": pg.extraction_method,
            "images": [{"image_id": im.image_id, "bbox": list(im.bbox)} for im in pg.images],
            "content_class": content_cls,
            "object_tags": list(obj_tags),
            "coverage_status": cov_status,
        })
        _append_checkpoint(work_dir, {"page": pg.page, "physical_page_id": pg.physical_page_id, "coverage_status": cov_status, "content_class": content_cls})

        page_alerts = [
            ur for ur in unreliable_regions
            if ur["page"] == pg.page and ur["code"] in ("unreadable_scanned_no_ocr", "image_table_unparsed", "raster_formula_unparsed")
        ]
        page_tbls = stitch_result.page_tables.get(pg.page, ())
        tbl_by_idx = {t.table_index: t for t in page_tbls}

        render_stream_inputs: list[TextBlock] = []
        page_emit_order = 0
        for blk in pg.blocks:
            if blk.role in ("running_header", "running_footer", "line_number", "margin_stamp"):
                noise_blocks_out.append(blk.to_dict())
                continue
            if blk.role == "table":
                if blk.health_status == "corrupted":
                    bdict = blk.to_dict()
                    bdict["reading_order"] = page_emit_order
                    page_emit_order += 1
                    all_blocks_out.append(bdict)
                    sources.append({k: bdict[k] for k in ("page","physical_page_id","block_id","section_path","bbox","extraction_method","confidence")})
                    anchor = _md_anchor_block(blk.block_id, blk.page, blk.physical_page_id, bdict["bbox"], status="font_encoding_corrupted")
                    md_parts.append(
                        f"{anchor}\n> [!WARNING] Unreliable region `{blk.block_id}` on p.{blk.page} "
                        f"(`font_encoding_corrupted`, bbox={tuple(bdict['bbox'])}): {blk.health_detail}."
                    )
                continue
            render_stream_inputs.append(blk)

        for tbl in page_tbls:
            render_stream_inputs.append(
                TextBlock(
                    block_id=f"__tbl__{tbl.table_index}",
                    page=pg.page,
                    physical_page_id=tbl.physical_page_id,
                    bbox=tbl.bbox,
                    text="",
                    role="__table_anchor__",
                )
            )

        ordered_render = xy_cut_order(render_stream_inputs, pg.width, pg.height)
        for item in ordered_render:
            if item.role == "__table_anchor__":
                tidx = int(item.block_id.split("__")[-1])
                tbl = tbl_by_idx[tidx]
                st = stitched_by_root.get((pg.page, tbl.table_index))
                if st is not None:
                    t_id = st.table_id
                    src_pgs = st.source_pages
                    hdrs = st.header_rows
                    data_rows = st.snapshot.cells[len(st.header_rows):]
                    spans = st.snapshot.spans
                    cap_raw = st.inherited_basis.caption or tbl.caption
                    prov_tag = f"[pages {st.source_pages[0]}..{st.source_pages[-1]} | {t_id}]"
                else:
                    t_id = f"p{tbl.page}_t{tbl.table_index}"
                    src_pgs = (tbl.page,)
                    eff = _effective_column_indices(tbl)
                    hdrs, data_rows, _ = _extract_header_and_data_rows(tbl, eff)
                    spans = tbl.spans
                    cap_raw = tbl.caption
                    prov_tag = f"[p.{tbl.page} | t{tbl.table_index}]"

                cap_txt = "" if tbl.caption_id or (md_parts and cap_raw and cap_raw in md_parts[-1]) else cap_raw
                t_anchor = _md_anchor_table(t_id, src_pgs)
                is_complex = bool(spans) or len(hdrs) > 1
                if is_complex:
                    html_tbl = _table_to_html(hdrs, data_rows, spans=spans)
                    cap_hdr = f"**{cap_txt}** {prov_tag}\n\n" if cap_txt else f"{prov_tag}\n\n"
                    md_parts.append(f"{t_anchor}\n{cap_hdr}{html_tbl}")
                else:
                    md_parts.append(f"{t_anchor}\n{_table_to_markdown(hdrs, data_rows, caption=cap_txt, provenance_tag=prov_tag)}")
                continue

            bdict = item.to_dict()
            bdict["reading_order"] = page_emit_order
            page_emit_order += 1
            all_blocks_out.append(bdict)
            sources.append({
                "page": item.page,
                "physical_page_id": item.physical_page_id,
                "block_id": item.block_id,
                "section_path": list(item.section_path),
                "bbox": bdict["bbox"],
                "extraction_method": item.extraction_method,
                "confidence": bdict["confidence"],
            })
            if item.role == "footnote":
                footnotes_out.append(bdict)
            elif item.role == "caption":
                captions_out.append(bdict)
            elif item.role == "display_formula":
                formulas_out.append(bdict)

            if item.health_status == "corrupted":
                anchor = _md_anchor_block(item.block_id, item.page, item.physical_page_id, bdict["bbox"], status="font_encoding_corrupted")
                md_parts.append(
                    f"{anchor}\n> [!WARNING] Unreliable region `{item.block_id}` on p.{item.page} "
                    f"(`font_encoding_corrupted`, bbox={tuple(bdict['bbox'])}): {item.health_detail}."
                )
            elif item.role in ("title", "heading"):
                anchor = _md_anchor_block(item.block_id, item.page, item.physical_page_id, bdict["bbox"], method=item.extraction_method)
                lvl = 1 if item.role == "title" else min(4, max(1, len(item.section_path)))
                clean_heading = re.sub(r"\s+", " ", item.text).strip()
                md_parts.append(f"{anchor}\n{'#' * lvl} {clean_heading}")
            elif item.role == "footnote":
                anchor = _md_anchor_block(item.block_id, item.page, item.physical_page_id, bdict["bbox"], method=item.extraction_method)
                md_parts.append(f"{anchor}\n> [Footnote | p.{item.page} | {item.block_id}] {item.text.strip()}")
            elif item.role == "display_formula":
                anchor = _md_anchor_block(item.block_id, item.page, item.physical_page_id, bdict["bbox"], status="complex_formula_layout_uncertain")
                md_parts.append(f"{anchor}\n$$\n{item.text.strip()}\n$$")
            else:
                anchor = _md_anchor_block(item.block_id, item.page, item.physical_page_id, bdict["bbox"], method=item.extraction_method)
                md_parts.append(f"{anchor}\n{item.text.strip()}")

        for alert in page_alerts:
            anchor = _md_anchor_block(alert["block_id"], alert["page"], alert["physical_page_id"], alert["bbox"], status=alert["code"])
            md_parts.append(
                f"{anchor}\n> [!WARNING] Unreliable region `{alert['block_id']}` on p.{alert['page']} "
                f"(`{alert['code']}`, bbox={tuple(alert['bbox'])}): {alert['detail']}"
            )
        for ores in ocr_by_page.get(pg.page, []):
            clean_ocr = re.sub(r"\s+", " ", ores.text).strip()
            ob_id = f"p{ores.page}_ocr{ocr_results.index(ores)}"
            ob_box = ores.region_bbox or (0.0, 0.0, pg.width, pg.height)
            anchor = _md_anchor_block(ob_id, ores.page, ores.physical_page_id or pg.physical_page_id, ob_box, status="ocr_shadow_unverified")
            md_parts.append(
                f"{anchor}\n> [!NOTE] OCR Shadow (unverified, engine={ores.engine_name}, conf={ores.confidence:.2f}, p.{ores.page}):\n"
                f"> {clean_ocr}"
            )

    tables_out: list[dict[str, Any]] = []
    for pg in ordered_pages:
        for tbl in stitch_result.page_tables.get(pg.page, ()):
            st = stitched_by_root.get((pg.page, tbl.table_index))
            if st is not None:
                tables_out.append(st.to_dict())
            else:
                eff = _effective_column_indices(tbl)
                hdrs, data_rows, _ = _extract_header_and_data_rows(tbl, eff)
                all_tbl_cells = list(hdrs) + list(data_rows)
                all_tbl_boxes = [
                    tuple(tbl.cell_boxes[r][c] if r < len(tbl.cell_boxes) and c < len(tbl.cell_boxes[r]) else None for c in eff)
                    for r in range(len(tbl.cells))
                ]
                cells_matrix, span_unresolved = build_table_cell_matrix(
                    all_tbl_cells, all_tbl_boxes, len(hdrs), tbl.page, tbl.physical_page_id,
                    spans=tbl.spans, table_bbox=tbl.bbox,
                )
                tables_out.append({
                    "table_id": f"p{tbl.page}_t{tbl.table_index}",
                    "source_pages": [tbl.page],
                    "physical_anchors": [{
                        "page": tbl.page,
                        "physical_page_id": tbl.physical_page_id,
                        "table_index": tbl.table_index,
                        "bbox": [round(v, 2) for v in tbl.bbox],
                    }],
                    "caption": tbl.caption,
                    "header_rows": [list(r) for r in hdrs],
                    "rows": [list(r) for r in data_rows],
                    "cells": cells_matrix,
                    "spans": [s.to_dict() for s in tbl.spans],
                    "span_unresolved": span_unresolved,
                    "html": _table_to_html(hdrs, data_rows, spans=tbl.spans),
                    "extraction_method": tbl.extraction_method,
                })

    if readability_status == "owner_restricted_opened":
        unreliable_regions.append({
            "code": "owner_restricted_opened",
            "page": 1,
            "physical_page_id": ordered_pages[0].physical_page_id if ordered_pages else "pdf-page-000001",
            "block_id": "document",
            "bbox": [0.0, 0.0, 1.0, 1.0],
            "extraction_method": "permission_probe",
            "confidence": None,
            "attempted_methods": ["permission_probe"],
            "resolved": True,
            "detail": readability_detail or "Owner-restricted PDF authenticated with empty password.",
        })

    if not all_blocks_out and not tables_out:
        doc_status = "no_verified_findings" if not ocr_by_page else "partial_with_ocr_shadow"
    elif degradations or unreliable_regions:
        doc_status = "partial_with_honest_annotations"
    else:
        doc_status = "ok"

    markdown_text = "\n\n".join(part for part in md_parts if part.strip())
    uncertainty_out = [
        {
            "code": ur["code"],
            "page": ur["page"],
            "physical_page_id": ur["physical_page_id"],
            "block_id": ur["block_id"],
            "bbox": ur["bbox"],
            "attempted_methods": ur.get("attempted_methods", [ur.get("extraction_method", "unknown")]),
            "resolved": ur.get("resolved", False),
            "reason": ur["detail"],
        }
        for ur in unreliable_regions
    ]

    table_ids = {(a["page"], a["table_index"]): t["table_id"]
                 for t in tables_out for a in t["physical_anchors"]}
    relations_out = list(build_document_relations(ordered_pages, table_ids))
    pages_completed = sum(1 for pm in pages_meta_out if pm["coverage_status"] == "completed")
    pages_partial = sum(1 for pm in pages_meta_out if pm["coverage_status"] == "partial")
    pages_failed = sum(1 for pm in pages_meta_out if pm["coverage_status"] == "failed")

    doc_sources = []
    if pdf_path is not None:
        doc_sources.append({
            "source_id": "src-001",
            "path": str(pdf_path),
            "sha256": preflight.sha256 if preflight else (_file_sha256(pdf_path) if pdf_path.is_file() else ""),
            "page_count": len(ordered_pages),
        })

    result: dict[str, Any] = {
        "case_id": case_id,
        "status": doc_status,
        "document_sources": doc_sources,
        "sources": sources,
        "artifacts": {
            "result": str(out_path) if out_path else None,
            "markdown": str(md_out) if md_out else None,
            "structure": str(structure_out) if structure_out else None,
        },
        "coverage": {
            "pages_total": len(ordered_pages),
            "pages_completed": pages_completed,
            "pages_partial": pages_partial,
            "pages_failed": pages_failed,
        },
        "uncertainty": uncertainty_out,
        "unreliable_regions": unreliable_regions,
        "degradations": degradations,
        "modifications": modifications,
        "preflight": preflight.to_dict() if preflight else None,
        "scan_coverage": {**dataclasses.asdict(section_index.coverage),
                          "failed_pages": [pg["page"] for pg in pages_meta_out if pg["coverage_status"] == "failed"],
                          "ocr_pages_attempted": len({o.page for o in ocr_results if o.adapter_invoked})},
        "pages": pages_meta_out,
        "sections": [e.to_dict() for e in section_index.entries],
        "blocks": all_blocks_out,
        "noise_blocks": noise_blocks_out,
        "tables": tables_out,
        "stitched_tables": [st.to_dict() for st in stitch_result.stitched_tables],
        "stitch_decisions": [d.to_dict() for d in stitch_result.decisions],
        "footnotes": footnotes_out,
        "captions": captions_out,
        "formulas": formulas_out,
        "relations": relations_out,
        "ocr_shadow": [r.to_dict() for r in ocr_results],
        "markdown": markdown_text,
    }
    result = apply_output_contract(result, output_contract)
    result["execution"] = {
        "model_requests": 0,
        "elapsed_seconds": round(active_budget.elapsed(), 4),
        "thresholds_snapshot": dict(FROZEN_THRESHOLDS),
        "token_budget": build_token_budget_plan(markdown_text),
        "config_hash": hashlib.sha256(
            json.dumps(FROZEN_THRESHOLDS, sort_keys=True).encode("utf-8")
        ).hexdigest(),
        "content_sha256": _compute_content_sha256(result),
    }
    return result


def build_structure_payload(result: Mapping[str, Any]) -> dict[str, Any]:
    """Extract canonical §8.2 `structure.json` payload from pipeline result."""
    return {
        "coordinate_space": "PDF_TOP_LEFT_POINTS",
        "pages": result.get("pages", []),
        "blocks": result.get("blocks", []),
        "noise_blocks": result.get("noise_blocks", []),
        "tables": result.get("tables", []),
        "sections": result.get("sections", []),
        "relations": result.get("relations", []),
        "ocr_shadow": result.get("ocr_shadow", []),
    }


def apply_output_contract(result: dict[str, Any], output_contract: Any) -> dict[str, Any]:
    return contract.apply(result, output_contract)


def parse_pdf_file(
    pdf_path: Path | str,
    *,
    case_id: str = "",
    output_contract: Any = None,
    enable_ocr: bool = True,
    backend: str = "auto",
    password: str = "",
    soft_timeout: float = DEFAULT_SOFT_DEADLINE_SECONDS,
    hard_timeout: float = DEFAULT_HARD_DEADLINE_SECONDS,
    work_dir: Path | None = None,
    out_path: Path | None = None,
    md_out: Path | None = None,
    structure_out: Path | None = None,
) -> dict[str, Any]:
    """Parse a PDF file end-to-end with single-open preflight, deadline budget, and honest reporting."""
    pdf_path = Path(pdf_path)
    budget = DeadlineBudget(soft_seconds=soft_timeout, hard_seconds=hard_timeout)
    pf, font_risks, pre_bookmarks = _inspect_pdf_document_once(pdf_path, password=password)
    if pf.auth_status in ("CORRUPT_PDF", "PASSWORD_REQUIRED", "PASSWORD_INVALID", "UNSUPPORTED_ENCRYPTION") or pf.extract_permission == "DENIED":
        fail_status = pf.legacy_status
        fail_code = "permission_denied" if pf.extract_permission == "DENIED" and pf.auth_status.startswith("UNLOCKED") else fail_status
        anchor = _md_anchor_block("document", 1, "pdf-page-000001", [0.0, 0.0, 1.0, 1.0], status=fail_code)
        result: dict[str, Any] = {
            "case_id": case_id,
            "status": fail_status,
            "document_sources": [{"source_id": "src-001", "path": str(pdf_path), "sha256": pf.sha256, "page_count": pf.page_count}],
            "sources": [],
            "artifacts": {
                "result": str(out_path) if out_path else None,
                "markdown": str(md_out) if md_out else None,
                "structure": str(structure_out) if structure_out else None,
            },
            "coverage": {"pages_total": pf.page_count, "pages_completed": 0, "pages_partial": 0, "pages_failed": pf.page_count or 1},
            "uncertainty": [{
                "code": fail_code,
                "page": 1,
                "physical_page_id": "pdf-page-000001",
                "block_id": "document",
                "bbox": [0.0, 0.0, 1.0, 1.0],
                "attempted_methods": ["preflight_pdf"],
                "resolved": False,
                "reason": pf.detail or fail_code,
            }],
            "unreliable_regions": [{
                "code": fail_code,
                "page": 1,
                "physical_page_id": "pdf-page-000001",
                "block_id": "document",
                "bbox": [0.0, 0.0, 1.0, 1.0],
                "extraction_method": "preflight_pdf",
                "confidence": None,
                "detail": pf.detail or fail_code,
            }],
            "degradations": [{"code": pf.auth_status, "scope": "document", "detail": pf.detail or fail_code}],
            "modifications": [],
            "preflight": pf.to_dict(),
            "scan_coverage": {"total_pages": pf.page_count, "scanned_pages": 0, "failed_pages": list(range(1, (pf.page_count or 1) + 1)), "corrupted_blocks": 0, "ocr_pages_attempted": 0},
            "pages": [],
            "sections": [],
            "blocks": [],
            "noise_blocks": [],
            "tables": [],
            "stitched_tables": [],
            "stitch_decisions": [],
            "footnotes": [],
            "captions": [],
            "formulas": [],
            "relations": [],
            "ocr_shadow": [],
            "markdown": f"{anchor}\n> [!CAUTION] Document cannot be parsed (`{fail_code}`): {pf.detail or fail_code}.",
        }
        result = apply_output_contract(result, output_contract)
        result["execution"] = {
            "model_requests": 0,
            "elapsed_seconds": round(budget.elapsed(), 4),
            "thresholds_snapshot": dict(FROZEN_THRESHOLDS),
            "token_budget": build_token_budget_plan(result.get("markdown", "")),
            "config_hash": hashlib.sha256(json.dumps(FROZEN_THRESHOLDS, sort_keys=True).encode("utf-8")).hexdigest(),
            "content_sha256": _compute_content_sha256(result),
        }
        return result

    failures = []
    if budget.remaining_hard() <= 0:
        raise TimeoutError("hard_timeout")
    pages, bookmarks = extract_pdf_pages(
        pdf_path,
        password=password,
        precomputed_font_risks=font_risks,
        precomputed_bookmarks=pre_bookmarks, backend=backend, failures=failures,
    )
    ocr_engine: OcrEngine | None = None
    if enable_ocr and pf.extract_permission == "ALLOWED" and pf.render_permission != "DENIED":
        ocr_engine, _ = detect_offline_ocr_engine()
        if isinstance(ocr_engine, (TesseractOcrEngine, RapidOcrEngine)):
            ocr_engine._password = password

    result = run_parsing_pipeline_on_layouts(
        pages,
        bookmarks=bookmarks,
        pdf_path=pdf_path,
        ocr_engine=ocr_engine,
        readability_status=pf.legacy_status,
        readability_detail=pf.detail,
        preflight=pf,
        budget=budget,
        work_dir=work_dir,
        out_path=out_path,
        md_out=md_out,
        structure_out=structure_out,
        case_id=case_id,
        output_contract=output_contract,
    )
    result["execution"].update(backend_requested=backend, backend_failures=failures,
        backend=pages[0].extraction_method if pages else "none")
    return result


def _resolve_pdf_from_case(case_data: Mapping[str, Any], case_path: Path) -> Path:
    for key in ("pdf_path", "pdf", "input_pdf", "document_path", "file_path", "input_file"):
        val = case_data.get(key)
        if isinstance(val, str) and val.strip():
            p = Path(val)
            return p if p.is_absolute() else (case_path.parent / p)
    candidates = set()
    for list_key in ("files", "attachments", "inputs"):
        items = case_data.get(list_key)
        if isinstance(items, Mapping):
            items = list(items.values())
        if isinstance(items, list):
            for item in items:
                cand = item.get("path") if isinstance(item, Mapping) else (item if isinstance(item, str) else None)
                if isinstance(cand, str) and cand.lower().endswith(".pdf"):
                    p = Path(cand)
                    candidates.add(p if p.is_absolute() else (case_path.parent / p))
    if not candidates:
        candidates.update(p for p in case_path.parent.iterdir() if p.is_file() and p.suffix.lower() == ".pdf")
    if len(candidates) == 1:
        return next(iter(candidates))
    raise ValueError("ambiguous_pdf_input" if candidates else "missing_pdf_input")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Deterministic Scientific PDF Parser (v2)")
    parser.add_argument("--pdf", type=Path, help="Input PDF file path")
    parser.add_argument("--case", type=Path, help="Input Harbor case.json path")
    parser.add_argument("--out", type=Path, help="Output result JSON path")
    parser.add_argument("--md-out", type=Path, help="Optional Markdown output path")
    parser.add_argument("--structure-out", type=Path, help="Optional structure.json output path")
    parser.add_argument("--work-dir", type=Path, help="Optional scratch directory for checkpoint.jsonl")
    parser.add_argument("--password", default="", help="Optional PDF open password")
    parser.add_argument("--soft-timeout", type=float, default=DEFAULT_SOFT_DEADLINE_SECONDS, help="Soft budget in seconds")
    parser.add_argument("--hard-timeout", type=float, default=DEFAULT_HARD_DEADLINE_SECONDS, help="Hard budget in seconds")
    parser.add_argument("--no-ocr", action="store_true", help="Disable selective offline OCR")
    parser.add_argument("--backend", choices=("auto", "pdfplumber", "fitz", "pypdf"), default="auto")
    parser.add_argument("--verify", action="store_true", help="Read back and validate the delivered files")
    parser.add_argument("--brief", action="store_true", help="Verify and emit a bounded action receipt")
    parser.add_argument("--answers", type=Path, help="JSON mapping from requested fields to {value,evidence,reason}")
    parser.add_argument("--probe", action="store_true", help="Print environment capability probe JSON and exit")
    args = parser.parse_args(argv)

    if args.probe:
        print(json.dumps(probe_environment(), ensure_ascii=False, indent=2))
        return 0
    if args.out is None:
        parser.error("--out is required unless --probe is set.")

    if args.work_dir:
        args.structure_out = args.structure_out or args.work_dir / "structure.json"
        args.md_out = args.md_out or args.work_dir / "parsed.md"
    case = {}
    try:
        if args.case:
            case = json.loads(args.case.read_text(encoding="utf-8-sig"))
        path = args.pdf or (_resolve_pdf_from_case(case, args.case) if args.case else None)
        outputs = [p.resolve() for p in (args.out, args.md_out, args.structure_out) if p]
        if (len(outputs) != len(set(outputs)) or
                any(p and p.resolve() in outputs for p in (path, args.case, args.answers))):
            parser.error("Input and output files must be distinct")
        if not path or not path.is_file():
            raise ValueError("missing_pdf_input")
        # CLI isolation also limits native extraction and OCR, not just Python loops.
        if argv is None and os.environ.get("SCI_PDF_WORKER") != "1":
            if args.hard_timeout <= 0:
                raise TimeoutError("deadline")
            proc = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), *sys.argv[1:]],
                                  env={**os.environ, "SCI_PDF_WORKER":"1"}, timeout=args.hard_timeout)
            if proc.returncode not in (0, 1, 2):
                raise RuntimeError("worker_exit")
            return proc.returncode
        if args.work_dir:
            _atomic_write_text(args.work_dir / "checkpoint.jsonl", "")
        requested = case.get("output_contract")
        result = parse_pdf_file(path, case_id=case.get("case_id", ""), backend=args.backend,
            enable_ocr=not args.no_ocr, password=args.password,
            soft_timeout=args.soft_timeout, hard_timeout=args.hard_timeout,
            work_dir=args.work_dir, out_path=args.out, md_out=args.md_out, structure_out=args.structure_out)
        answers = json.loads(args.answers.read_text(encoding="utf-8-sig")) if args.answers else {}
        if not isinstance(answers, dict):
            raise ValueError("invalid_answer_mapping")
        unknown = set(answers) - set(contract.fields(requested))
        reserved = set(answers) & set(result)
        if unknown or reserved:
            raise ValueError("invalid_answer_fields:" + ",".join(sorted(unknown | reserved))[:120])
        contract.apply(result, requested, answers)
        result["execution"]["content_sha256"] = _compute_content_sha256(result)
        return _deliver(args, case, result)
    except Exception as exc:
        timed_out = isinstance(exc, (subprocess.TimeoutExpired, TimeoutError))
        issue = "SKIPPED_BUDGET" if timed_out else type(exc).__name__
        if isinstance(exc, ValueError) and str(exc).startswith(("missing_pdf", "ambiguous_pdf", "invalid_answer")):
            issue = str(exc)
        # Never leave a stale successful result from an earlier attempt.
        case = case if isinstance(case, dict) else {}
        result = run_parsing_pipeline_on_layouts([], case_id=case.get("case_id",""))
        result["status"] = "skipped_budget" if timed_out else "input_or_backend_error"
        result["uncertainty"].append({"code":issue,"block_id":"document","resolved":False,
                                      "reason":"No reliable extraction completed"})
        result["degradations"].append({"scope":"document","code":issue})
        try:
            contract.apply(result, case.get("output_contract"))
        except (TypeError, ValueError, AttributeError):
            pass
        result["execution"]["content_sha256"] = _compute_content_sha256(result)
        try:
            delivered = contract.project(result, case.get("output_contract"))
        except (TypeError, ValueError, AttributeError):
            delivered = result
        _atomic_write_text(args.out, json.dumps(delivered, ensure_ascii=False, indent=2))
        print(json.dumps({"written":True, "verified":False, "status":result["status"],
                          "blocking":[issue], "next_action":"FINAL_LIMITED" if timed_out else "REPAIR"}))
        return 2



def _deliver(args, case, result):
    if __package__:
        from .verify_parse import verify_result_payload
    else:
        from verify_parse import verify_result_payload
    spec = case.get("output_contract")
    closed = contract.schema(spec).get("additionalProperties") is False
    if closed and not args.structure_out:
        args.structure_out = args.out.with_suffix(".structure.json")
    if args.md_out:
        _atomic_write_text(args.md_out, result["markdown"])
    if args.structure_out:
        struct = build_structure_payload(result)
        if closed:
            struct["canonical"] = result
        _atomic_write_text(args.structure_out, json.dumps(struct, ensure_ascii=False, indent=2))
    _atomic_write_text(args.out, json.dumps(contract.project(result, spec), ensure_ascii=False, indent=2))
    if not (args.verify or args.brief):
        return 0
    saved = json.loads(args.out.read_text(encoding="utf8"))
    ok, errors, warnings = verify_result_payload(saved, case_data=case,
        markdown=args.md_out.read_text(encoding="utf8") if args.md_out else None,
        structure=json.loads(args.structure_out.read_text(encoding="utf8")) if args.structure_out else None)
    pending = result["contract_validation"]["pending_fields"]
    limited = result["status"] not in ("ok", "partial_with_honest_annotations", "partial_with_ocr_shadow")
    if limited:
        action = "FINAL_LIMITED"
    elif pending and all(e.startswith(("pending_answer:", "wrong_type:", "missing_field:", "invalid_length:",
                                      "invalid_choice:", "out_of_range:")) for e in errors):
        action = "PATCH"
    else:
        action = "FINAL" if ok else "REPAIR"
    receipt = {"written":True, "verified":ok, "status":result["status"], "next_action":action,
               "backend":result["execution"].get("backend"), "pages":len(result["pages"]),
               "tables":len(result["tables"]), "sections":len(result["sections"]),
               "pending_fields":pending[:10], "blocking":[e[:140] for e in errors[:3]],
               "warning_counts":dict(Counter(u["code"] for u in result["uncertainty"]))}
    if action == "PATCH":
        receipt["table_index"] = [[t["table_id"], t["caption"][:64]] for t in result["tables"][:8]]
        receipt["evidence_file"] = str(args.structure_out or args.out)
    if not args.brief:
        receipt.update(errors=errors, warnings=warnings)
    print(json.dumps(receipt, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
