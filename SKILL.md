---
name: scientific-pdf-parsing
description: Deterministic, layout-aware scientific PDF parsing pipeline for multi-column papers, three-line booktabs and cross-page tables, font-clustered section hierarchies, formula/symbol health verification, budgeted selective OCR, and block-level provenance anchoring aligned to Harbor output_contract.
---

# Scientific PDF Parsing Skill

Use this skill whenever the task requires extracting faithful, structured text, tables, sections, formulas, captions, footnotes, or references from an unseen scientific PDF (including multi-column layouts, cross-page tables, mixed languages, corrupted font encodings, or scanned/image regions) under strict runtime and truthfulness constraints.

## Core Objectives (四维目标)

1. **提得全 (Complete Extraction)**: Extract body prose, captions, footnotes, formulas, tables, and references while removing cross-page running headers/footers, bare margin page numbers, vertical margin stamps, and manuscript line numbers—without deleting bottom footnotes or figure/table captions.
2. **排得对 (Accurate Reading Order)**: Reconstruct multi-column + wide-banner reading order via Recursive XY-Cut with wide-span partitioning so left/right columns and wide figures never interleave.
3. **拆得清 (Clean Structure Reconstruction)**: Build hierarchical section trees via document-wide font clustering + multi-style numbering grammar; reconstruct both ruled lattice tables and unruled three-line (`booktabs`) tables; stitch cross-page continuation tables through 8 deterministic features, hard cutoffs, and 5 mandatory post-checks (`row_and_value_conservation`, `provable_duplicate_header_removal_only`, `ordered_semantic_key_col_map`, `physical_page_and_bbox_provenance`, `evidenced_caption_and_unit_inheritance`); recover subscripts/superscripts from span baseline/size shifts.
4. **核得回 (Verifiable Provenance & Honesty)**: Attach 1-based physical `page`, `physical_page_id`, `bbox`, `section_path`, `extraction_method`, and `confidence` to every block/row; isolate encoding corruption (`PUA`, `(cid:...)`, `\ufffd`, C0 controls) and low-density scanned/image-table regions with explicit status codes (`references/parsing_contract.md`), never fabricating missing content.

## Deterministic Harbor Execution Workflow

Do **not** feed raw PDF pages into the LLM for manual page-by-page transcription (Harbor budget: 64 requests / 900s / 16,384 tokens per response). Run deterministic Python extraction first and reserve model calls strictly for structured synthesis or flagged ambiguities.

### Step 1 — Inspect Input & Environment

Read `/input/case.json` and `task.md`. Locate the skill directory (typically `/skills/weekly-skill`) and optionally probe available container tools (`fitz`, `pdfplumber`, `pypdf`, `pdftotext`, `tesseract`, `rapidocr_onnxruntime`):

```bash
python3 /skills/weekly-skill/scripts/parse_scientific_pdf.py --probe
```

### Step 2 — Run Deterministic Parsing Pipeline

Execute the parser directly against `/input/case.json` so `case_id` and every required key in `output_contract` are preserved dynamically:

```bash
python3 /skills/weekly-skill/scripts/parse_scientific_pdf.py \
  --case /input/case.json \
  --out /app/output/result.json \
  --md-out /app/work/parsed.md
```

(For standalone files outside Harbor, pass `--pdf path/to/paper.pdf --out result.json --md-out parsed.md`.)

What this single deterministic pass handles automatically:
- **Readability & Permissions**: Separates broken/missing files (`unreadable_pdf`), user-password locks (`encrypted_password_required`), and empty-password owner-restricted PDFs (`owner_restricted_opened`).
- **Noise Filtering vs. Protection**: Eliminates repeating top/bottom running headers/footers, bare page numbers, vertical margin stamps, and margin line-number columns while protecting unique bottom-band footnotes and figure/table captions.
- **XY-Cut Reading Order**: Handles single-column, multi-column, and mixed wide-title/wide-figure/multi-column layouts.
- **Booktabs + Lattice Tables & Cross-Page Stitching**: Extracts both ruled and three-line horizontal-rule tables (via data-row X-projection that preserves spanning group headers), then stitches adjacent-page continuations under strict conservation & duplicate-header checks.
- **Text-Layer Health & Selective OCR**: Scores every block for `(cid:...)`, Private Use Area (`U+E000–U+F8FF`), `\ufffd`, and control-char corruption; queues only candidate scanned pages, corrupted blocks, or image-table regions to single-worker budgeted OCR (`MAX_OCR_PAGES = 8`, `MAX_OCR_REGIONS = 12`, `promoted_to_verified = False`).

### Step 3 — Targeted Review of Flagged Regions Only

Inspect `status`, `unreliable_regions`, `stitch_decisions`, and `markdown` in `/app/output/result.json`:
- If `status == "ok"`, populate any narrative/domain summary fields requested by `task.md` / `output_contract` directly from verified blocks and stitched tables.
- If `unreliable_regions` contains `font_encoding_corrupted`, `unreadable_scanned_no_ocr`, `image_table_unparsed`, `complex_formula_layout_uncertain`, or `table_stitch_low_confidence`:
  - Check `ocr_shadow` if selective OCR ran, or render **only the flagged `bbox` region** with container rendering tools if budget permits;
  - If an area remains unreadable or ambiguous, **keep the honest status code, page, and `bbox` in `uncertainty` and `markdown`**—never guess numbers or fill missing words.

### Step 4 — Mandatory Output Verification Gate

Before concluding, always verify `/app/output/result.json` against `case.json`:

```bash
python3 /skills/weekly-skill/scripts/verify_parse.py \
  --result /app/output/result.json \
  --case /input/case.json
```

Confirm `"ok": true` for `result_verification` (checks `case_id`, all `output_contract` fields, block/source `bbox` geometry, zero silent encoding corruption in healthy blocks, stitched table 5-post-check conservation, and `promoted_to_verified == false` on OCR shadow items).

## Reference Files

- Anchor schema, honest status enum, noise/protection rules, and stitching gates: [references/parsing_contract.md](references/parsing_contract.md)
- Minimal illustrative output structure (non-test schematic reference): [references/illustrative_example.json](references/illustrative_example.json)
- Main deterministic parser: [scripts/parse_scientific_pdf.py](scripts/parse_scientific_pdf.py)
- Contract & preflight verifier: [scripts/verify_parse.py](scripts/verify_parse.py)
