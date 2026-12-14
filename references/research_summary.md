# Scientific PDF Parsing Engineering & Research Summary (v2)

This note distills the design basis behind the deterministic v2 parsing pipeline while strictly separating empirical/literature findings, container tool boundaries, and engineering heuristics.

## 1. Empirical & Literature Evidence (Why Pure LLM or Naive Sorting Fails)

1. **Multi-Column & Mixed Wide-Span Layouts**: Reading-order errors across two/three-column papers with full-width titles or `figure*` banners stem from horizontal cuts slicing across aligned inter-paragraph gaps. Wide-barrier stratification paired with Recursive XY-Cut and `cross_column_interleave_rate` diagnostics directly addresses this class of failures.
2. **Booktabs & Lattice Tables**: Scientific PDFs predominantly use horizontal rules (`booktabs`: toprule, midrule, bottomrule) rather than full vertical grids. Data-row X-interval projection prevents merged multi-column group headers (`rowspan`/`colspan`) from collapsing subcolumns into a single column, while HTML serialization + round-trip checks ensure structural reversibility.
3. **Text-Layer Integrity vs. Visual Quality**: A PDF can render crisp glyphs cleanly on screen while its vector `/ToUnicode` CMap yields Private Use Area (`\ue000-\uf8ff`), `\ufffd`, or `(cid:n)` tokens—or vice versa, omit optional `/ToUnicode` on standard encodings while yielding completely healthy ASCII text. Quantifying glyph-stream corruption per block separates true corruption (`QUARANTINED`) from benign metadata warnings (`SUSPECT` or `INCONCLUSIVE_SHORT_BLOCK`).
4. **Scientific Notation Integrity**: Unicode `NFKC`/`NFKD` folds mathematical symbols and units (`μ` -> `μ`/alpha variants, superscript `²` -> `2`, `⁻⁶` -> `-6`), silently corrupting exponents and chemical formulas (`H₂O` -> `H2O`, `10⁻⁶` -> `10-6`). Preserving original codepoints (`Zero-NFKC`) prevents silent numerical/unit distortion.

## 2. Runtime & Container Tool Capabilities vs. Limits

- **Harbor Execution Budget**: Target evaluation runs under strict ceilings (64 requests / 900s wall-clock / 16,384 output tokens per response). Deterministic Python parsing runs in milliseconds to seconds for text PDFs (`0` LLM requests by default), reserving a hard `600s` soft / `720s` hard budget with `45s` reserve for atomic checkpointing and `SKIPPED_BUDGET` degradation on massive scanned PDFs.
- **Adapter Fallback Stack**: The parser probes and prefers `fitz` (PyMuPDF), `pdfplumber` / `pdfminer`, `pypdfium2`, `pypdf`, and CLI utilities (`pdftotext`, `tesseract`, `fc-list`, `rapidocr_onnxruntime`) dynamically.
  - **Known Library Limits**: `pypdf` exposes reliable encryption/permission flags (`UserAccessPermissions.EXTRACT`, `EXTRACT_TEXT_AND_GRAPHICS`) and `/ToUnicode` inspections, while raw `extract_text()` lacks bounding boxes and cross-page table awareness. `pdfplumber`/`pdfminer` supply word/line/rect geometry accurately without requiring C-extensions, though at lower throughput than PyMuPDF (`fitz`) on 100+ page documents.
  - **Local Windows vs. Harbor Linux Boundary**: Local Windows validation runs with `pypdf`, `pdfplumber`, `pdfminer`, `pypdfium2`, `PIL`, and `numpy`, where `fitz`, `pdftotext`, and OCR engines are absent; Harbor container execution activates those adapters dynamically via the exact same schema.

## 3. Heuristic Thresholds (Engineering Choices, Not Calibrated Probabilities)

- **Health Routing Heuristic (`assess_text_health`)**: Produces a `0..100` heuristic routing index (`score_kind = "ROUTING_HEURISTIC_NOT_PROBABILITY"`) weighted by `\ufffd`, PUA, control chars, `(cid:n)`, script anomaly, extractor divergence, and font risk. Short clean blocks (`<= 20` non-space chars) bypass scoring as `INCONCLUSIVE_SHORT_BLOCK`, and native clean blocks report `confidence = null` (`NATIVE_UNVERIFIED`).
- **Noise Filtering Thresholds**: Cross-page repetition uses top/bottom `12%` normalized height bands across `>= max(2, ceil(0.35 * total_pages))` pages (or even/odd parity across `>= 4` pages with `<= 0.025` Y-drift) plus linear `a * page + b` page-number fits, after running academic footnote (`<= 0.88 * body_size` or marker/short-rule guards) and caption protections.
- **Cross-Page Table Stitching**: Uses an 8-feature rubric with mandatory hard cutoffs (different table numbers, intervening body prose/headings, unit/column incompatibility) and 5 post-checks (`row_and_value_conservation`, `provable_duplicate_header_removal_only`, `ordered_semantic_key_col_map`, `physical_page_and_bbox_provenance`, `evidenced_caption_and_unit_inheritance`).
