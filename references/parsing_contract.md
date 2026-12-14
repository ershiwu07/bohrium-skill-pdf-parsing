# Scientific PDF Parsing & Verification Contract

This specification defines the deterministic block-level provenance schema, text-layer health rules, honest degradation statuses, cross-page table stitching gates, and Harbor `output_contract` compatibility invariants.

## 1. Block-Level Anchor Standard

Every extracted content unit (paragraph, heading, caption, footnote, formula block, table, or unreliable region) MUST carry a verifiable physical provenance anchor:

| Field | Type | Requirement |
|---|---|---|
| `block_id` | `string` | Unique deterministic ID within the document (e.g., `p2_b05`). |
| `page` | `integer` | 1-based physical page number (`>= 1`). Never rely on printed page labels alone. |
| `physical_page_id` | `string` | Native PDF object reference (`pdfobj:<id>`) when exposed by backend, else `page:<page>`. |
| `bbox` | `[float, float, float, float]` | Top-down PDF point coordinates `[x0, y0, x1, y1]` with `x1 > x0`, `y1 > y0` within page bounds. |
| `section_path` | `list[string]` | Active hierarchical section path at the block's reading-order position (e.g., `["2. Methods", "2.1 Sample Prep"]`). |
| `role` | `string` | Semantic layout role: `title`, `heading`, `body`, `caption`, `footnote`, `reference`, `display_formula`, `table`, `unparsed_image`. |
| `extraction_method` | `string` | Exact provenance channel: `pymupdf_dict`, `pdfplumber_layout`, `pdfminer_layout`, `pdftotext_bbox`, `pypdf_text`, `booktabs_vector`, `lattice_table`, `ocr_page`, `ocr_region`, `unavailable`. |
| `confidence` | `float` | Calibrated reliability score in `[0.0, 1.0]`. OCR shadow regions MUST remain isolated (`promoted_to_verified = false`). |
| `health_status` | `string` | Text-layer integrity: `healthy`, `warning`, or `corrupted`. |

## 2. Honest Status & Unreliable Region Taxonomy

Never silently emit garbled glyphs, hallucinated text, or guessed numbers. Whenever a document, page, or localized block cannot be reliably parsed, record one of the following standardized status codes in `unreliable_regions`, `uncertainty`, and inline Markdown callouts:

| Status Code | Trigger Condition | Required Handling |
|---|---|---|
| `unreadable_pdf` | File missing, invalid PDF magic header, or broken xref/trailer. | Return top-level failure status without fabricating pages or text. |
| `encrypted_password_required` | User password required and empty-password authentication fails. | Stop text extraction; report encryption lock explicitly. |
| `owner_restricted_opened` | Permission flags restrict copy/print, but empty-password open succeeds. | Parse deterministically and record the owner restriction in metadata. |
| `unreadable_scanned_no_ocr` | Valid PDF page with `< 20` healthy chars and embedded raster image, and OCR is unavailable/failed/over-budget. | Keep page placeholder with `page`, `physical_page_id`, and `bbox`; do not invent content. |
| `ocr_shadow_unverified` | Selective OCR produced candidate text under page/region budget. | Keep `promoted_to_verified = false`; attach `engine_name` and mean `confidence`. |
| `font_encoding_corrupted` | Localized or page-wide ToUnicode/CMap failure: `(cid:\d+)`, PUA (`\ue000-\uf8ff`), `\ufffd`, or C0 controls exceeding health threshold. | Isolate only affected `bbox` blocks as corrupted; trigger selective region OCR if available; keep healthy neighbor blocks intact. |
| `image_table_unparsed` | Table caption paired with raster image region containing zero extractable table text/vectors. | Emit caption + image `bbox` anchor and flag table as image-based unparsed. |
| `complex_formula_layout_uncertain` | 2D display math (stacked fractions, matrices, limits, or symbol-font gaps) where linear string assembly risks losing semantics. | Emit raw/partial tokens with `bbox` and mark formula layout uncertain for review. |
| `table_stitch_low_confidence` | Adjacent-page table pair scores `6` or `7` out of `8` features without hard cutoffs. | Keep fragments separate; log candidate in `uncertainty` for optional verification. |
| `table_stitch_rejected` | Adjacent-page table pair violates a hard cutoff or fails a mandatory post-check. | Keep fragments separate; preserve hard-cutoff diagnostic reason. |

## 3. Noise Filtering vs. Academic Element Protection

- **Running Headers / Footers**: Filtered ONLY via cross-page normalized repetition (appearing in top/bottom 12% margins across `>= max(2, ceil(0.35 * total_pages))` pages at consistent `y`) OR standalone margin page numbers.
- **Line Numbers & Margin Stamps**: Filtered ONLY when confined to narrow outer margin strips (`<= 12%` from left/right edge) containing strictly vertical rotated text or monotonically incrementing integer sequences.
- **Footnote Protection**: Bottom-band prose unique to a single physical page (especially smaller than median body font size, starting with footnote markers `*`, `†`, `1`, `[1]`, `Corresponding`, `注：`, or beneath a short separator rule) MUST NEVER be dropped as a footer.
- **Caption Protection**: Blocks matching figure/table caption prefixes (`Figure`, `Fig.`, `Table`, `Algorithm`, `Scheme`, `图`, `表`) or adjacent to detected tables/images MUST NEVER be stripped as headers/footers.

## 4. Cross-Page Table Stitching Gates

Adjacent physical pages `(p, p + 1)` are stitched ONLY when all **8 features** pass (`score == 8`), zero **hard cutoffs** trigger, and all **5 mandatory post-checks** pass:

1. **8 Features**: `prev_bottom_near_end`, `next_top_near_start`, `column_x_alignment` (measured interval IoU / containment + strict monotone centers), `grid_structure` (bijective column count), `header_semantics` (Jaccard >= 0.80 or valid continuation anchor without intervening narrative/new caption), `column_basis_signature` (data-type & unit compatibility), `section_provenance` (same section span / matching table ID), `continuation_row_evidence` (explicit continuation marker or first 3 non-empty data rows match prev column types).
2. **Hard Cutoffs**: Missing/failed/skipped page, duplicate `physical_page_id`, new explicit table number/title (`Table 2` vs `Table 1`), intervening section heading or body prose separating table fragments, column count or monotone order break, or column semantic/unit conflict.
3. **5 Mandatory Post-Checks**:
   - `row_and_value_conservation`: Zero lost/altered numbers or rows.
   - `provable_duplicate_header_removal_only`: Strip repeated headers on `p + 1` ONLY when provably identical row-by-row to `p`'s headers and containing zero data numbers.
   - `ordered_semantic_key_col_map`: Strictly ordered 1-to-1 column bijection.
   - `physical_page_and_bbox_provenance`: Every merged row retains exact `(source_page, physical_page_id, table_index, source_row_index, row_bbox)` inside page bounds.
   - `evidenced_caption_and_unit_inheritance`: Inherited table title/unit carries originating page number and verbatim evidence snippet.

## 5. Dynamic `output_contract` Preservation

When invoked with `/input/case.json`, `/app/output/result.json` MUST:
1. Preserve `case_id` verbatim.
2. Dynamically populate **every field** requested in `case.json["output_contract"]` (whether specified as a field-name dictionary, `required_fields` list, or JSON Schema `properties`).
3. Always include honest status & provenance fields (`status`, `sources`, `uncertainty`, `unreliable_regions`, `scan_coverage`, `markdown`).
