# Scientific PDF Parsing & Verification Contract (v2)

This specification defines the deterministic block-level provenance schema, dual-axis permission & encryption preflight, text-layer health routing heuristic, Zero-NFKC preservation, noise-vs-academic isolation, table cell & stitching contracts, HTML-comment Markdown anchoring, and the 12 mandatory hard verification gates.

## 1. Dual-Axis Preflight & Content-Layer Taxonomy

Every input PDF MUST pass a two-axis preflight (`preflight_pdf`) before extraction or rendering:

1. **Authentication Axis (`auth_status`)**:
   - `OPEN`: Unencrypted PDF opened cleanly.
   - `UNLOCKED_EMPTY_USER_PASSWORD`: Owner-encrypted / empty-user-password PDF unlocked cleanly without credentials.
   - `UNLOCKED_USER_PASSWORD`: User-encrypted PDF unlocked with caller-supplied password.
   - `PASSWORD_REQUIRED`: User password required and no valid password provided -> return top-level `status = "encrypted_password_required"`, zero fabricated content.
   - `PASSWORD_INVALID`: Caller password rejected -> return `status = "encrypted_password_invalid"`.
   - `CORRUPT_PDF`: Missing file, invalid PDF header/EOF/xref, or unreadable stream -> return `status = "unreadable_pdf"`.

2. **Extraction Permission Axis (`extract_permission`)**:
   - `ALLOWED`, `DENIED`, `UNKNOWN`.
   - **Strict Non-Bypass Rule**: When `extract_permission == "DENIED"` (or authentication fails), the pipeline MUST stop immediately with `status = "permission_denied"` and `ocr_status = "PERMISSION_DENIED"`. Render + OCR fallback MUST NEVER bypass explicit extraction restrictions.

3. **Page Content-Layer Axis (`content_axis`)**:
   - `BORN_DIGITAL_TEXT`: Extractable vector text with healthy glyph streams and zero dominant raster scan layers.
   - `MIXED_TEXT_AND_IMAGE`: Extractable text plus embedded raster figures, image tables, or rasterized formulas.
   - `SCANNED_IMAGE_ONLY`: Page raster images dominate with `< 20` healthy digital characters -> queued for budgeted selective OCR (`OCR_SHADOW_UNVERIFIED`) or marked `unreadable_scanned_no_ocr`.
   - `ENCODED_TEXT_BROKEN`: Embedded characters fail `/ToUnicode` / glyph health verification (`PUA`, `\ufffd`, `(cid:n)`, C0 controls) -> affected blocks quarantined and queued for region OCR.

## 2. Block-Level Anchor Standard & Native Honesty

Every emitted block carries an immutable provenance anchor:

| Field | Type | Contract |
|---|---|---|
| `block_id` | `string` | Unique deterministic ID within document (e.g., `p2_b05`). |
| `page` | `integer` | 1-based physical page number (`>= 1`). |
| `physical_page_id` | `string` | `pdfobj:<id>` or canonical `pdf-page-NNNNNN` physical page identity. |
| `bbox` | `[float, float, float, float]` | Top-down PDF point coordinates `[x0, y0, x1, y1]` strictly finite, `x1 > x0`, `y1 > y0`, and bounded inside `[0, page_width] x [0, page_height]`. |
| `reading_order` | `integer` | Zero-based strict permutation `[0..N-1]` over all emitted blocks on each page. |
| `section_path` | `list[string]` | Active heading hierarchy path (e.g., `["2. Methods", "2.1 Prep"]`). |
| `role` | `string` | `title`, `heading`, `body`, `caption`, `footnote`, `reference`, `display_formula`, `table`, `unparsed_image`. |
| `extraction_method` | `string` | Exact extractor channel (`pdfplumber_layout`, `pymupdf_dict`, `pdfminer_layout`, `pdftotext_bbox`, `pypdf_text`, `booktabs_vector`, `lattice_table`, `ocr_page`, `ocr_region`, `unavailable`). |
| `confidence` | `float \| null` | **MUST be `null` for native PDF extraction** (deterministic vector parsing has no probabilistic engine score). Only OCR shadow outputs carry an OCR engine confidence in `[0.0, 1.0]`. |
| `verification_state` | `string` | `NATIVE_UNVERIFIED`, `SUSPECT`, `QUARANTINED`, `INCONCLUSIVE_SHORT_BLOCK`, `OCR_SHADOW_UNVERIFIED`. Native blocks MUST NOT claim human verification. |
| `health_status` | `string` | `healthy`, `warning`, or `corrupted`. |

