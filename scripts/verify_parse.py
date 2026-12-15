#!/usr/bin/env python3
"""Deterministic output contract verifier and submission package preflight checker.

Pure Python standard library only. Supports:
1. Result & contract verification: `verify_parse.py --result result.json [--case case.json]`
2. Submission package preflight:  `verify_parse.py --preflight /path/to/skill-repo`
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

if __package__:
    from . import output_contract as contract
    from . import parse_scientific_pdf as parsing
else:
    import output_contract as contract
    import parse_scientific_pdf as parsing

MAX_FILES = 50
MAX_FILE_BYTES = 500 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024
MAX_MODEL_REQUESTS = parsing.MAX_MODEL_REQUESTS

_IGNORED_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", ".tmp"})
_FORBIDDEN_BINARY_EXTS = frozenset({
    ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tiff",
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".pyc", ".pyo", ".exe", ".dll", ".so", ".dylib", ".bin",
    ".whl", ".onnx", ".pt", ".pth", ".safetensors", ".db", ".sqlite",
})

_CID_RE = re.compile(r"\(cid:\d+\)|/gid\d+")
_MD_ANCHOR_RE = re.compile(r"<!--\s*block:([^\s>]+)[^>]*-->")

# Construct secret patterns dynamically so this file does not self-match during preflight scans.
_SECRET_PATTERNS = (
    ("github_token", re.compile(r"\b(?:gh" + r"p_|github_" + r"pat_)[A-Za-z0-9_]{10,}")),
    ("openai_or_anthropic_key", re.compile(r"\bsk-(?:proj-|ant-)[A-Za-z0-9_\-]{12,}")),
    ("google_api_key", re.compile(r"\bAI" + r"za[0-9A-Za-z_\-]{20,}")),
    ("aws_access_key", re.compile(r"\bAK" + r"IA[0-9A-Z]{16}\b")),
    ("private_key_block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE" + r" KEY-----")),
)


def _has_encoding_corruption(text: str) -> bool:
    if not text:
        return False
    if "\ufffd" in text or _CID_RE.search(text):
        return True
    for ch in text:
        cp = ord(ch)
        if 0xE000 <= cp <= 0xF8FF or 0xF0000 <= cp <= 0xFFFFD or 0x100000 <= cp <= 0x10FFFD:
            return True
        if (cp < 32 and ch not in ("\t", "\n", "\r")) or cp == 0x7F:
            return True
    return False


def _valid_bbox(bbox: Any, *, page_rect: Sequence[float] | None = None) -> bool:
    if not isinstance(bbox, Sequence) or isinstance(bbox, (str, bytes)) or len(bbox) != 4:
        return False
    try:
        x0, y0, x1, y1 = float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])
    except (TypeError, ValueError):
        return False
    if not all(math.isfinite(v) for v in (x0, y0, x1, y1)):
        return False
    if not (x1 > x0 and y1 > y0):
        return False
    if page_rect is not None and len(page_rect) == 4:
        pw, ph = float(page_rect[2]), float(page_rect[3])
        tol = 4.0
        if x0 < -tol or y0 < -tol or x1 > pw + tol or y1 > ph + tol:
            return False
    return True


def verify_result_payload(result, *, case_data=None, structure=None, markdown=None):
    try:
        return _verify(result, case_data=case_data, structure=structure, markdown=markdown)
    except (KeyError, TypeError, ValueError, AttributeError, IndexError, OverflowError) as exc:
        return False, [f"invalid_payload:{type(exc).__name__}:{str(exc)[:120]}"], []


def _verify(
    result: Mapping[str, Any],
    *,
    case_data: Mapping[str, Any] | None = None,
    structure: Mapping[str, Any] | None = None,
    markdown: str | None = None,
) -> tuple[bool, list[str], list[str]]:
    """Verify parsed result JSON against Harbor contract, provenance, health, and anchor invariants."""
    errors: list[str] = []
    warnings: list[str] = []

    output_contract = (case_data or {}).get("output_contract")
    if contract.schema(output_contract).get("additionalProperties") is False:
        if not structure or "canonical" not in structure:
            return False, ["closed_contract_requires_canonical_structure"], []
        canonical = structure["canonical"]
        if result != contract.project(canonical, output_contract):
            errors.append("contract_projection_mismatch")
        result = canonical
    for req_field in ("case_id", "status", "sources", "uncertainty", "modifications", "execution",
                      "markdown", "pages", "blocks", "tables", "coverage"):
        if req_field not in result:
            errors.append(f"missing_required_field:{req_field}")
    if case_data is not None:
        if result.get("case_id") != case_data.get("case_id", ""):
            errors.append("case_id_mismatch")
        errors.extend(contract.check(result, output_contract))
    for field in result.get("contract_validation", {}).get("pending_fields", []):
        errors.append("pending_answer:/" + field)
    if result.get("modifications"):
        allowed = contract.evidence_ids(result)
        for change in result["modifications"]:
            if change.get("action") == "answer_from_evidence":
                refs = change.get("evidence", [])
                if not refs or any(i not in allowed for i in refs) or change.get("field") not in result:
                    errors.append("invalid_answer_evidence")
    if structure is not None:
        for k, value in parsing.build_structure_payload(result).items():
            if structure.get(k) != value:
                errors.append("structure_mismatch:" + k)
    if markdown is not None and markdown != result.get("markdown"):
        errors.append("markdown_mismatch")
    for name in ("blocks", "pages", "sources", "tables", "uncertainty", "modifications"):
        if not isinstance(result.get(name), list) or any(not isinstance(el, Mapping) for el in result[name]):
            errors.append(f"invalid_collection:{name}")
    struct_src = result
    pages_list = struct_src.get("pages", [])
    page_rects: dict[int, Sequence[float]] = {}
    if isinstance(pages_list, list) and pages_list:
        seen_pages: set[int] = set()
        for pg_meta in pages_list:
            if not isinstance(pg_meta, Mapping):
                continue
            p_num = pg_meta.get("page")
            if not isinstance(p_num, int) or p_num < 1:
                errors.append(f"invalid_page_entry:{p_num}")
                continue
            if p_num in seen_pages:
                errors.append(f"duplicate_page_entry:{p_num}")
            seen_pages.add(p_num)
            rect = pg_meta.get("page_rect")
            if isinstance(rect, Sequence) and len(rect) == 4:
                page_rects[p_num] = rect
            if not pg_meta.get("physical_page_id"):
                errors.append(f"page_missing_physical_page_id:{p_num}")
        cov = result.get("coverage")
        if isinstance(cov, Mapping) and isinstance(cov.get("pages_total"), int):
            if cov["pages_total"] != len(pages_list):
                errors.append(f"coverage_pages_total_mismatch:{cov['pages_total']}_vs_{len(pages_list)}")

    page_ids = {pg["page"]:pg["physical_page_id"] for pg in pages_list}
    if len(page_rects) != len(page_ids) or any(not _valid_bbox(rect) for rect in page_rects.values()):
        errors.append("invalid_page_bounds")
    sources = result.get("sources")
    by_id = {s.get("block_id"):s for s in sources or []}
    if sources is not None and not isinstance(sources, list):
        errors.append("sources_must_be_list")
    elif isinstance(sources, list):
        for idx, src in enumerate(sources):
            if not isinstance(src, Mapping):
                errors.append(f"source_{idx}_not_mapping")
                continue
            pg = src.get("page")
            if not isinstance(pg, int) or pg < 1:
                errors.append(f"source_{idx}_invalid_page:{pg}")
            if not src.get("physical_page_id"):
                errors.append(f"source_{idx}_missing_physical_page_id")
            if not _valid_bbox(src.get("bbox"), page_rect=page_rects.get(pg) if isinstance(pg, int) else None):
                errors.append(f"source_{idx}_invalid_bbox:{src.get('bbox')}")
            conf = src.get("confidence")
            if conf is not None and (not isinstance(conf, (int, float)) or not (0.0 <= float(conf) <= 1.0)):
                errors.append(f"source_{idx}_invalid_confidence:{conf}")

    unreliable = result.get("unreliable_regions", [])
    known_unreliable_ids = {
        str(ur.get("block_id")) for ur in unreliable
        if isinstance(ur, Mapping) and ur.get("block_id")
    } if isinstance(unreliable, list) else set()
    uncertainty = result.get("uncertainty")
    logged_uncertainty_ids = known_unreliable_ids | (
        {
            str(u.get("block_id")) for u in uncertainty
            if isinstance(u, Mapping) and u.get("block_id")
        } if isinstance(uncertainty, list) else set()
    )

    blocks = struct_src.get("blocks", [])
    known_block_ids: set[str] = set()
    page_reading_orders: dict[int, list[int]] = {}
    if isinstance(blocks, list):
        for idx, blk in enumerate(blocks):
            if not isinstance(blk, Mapping):
                continue
            bid = blk.get("block_id")
            if isinstance(bid, str) and bid:
                if bid in known_block_ids:
                    errors.append(f"duplicate_block_id:{bid}")
                known_block_ids.add(bid)
            else:
                errors.append(f"missing_block_id:idx_{idx}")
            pg = blk.get("page")
            if isinstance(pg, int) and pg >= 1 and "reading_order" in blk and isinstance(blk.get("reading_order"), int):
                page_reading_orders.setdefault(pg, []).append(int(blk["reading_order"]))
            if pg not in page_ids or page_ids[pg] != blk.get("physical_page_id"):
                errors.append(f"block_page_mismatch:{bid}")
            if type(blk.get("reading_order")) is not int:
                errors.append(f"missing_reading_order:{bid}")
            if blk.get("confidence") is not None:
                errors.append(f"native_confidence:{bid}")
            if bid not in by_id or any(by_id[bid].get(k) != blk.get(k) for k in ("page","physical_page_id","bbox","confidence")):
                errors.append(f"source_mismatch:{bid}")
            if not _valid_bbox(blk.get("bbox"), page_rect=page_rects.get(pg) if isinstance(pg, int) else None):
                errors.append(f"block_invalid_bbox:{bid}:{blk.get('bbox')}")
            vstate = str(blk.get("verification_state", ""))
            if vstate in ("VERIFIED", "HUMAN_VERIFIED"):
                errors.append(f"native_block_falsely_human_verified:{bid}")
            is_quarantined = (vstate == "QUARANTINED" or blk.get("health_status") == "corrupted")
            if not is_quarantined:
                raw_txt = blk.get("raw_text") if "raw_text" in blk else blk.get("text", "")
                if _has_encoding_corruption(str(raw_txt or "")):
                    if (
                        blk.get("health_status") == "warning"
                        and vstate == "SUSPECT"
                        and bool(blk.get("health_detail"))
                        and isinstance(bid, str)
                        and bid in logged_uncertainty_ids
                    ):
                        warnings.append(f"suspect_block_has_isolated_glyph_defect:{bid}")
                    else:
                        errors.append(f"silent_encoding_corruption_in_healthy_block:{bid or idx}")
            else:
                if blk.get("raw_text") is not None or blk.get("normalized_text") is not None or blk.get("text"):
                    errors.append(f"quarantined_block_leaked_raw_text:{bid}")

        for p_num, orders in page_reading_orders.items():
            if sorted(orders) != list(range(len(orders))):
                errors.append(f"reading_order_not_permutation:page_{p_num}:{orders}")

    tables = struct_src.get("tables", [])
    known_table_ids: set[str] = set()
    if isinstance(tables, list):
        for t_idx, tbl in enumerate(tables):
            if not isinstance(tbl, Mapping):
                continue
            tid = str(tbl.get("table_id") or f"t_{t_idx}")
            if tid in known_table_ids:
                errors.append(f"duplicate_table_id:{tid}")
            known_table_ids.add(tid)
            cells = tbl.get("cells", [])
            rows = tbl["header_rows"] + tbl["rows"]
            if not cells or not parsing._verify_html_table_roundtrip(tbl["html"], rows, cells):
                errors.append(f"invalid_table_html:{tid}")
            if _has_encoding_corruption(tbl["html"]):
                errors.append(f"unmasked_table_corruption:{tid}")
            if isinstance(cells, list):
                occupied: set[tuple[int, int]] = set()
                for c_i, cell in enumerate(cells):
                    if not isinstance(cell, Mapping):
                        continue
                    r, col = cell.get("row"), cell.get("column")
                    rs, cs = cell.get("rowspan"), cell.get("colspan")
                    if (not all(type(x) is int for x in (r,col,rs,cs)) or min(rs,cs) < 1
                            or min(r,col) < 0 or r+rs > len(rows) or col+cs > len(rows[r])):
                        errors.append(f"invalid_span:{tid}")
                        continue
                    if cell.get("raw_text") != parsing.clean_cell(rows[r][col]):
                        errors.append(f"cell_value_mismatch:{tid}:{r}:{col}")
                    if isinstance(r, int) and isinstance(col, int):
                        for dr in range(rs):
                            for dc in range(cs):
                                pos = (r + dr, col + dc)
                                if pos in occupied:
                                    errors.append(f"table_overlapping_span:{tid}:{pos}")
                                occupied.add(pos)
                    c_srcs = cell.get("sources", [])
                    if not isinstance(c_srcs, list) or not c_srcs:
                        errors.append(f"table_cell_missing_provenance:{tid}:cell_{c_i}")
                    else:
                        for cs_item in c_srcs:
                            if not isinstance(cs_item, Mapping) or not isinstance(cs_item.get("page"), int) or not cs_item.get("physical_page_id") or cs_item.get("physical_page_id") != page_ids.get(cs_item.get("page")) or not _valid_bbox(cs_item.get("bbox"), page_rect=page_rects.get(cs_item.get("page"))):
                                errors.append(f"table_cell_invalid_source:{tid}:cell_{c_i}")

    stitched = result.get("stitched_tables", [])
    if isinstance(stitched, list):
        for st in stitched:
            if not isinstance(st, Mapping):
                continue
            tid = str(st.get("table_id", "unknown"))
            audit = st.get("stitch_audit", {})
            checks = audit.get("post_checks", [])
            if (st not in tables or len(checks) != 5 or not all(pc.get("passed") is True for pc in checks)
                    or len(audit.get("removed_duplicate_rows", [])) != st.get("duplicate_header_rows_removed")):
                errors.append(f"invalid_stitch_audit:{tid}")
            if st.get("post_checks_passed") is not True:
                errors.append(f"stitched_table_failed_post_checks:{tid}")
            prov = st.get("row_provenance", [])
            merged_rows = st.get("merged_row_count")
            if isinstance(merged_rows, int) and len(prov) != merged_rows:
                errors.append(f"stitched_table_row_provenance_mismatch:{tid}:{len(prov)}_vs_{merged_rows}")
            for r_i, rp in enumerate(prov):
                if not isinstance(rp, Mapping) or not _valid_bbox(rp.get("row_bbox")):
                    errors.append(f"stitched_table_invalid_row_bbox:{tid}:row_{r_i}")

    ocr_shadow = struct_src.get("ocr_shadow", [])
    if isinstance(ocr_shadow, list):
        for o_i, item in enumerate(ocr_shadow):
            rect = page_rects.get(item.get("page"))
            if (not rect or (item.get("region_bbox") and not _valid_bbox(item["region_bbox"], page_rect=rect))
                    or any(not _valid_bbox(b.get("bbox"),page_rect=rect) for b in item.get("boxes",[]))):
                errors.append(f"ocr_invalid_coordinates:{o_i}")
            if isinstance(item, Mapping) and item.get("promoted_to_verified") is not False:
                errors.append(f"ocr_shadow_promoted_violation:{o_i}")

    uncertainty = result.get("uncertainty")
    if not isinstance(uncertainty, list):
        errors.append("uncertainty_must_be_list")
    else:
        known_anchor_ids = known_block_ids | known_table_ids | known_unreliable_ids | {"document"}
        for u_i, item in enumerate(uncertainty):
            if not isinstance(item, Mapping):
                errors.append(f"uncertainty_{u_i}_not_mapping")
                continue
            bid = str(item.get("block_id", ""))
            pg = item.get("page")
            has_valid_page = isinstance(pg, int) and pg >= 1 and (not page_rects or pg in page_rects)
            if bid and bid not in known_anchor_ids and not has_valid_page:
                errors.append(f"uncertainty_unresolved_reference:{bid}")

    images = {im["image_id"] for pg in pages_list for im in pg.get("images", [])}
    for link in result.get("relations", []):
        if link.get("type") == "caption_of" and (link.get("source_id") not in known_block_ids or
                link.get("target_id") not in images | known_table_ids):
            errors.append("broken_caption_reference")
    md_text = markdown if markdown is not None else str(result.get("markdown", ""))
    if md_text:
        all_valid_anchors = known_block_ids | known_table_ids | known_unreliable_ids | {"document"}
        md_found_ids = set(_MD_ANCHOR_RE.findall(md_text))
        for anchor_id in sorted(md_found_ids):
            if anchor_id not in all_valid_anchors:
                errors.append(f"markdown_anchor_missing_in_json:{anchor_id}")
        anchors = _MD_ANCHOR_RE.findall(md_text)
        if len(anchors) != len(md_found_ids):
            errors.append("duplicate_markdown_anchor")
        comments = {m.group(1):m.group(0) for m in _MD_ANCHOR_RE.finditer(md_text)}
        for b in blocks:
            bid = b.get("block_id")
            if bid in comments:
                prefix = parsing._md_anchor_block(bid,b["page"],b["physical_page_id"],b["bbox"]).split(" status:")[0]
                if not comments[bid].startswith(prefix+" "):
                    errors.append(f"markdown_geometry_mismatch:{bid}")
        for tid in known_table_ids - md_found_ids:
            errors.append(f"markdown_missing_table_anchor:{tid}")
        if known_block_ids:
            for bid in sorted(known_block_ids):
                if bid not in md_found_ids:
                    errors.append(f"markdown_missing_block_anchor:{bid}")

    if result.get("status") == "ok" and (not known_block_ids and not known_table_ids):
        errors.append("empty_success")
    if not md_text and (known_block_ids or known_table_ids or result.get("status") == "ok"):
        errors.append("missing_markdown")
    execution = result.get("execution")
    if not isinstance(execution, Mapping) or "thresholds_snapshot" not in execution:
        errors.append("missing_execution_snapshot")
    elif execution.get("content_sha256") != parsing._compute_content_sha256(result):
        errors.append("content_hash_mismatch")
    if isinstance(execution, Mapping):
        reqs = execution.get("model_requests", 0)
        if type(reqs) is not int or reqs < 0 or reqs > MAX_MODEL_REQUESTS:
            errors.append(f"model_requests_exceeded:{reqs}_max_{MAX_MODEL_REQUESTS}")
        elif reqs > parsing.TARGET_MODEL_REQUESTS:
            warnings.append(f"above_request_target:{reqs}")
        if "thresholds_snapshot" in execution:
            if not parsing.thresholds_match_frozen(execution["thresholds_snapshot"]):
                errors.append("frozen_thresholds_drift")

    if not md_text and result.get("status") not in ("unreadable_pdf", "encrypted_password_required", "permission_denied", "no_verified_findings"):
        warnings.append("empty_markdown_on_readable_result")

    return (len(errors) == 0), errors, warnings


def _parse_yaml_frontmatter(text: str) -> tuple[bool, dict[str, str], str]:
    if not text.startswith("---"):
        return False, {}, "SKILL.md missing leading YAML frontmatter fence '---'"
    lines = text.splitlines()
    end_idx = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return False, {}, "SKILL.md missing closing YAML frontmatter fence '---'"
    meta: dict[str, str] = {}
    for ln in lines[1:end_idx]:
        if ":" in ln and not ln.startswith((" ", "\t", "-")):
            k, v = ln.split(":", 1)
            meta[k.strip()] = v.strip().strip("'\"")
    return True, meta, ""


def preflight_skill_package(repo_root: Path) -> tuple[bool, dict[str, Any]]:
    """Run Harbor submission package compliance checks on `repo_root`."""
    errors: list[str] = []
    warnings: list[str] = []

    if not repo_root.is_dir():
        return False, {"ok": False, "errors": [f"not_a_directory:{repo_root}"], "warnings": []}

    for req_name in ("SKILL.md", "SUBMISSION.md", "GITHUB_URL.txt"):
        if not (repo_root / req_name).is_file():
            errors.append(f"missing_required_root_file:{req_name}")

    skill_path = repo_root / "SKILL.md"
    if skill_path.is_file():
        skill_txt = skill_path.read_text(encoding="utf-8", errors="replace")
        fm_ok, meta, fm_err = _parse_yaml_frontmatter(skill_txt)
        if not fm_ok:
            errors.append(fm_err)
        else:
            if not meta.get("name"):
                errors.append("skill_frontmatter_missing_name")
            if not meta.get("description"):
                errors.append("skill_frontmatter_missing_description")

    gh_path = repo_root / "GITHUB_URL.txt"
    if gh_path.is_file():
        gh_txt = gh_path.read_text(encoding="utf-8", errors="replace").strip()
        if not gh_txt.startswith("https://github.com/"):
            errors.append(f"invalid_github_url:{gh_txt}")

    sub_path = repo_root / "SUBMISSION.md"
    if sub_path.is_file():
        sub_txt = sub_path.read_text(encoding="utf-8", errors="replace")
        for sec in ("好任务", "好作品", "好效果"):
            if sec not in sub_txt:
                warnings.append(f"submission_missing_section_keyword:{sec}")

    file_count = 0
    total_bytes = 0
    checked_files: list[str] = []

    for root, dirs, files in os.walk(repo_root, followlinks=False):
        root_p = Path(root)
        # Inspect symlinks even in directory names
        kept_dirs: list[str] = []
        for d in dirs:
            dp = root_p / d
            if dp.is_symlink():
                errors.append(f"symlink_forbidden:{dp.relative_to(repo_root)}")
                continue
            if d in _IGNORED_DIRS:
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs

        for fname in files:
            fpath = root_p / fname
            rel = fpath.relative_to(repo_root).as_posix()
            if fpath.is_symlink():
                errors.append(f"symlink_forbidden:{rel}")
                continue
            ext = fpath.suffix.lower()
            if ext in _FORBIDDEN_BINARY_EXTS:
                errors.append(f"forbidden_binary_extension:{rel}")
                continue

            file_count += 1
            size = fpath.stat().st_size
            total_bytes += size
            if size > MAX_FILE_BYTES:
                errors.append(f"file_exceeds_500kb:{rel}:{size}")

            raw = fpath.read_bytes()
            if b"\x00" in raw:
                errors.append(f"null_byte_binary_file:{rel}")
                continue
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                errors.append(f"non_utf8_file:{rel}:{exc}")
                continue

            for pat_name, pat in _SECRET_PATTERNS:
                if pat.search(text):
                    errors.append(f"possible_secret_detected:{pat_name}:{rel}")

            checked_files.append(rel)

    if file_count > MAX_FILES:
        errors.append(f"too_many_files:{file_count}_max_{MAX_FILES}")
    if total_bytes > MAX_TOTAL_BYTES:
        errors.append(f"total_size_exceeds_2mb:{total_bytes}_max_{MAX_TOTAL_BYTES}")

    report = {
        "ok": len(errors) == 0,
        "repo_root": str(repo_root),
        "file_count": file_count,
        "total_bytes": total_bytes,
        "errors": errors,
        "warnings": warnings,
        "checked_files": sorted(checked_files),
    }
    return len(errors) == 0, report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify parsed PDF output and submission package compliance")
    parser.add_argument("--result", type=Path, help="Path to parsed result.json")
    parser.add_argument("--case", type=Path, help="Optional input case.json for output_contract check")
    parser.add_argument("--structure", type=Path, help="Optional structure.json path")
    parser.add_argument("--md", type=Path, help="Optional parsed Markdown file path")
    parser.add_argument("--preflight", type=Path, help="Path to skill repository root for submission preflight")
    args = parser.parse_args(argv)

    if not args.result and not args.preflight:
        parser.error("Provide --result and/or --preflight.")

    overall_ok = True
    payload: dict[str, Any] = {}

    if args.result is not None:
        result_data = json.loads(args.result.read_text(encoding="utf-8"))
        case_data = json.loads(args.case.read_text(encoding="utf-8-sig")) if args.case is not None else None
        struct_data = json.loads(args.structure.read_text(encoding="utf-8")) if args.structure is not None else None
        md_data = args.md.read_text(encoding="utf-8") if args.md is not None else None
        ok_res, errs, warns = verify_result_payload(
            result_data, case_data=case_data, structure=struct_data, markdown=md_data
        )
        overall_ok = overall_ok and ok_res
        payload["result_verification"] = {"ok": ok_res, "errors": errs, "warnings": warns}

    if args.preflight is not None:
        ok_pre, pre_report = preflight_skill_package(args.preflight)
        overall_ok = overall_ok and ok_pre
        payload["preflight"] = pre_report

    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if overall_ok else 1


if __name__ == "__main__":
    sys.exit(main())
