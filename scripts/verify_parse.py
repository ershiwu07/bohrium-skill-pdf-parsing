#!/usr/bin/env python3
"""Deterministic output contract verifier and submission package preflight checker.

Pure Python standard library only. Supports:
1. Result & contract verification: `verify_parse.py --result result.json [--case case.json]`
2. Submission package preflight:  `verify_parse.py --preflight /path/to/skill-repo`
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

MAX_FILES = 50
MAX_FILE_BYTES = 500 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024

_IGNORED_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", ".tmp"})
_FORBIDDEN_BINARY_EXTS = frozenset({
    ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tiff",
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".pyc", ".pyo", ".exe", ".dll", ".so", ".dylib", ".bin",
    ".whl", ".onnx", ".pt", ".pth", ".safetensors", ".db", ".sqlite",
})

_CID_RE = re.compile(r"\(cid:\d+\)|/gid\d+")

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


def _valid_bbox(bbox: Any) -> bool:
    if not isinstance(bbox, Sequence) or isinstance(bbox, (str, bytes)) or len(bbox) != 4:
        return False
    try:
        x0, y0, x1, y1 = float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])
    except (TypeError, ValueError):
        return False
    return x1 > x0 and y1 > y0


def _extract_contract_keys(output_contract: Any) -> set[str]:
    if not output_contract:
        return set()
    if isinstance(output_contract, Sequence) and not isinstance(output_contract, (str, bytes)):
        return {str(k) for k in output_contract}
    if isinstance(output_contract, Mapping):
        if "properties" in output_contract and isinstance(output_contract["properties"], Mapping):
            keys = set(str(k) for k in output_contract["properties"].keys())
            for req in output_contract.get("required", ()):
                keys.add(str(req))
            return keys
        keys = {str(k) for k in output_contract.keys() if k not in ("required_fields", "required")}
        for req in output_contract.get("required_fields", ()) or output_contract.get("required", ()):
            if isinstance(req, str):
                keys.add(req)
        return keys
    return set()


def verify_result_payload(
    result: Mapping[str, Any],
    *,
    case_data: Mapping[str, Any] | None = None,
) -> tuple[bool, list[str], list[str]]:
    """Verify parsed result JSON against Harbor contract, provenance, and health invariants."""
    errors: list[str] = []
    warnings: list[str] = []

    for req_field in ("case_id", "status", "sources", "uncertainty"):
        if req_field not in result:
            errors.append(f"missing_required_field:{req_field}")

    if case_data is not None:
        expected_cid = str(case_data.get("case_id", ""))
        if str(result.get("case_id", "")) != expected_cid:
            errors.append(f"case_id_mismatch:expected_{expected_cid!r}_got_{result.get('case_id')!r}")
        for key in sorted(_extract_contract_keys(case_data.get("output_contract"))):
            if key not in result:
                errors.append(f"missing_output_contract_field:{key}")

    sources = result.get("sources")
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
            if not _valid_bbox(src.get("bbox")):
                errors.append(f"source_{idx}_invalid_bbox:{src.get('bbox')}")
            conf = src.get("confidence")
            if not isinstance(conf, (int, float)) or not (0.0 <= float(conf) <= 1.0):
                errors.append(f"source_{idx}_invalid_confidence:{conf}")

    blocks = result.get("blocks", [])
    if isinstance(blocks, list):
        for idx, blk in enumerate(blocks):
            if not isinstance(blk, Mapping):
                continue
            if blk.get("health_status") == "healthy" and _has_encoding_corruption(str(blk.get("text", ""))):
                errors.append(f"silent_encoding_corruption_in_healthy_block:{blk.get('block_id', idx)}")

    stitched = result.get("stitched_tables", [])
    if isinstance(stitched, list):
        for st in stitched:
            if not isinstance(st, Mapping):
                continue
            tid = st.get("table_id", "unknown")
            if st.get("post_checks_passed") is not True:
                errors.append(f"stitched_table_failed_post_checks:{tid}")
            prov = st.get("row_provenance", [])
            merged_rows = st.get("merged_row_count")
            if isinstance(merged_rows, int) and len(prov) != merged_rows:
                errors.append(f"stitched_table_row_provenance_mismatch:{tid}:{len(prov)}_vs_{merged_rows}")
            for r_i, rp in enumerate(prov):
                if not isinstance(rp, Mapping) or not _valid_bbox(rp.get("row_bbox")):
                    errors.append(f"stitched_table_invalid_row_bbox:{tid}:row_{r_i}")

    ocr_shadow = result.get("ocr_shadow", [])
    if isinstance(ocr_shadow, list):
        for o_i, item in enumerate(ocr_shadow):
            if isinstance(item, Mapping) and item.get("promoted_to_verified") is not False:
                errors.append(f"ocr_shadow_promoted_violation:{o_i}")

    if not isinstance(result.get("uncertainty"), list):
        errors.append("uncertainty_must_be_list")

    if not result.get("markdown") and result.get("status") not in ("unreadable_pdf", "encrypted_password_required", "no_verified_findings"):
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
    parser.add_argument("--preflight", type=Path, help="Path to skill repository root for submission preflight")
    args = parser.parse_args(argv)

    if not args.result and not args.preflight:
        parser.error("Provide --result and/or --preflight.")

    overall_ok = True
    payload: dict[str, Any] = {}

    if args.result is not None:
        result_data = json.loads(args.result.read_text(encoding="utf-8"))
        case_data = json.loads(args.case.read_text(encoding="utf-8")) if args.case is not None else None
        ok_res, errs, warns = verify_result_payload(result_data, case_data=case_data)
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