## 3. Text Health Heuristic, Zero-NFKC, and Quarantine

1. **Zero-NFKC Rule**: Never apply Unicode `NFKC` / `NFKD` normalization to extracted scientific text (`α`, `μ`, `±`, `−`, `²`, `H₂O`, `10⁻⁶` MUST remain exact rather than folding `μ -> μ/M`, `² -> 2`, or minus signs).
2. **Routing Heuristic Score** (explicitly `score_kind = "ROUTING_HEURISTIC_NOT_PROBABILITY"`, never presented as a calibrated statistical confidence):
   $$H = 100 \times \mathrm{clip}\bigl(1 - 2 r_{\text{repl}} - 1.5 r_{\text{pua}} - 2 r_{\text{ctrl}} - 2 r_{\text{cid}} - 0.5 r_{\text{script}} - 0.25 d_{\text{extract}} - 0.2 f_{\text{risk}},\; 0,\; 1\bigr)$$
   where $r_{\text{repl}}, r_{\text{pua}}, r_{\text{ctrl}}, r_{\text{cid}}$ are proportions of `\ufffd`, PUA (`\ue000-\uf8ff`), non-whitespace C0 control chars, and `(cid:\d+)` tokens; $r_{\text{script}}$ flags anomalous script mixing; $d_{\text{extract}}$ is backend disagreement; and $f_{\text{risk}}$ measures missing `/ToUnicode` metadata risk.
3. **Classification Gates**:
   - **Short-Block Guard**: Clean blocks with `<= 20` non-whitespace characters and zero hard corruption glyphs (`PUA`, `\ufffd`, `(cid:n)`, C0) receive `verification_state = "INCONCLUSIVE_SHORT_BLOCK"` (`score = null`), preventing false quarantines on short headings/labels.
   - **Three-Tier Integrity Contract (`healthy` vs. `warning+SUSPECT` vs. `corrupted+QUARANTINED`)**:
     - `healthy`: Zero tolerance for unflagged glyph corruption (`PUA`, `\ufffd`, `(cid:n)`, C0).
     - `warning` + `SUSPECT` (e.g., benign missing `/ToUnicode`, OR high-score `>= 80` long block with 1 isolated symbol defect such as a `(cid:80)` math operator): keeps prose readable, explicitly records `health_detail` and `partial_symbol_encoding_suspect` in `unreliable_regions`/`uncertainty`, and triggers only a verification warning instead of quarantining the surrounding prose.
     - `corrupted` + `QUARANTINED`: `raw_text = null` and `normalized_text = null` on the emitted block so raw broken glyphs cannot pollute clean prose; escaped raw evidence is isolated in `quarantine: {raw_text_escaped, health_score, score_kind, reasons}` while neighboring healthy blocks stay intact.

## 4. Wide-Barrier XY-Cut, Noise Audit, and Relations

- **Wide-Barrier XY-Cut**: Mixed wide (`>= 55%` group width, e.g., titles and `figure*`) + narrow column layouts stratify horizontally *only* across merged wide-block Y-barriers before applying vertical gutter XY-Cuts inside each column stratum, eliminating cross-column interleaving across aligned paragraph gaps. Ambiguous fallback sorts set `reading_order_uncertain = true`.
- **Noise Audit (`noise_blocks`)**: Cross-page running headers/footers (including linear `a * page + b` page-number series), margin line numbers, and vertical stamps are excluded from `blocks` and preserved in `noise_blocks` for auditability.
- **Academic Element Protection**: Unique bottom-band footnotes (`*`, `†`, `1`, `[1]`, `Corresponding`, `注：`, short rule above) and `Figure`/`Table`/`Algorithm`/`图`/`表` captions are protected *before* running-noise filters and emitted in `relations` (`caption_target`, `footnote_page`).

