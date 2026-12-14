---
name: scientific-pdf-parsing
description: Deterministic, zero-hallucination v2 scientific PDF parsing pipeline for multi-column papers, booktabs & cross-page/cross-column tables, Zero-NFKC scientific symbols, dual-axis permission preflight, localized glyph quarantine, HTML-comment provenance anchors, and Harbor output_contract verification.
---

# Scientific PDF Parsing Skill (v2)

Use this skill whenever the task requires extracting faithful structured text, reading order, sections, tables, captions, footnotes, formulas, or references from an unseen scientific PDF under strict Harbor budgets (`64` requests / `900s` wall-clock / `16,384` tokens per response) and strict provenance honesty.

## Core Design Principles

1. **Zero-LLM Default Extraction (`model_requests <= 4`)**: Perform extraction, reading-order reconstruction, noise filtering, table parsing, stitching, and verification deterministically in Python (`0` LLM requests by default; strict hard gate `<= 4` structured-ID arbitration calls only if `unreliable_regions` or `reading_order_uncertain` truly require disambiguation). Never feed full PDFs to the LLM for manual page transcription.
2. **Dual-Axis Permission & Encryption Compliance**: Separate authentication (`auth_status`) from `extract_permission` (`ALLOWED` / `DENIED` / `UNKNOWN`). When `extract_permission == "DENIED"` or password authentication fails, stop cleanly (`permission_denied` / `encrypted_password_required`)—never bypass permissions with render + OCR.
3. **Accurate Multi-Column Reading Order (Wide-Barrier XY-Cut)**: Partition mixed wide (`>= 55%` group width: titles, `figure*`) + multi-column regions strictly at wide-block horizontal barriers before splitting columns cleanly by vertical gutters, preventing cross-column interleaving across aligned gaps while protecting bottom footnotes and captions ahead of running-noise filters (`noise_blocks`).
4. **Zero-NFKC Scientific Symbol Fidelity & Localized Quarantine**: Preserve original Unicode characters (`α`, `μ`, `±`, `−`, `²`, `H₂O`, `10⁻⁶`) without `NFKC` normalization. Isolate `(cid:n)`, `\ufffd`, PUA (`\ue000-\uf8ff`), and C0 corruption strictly per affected block (`QUARANTINED` with `raw_text=null, normalized_text=null`, escaped raw bytes saved in `quarantine`), while safeguarding short clean headers (`INCONCLUSIVE_SHORT_BLOCK`) and benign missing `/ToUnicode` blocks (`SUSPECT`). Native PDF blocks keep `confidence = null` (`NATIVE_UNVERIFIED`).
5. **Reversible Tables & Cross-Page / Cross-Column Stitching**: Extract both ruled lattice and horizontal-rule (`booktabs`) tables into rectangular `cells` matrices (`header_path`, `sources`, `span_unresolved`) plus round-trip-verified `html` (`±` / `[CI]` intact), and stitch continuations via 8 features, hard cutoffs, 5 post-checks, and `removed_duplicate_rows` audit logs.
6. **Non-Invasive Anchors & Budget Guardrails**: Annotate emitted Markdown with `<!-- block:<block_id> page=<p> bbox=[x0,y0,x1,y1] method=<m> -->`, emit companion `structure.json`, flush atomic checkpoints (`checkpoint.jsonl`), and respect `600s` soft / `720s` hard timeouts (`SKIPPED_BUDGET`) inside Harbor's `900s` cap.

## Execution Workflow

### Step 1 — Probe Environment & Read Input Contract

Inspect `/input/case.json` and `task.md`, and optionally probe container capabilities:

```bash
python3 /skills/weekly-skill/scripts/parse_scientific_pdf.py --probe
```

### Step 2 — Run Deterministic v2 Parsing Pipeline

Run `parse_scientific_pdf.py` directly against `/input/case.json` so `case_id` and every field in `output_contract` are preserved dynamically:

```bash
python3 /skills/weekly-skill/scripts/parse_scientific_pdf.py \
  --case /input/case.json \
  --out /app/output/result.json \
  --md-out /app/work/parsed.md \
  --structure-out /app/work/structure.json \
  --work-dir /app/work \
  --soft-timeout 600 \
  --hard-timeout 720
```

*(For standalone execution outside Harbor, substitute `--pdf path/to/paper.pdf [--password ...] --out result.json --md-out parsed.md --structure-out structure.json --work-dir work`.)*

### Step 3 — Handle Flagged Uncertainty Only (Zero Fabrication)

Check `preflight`, `status`, `unreliable_regions`, `execution.reading_order_uncertain`, and `ocr_shadow` in `/app/output/result.json`:
- If `status == "ok"` and domain questions remain, synthesize requested `output_contract` summaries strictly from verified blocks, `sections`, `tables`, and `stitched_tables`.
- If blocks are `QUARANTINED`, `unreadable_scanned_no_ocr`, `image_table_unparsed`, `complex_formula_layout_uncertain`, or `SKIPPED_BUDGET`:
  - Inspect `ocr_shadow` (which always retains `promoted_to_verified = false` and verified back-mapped `pdf_bbox`), or inspect **only the flagged `bbox` crop** within the `<= 4` request limit;
  - Preserve honest status annotations and anchors for anything still unresolved—never guess missing digits, glyphs, or tables.

### Step 4 — Mandatory 12-Gate Output Verification

Before completing the task, run the contract & structural gate checker across all emitted artifacts:

```bash
python3 /skills/weekly-skill/scripts/verify_parse.py \
  --result /app/output/result.json \
  --case /input/case.json \
  --structure /app/work/structure.json \
  --md /app/work/parsed.md
```

Confirm `"ok": true` (verifies `case_id` & `output_contract`, bounded finite `bbox`, strict `reading_order` permutation, zero unquarantined glyph corruption, `raw_text is null` on quarantined blocks, native `confidence is null`, OCR shadow isolation, table cell spans & HTML round-trip, stitched duplicate-row audit, 100% Markdown `<!-- block:... -->` round-trip coverage, and `model_requests <= 4`).

## Reference & Tooling Index

- Parsing & verification specification: [references/parsing_contract.md](references/parsing_contract.md)
- Literature & heuristic design rationale: [references/research_summary.md](references/research_summary.md)
- Open-access & fault-injection test manifest: [references/test_manifest.json](references/test_manifest.json)
- Illustrative v2 schema example (non-test): [references/illustrative_example.json](references/illustrative_example.json)
- Main deterministic v2 parser: [scripts/parse_scientific_pdf.py](scripts/parse_scientific_pdf.py)
- Contract, gate & preflight verifier: [scripts/verify_parse.py](scripts/verify_parse.py)
- Offline fault-injection & ablation suite: [scripts/evaluate_parsing.py](scripts/evaluate_parsing.py)