## 5. Table Cell Matrix, Semi-Ruled Recovery, HTML & 5 Stitching Post-Checks

- Lattice (`lattice_table`), three-line horizontal-rule (`booktabs_vector`), and single-boxed-header unruled-body (`semi_ruled_table`, recovered via `_extract_unruled_rows_below_header` down to the next paragraph/heading barrier) tables populate a rectangular `cells` matrix (`row`, `column`, `rowspan`, `colspan`, `raw_text`, `header_path`, `sources`, `span_evidence`, `verification_state`; plus `span_unresolved` at table level), plus HTML serialization (`html`) with exact structural round-trip verification recorded in `stitch_audit.post_checks` (`html_rt=True`). Fragment merges preserve `±`, `+/-`, and `[CI]` intervals.
- Cross-page (and same-page cross-column) continuation stitching requires `score == 8/8`, zero hard cutoffs (including `key_column_semantic_mismatch` on incompatible column-0 data types), and all **5 mandatory post-checks** (`row_and_value_conservation`, `provable_duplicate_header_removal_only`, `ordered_semantic_key_col_map`, `physical_page_and_bbox_provenance`, `evidenced_caption_and_unit_inheritance`). Duplicate repeated headers removed during stitching are recorded verbatim in `stitch_audit.removed_duplicate_rows`.

## 6. Anchored Markdown, TOC Protection, Safety Audits & Hard Verification Gates

- **Single-Open & Reusable Render Session**: `_inspect_pdf_document_once` opens `pypdf.PdfReader` once per file for preflight, `/ToUnicode` risk inspection, and bookmarks; selective OCR shares a thread-safe `PdfRenderSession` over `pypdfium2`.
- **TOC Page Exclusion (`is_toc_page`)**: Pages matching standalone Table of Contents headers or `>= 4` TOC leader lines emit a single `toc` entry without polluting `sections`.
- **Prompt Injection Audit & Token Budget**: Untrusted instruction-like strings embedded inside PDFs are preserved verbatim as data and logged in `unreliable_regions`/`uncertainty` as `prompt_injection_suspect`. `execution.token_budget` reports deterministic token estimates and `<!-- block: -->`-aligned chunks inside Harbor's `16,384`-token response limit (`estimate_tokens(..., allow_heuristic=False)` returns `(None, "unavailable_no_model_tokenizer")` when no model tokenizer is supplied).
- **Markdown Anchors**: Every emitted block in `markdown` and `structure.json` is tagged by a non-invasive HTML comment anchor `<!-- block:<block_id> page=<page> bbox=[x0,y0,x1,y1] method=<extraction_method> -->` so automated verification achieves 100% block round-trip coverage without injecting `[p1_b01 | ...]` noise into visible prose.
- **Deadline Budget & Frozen Threshold Guard**: Default `soft_seconds = 600.0`, `hard_seconds = 720.0`, `final_reserve_seconds = 45.0`. `execution.thresholds_snapshot` records `FROZEN_THRESHOLDS` and `verify_parse.py` rejects drift (`frozen_thresholds_drift`).
- **Model Request Cap**: Deterministic pipeline uses `execution.model_requests == 0` by default (hard gate `<= 4`).
- **Hard Gates Enforced by `verify_parse.py`**: `case_id` + dynamic `output_contract` preservation; finite bounded `bbox`; strict per-page `reading_order` permutation; zero unquarantined PUA/`\ufffd`/`(cid:n)` glyphs; `raw_text is null` & `normalized_text is null` on quarantined blocks; native `confidence is null` and zero unverified->verified promotion; OCR shadow isolation (`promoted_to_verified == false`) and back-mapped coordinates; table `cells` non-overlapping spans, provenance, and HTML round-trip; stitched 5-post-check + duplicate-row audit integrity; `structure.json` & 100% Markdown `<!-- block:<id> -->` round-trip coverage; `execution.model_requests <= 4` & `thresholds_snapshot` match; and clean preflight (`<= 50` files, `<= 500 KB`/file, `<= 2 MB` total, UTF-8 only, zero binary/PDF/symlink files).
