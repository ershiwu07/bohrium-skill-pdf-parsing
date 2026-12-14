# DEVLOG — 赛题一：科研 PDF 文档解析 Skill

## 2026-12-14｜v2.1：五类真实论文共性机制修复与前后对比实测
- 针对真实开源论文（`SIGMOD2019-demo-duckdb.pdf`、`arxiv-1706.03762.pdf`）实测暴露的 5 类共性机制缺陷完成统一根治（无任何单篇特判）：
  1. **自适应词间容差（`_pdfplumber_extract_words_adaptive`）**：按字号 `x_tolerance_ratio=0.16` 抽取（回退按中位字号缩放），消除 `pdflatex`/ACM 紧凑字体词黏连；
  2. **学术脚注排版约束 + 大字号主标题防误滤（`classify_page_noise_and_roles`）**：要求数字编号脚注必须严格小于 `0.92 * body_size` 或非加粗且带短横线，方括号 `[n]` 限缩至小字号或带短横线，补充 Unicode `∗ (\u2217)` 识别；并豁免 `>= 1.15 * body_size` 主标题免受跨页页眉误滤；
  3. **空图框、热力图微网格过滤与三线表让位（`_extract_pages_with_pdfplumber`）**：过滤 `< 2` 列、`< 2` 行、低密度稀疏框及 `>= 12` 列且中位列宽 `< 16pt` 的热力图网格，清除 DuckDB p.3 空框与 arXiv p.13–15 注意力矩阵误报，并使 arXiv p.9 大表回归 `7` 列 `booktabs_vector`；
  4. **章节树噪声抑制（`_classify_scientific_heading` / `build_scientific_section_index`）**：拒收少于 2 个字母/汉字或纯单字母 token，禁用图/表框内及首页标题-正文间作者带的无编号字体回退；
  5. **Y-重叠守卫与列制式边界切分（`xy_cut_order_with_diagnostics`）**：无宽障碍时仅在 x-带存在垂直 Y 重叠时切栏，并在相邻水平带间发生非齐左列制式跃迁（居中作者网格 vs 左对齐双栏正文）时先分带再分栏。
- 新增 3 组 v2.1 单测与反例回归，`pytest -v` 增至 **20 项全绿**；两篇公开论文内容级复测全项通过 `verify_parse.py`（DuckDB `sections=8/8`、`footnotes=2/2`、`tables=0`；arXiv p.9 恢复 `7x23` `booktabs_vector`、全文准确命中 4 表 2 注）。

## 2026-12-14｜v2：深度调研落地、宽障碍 XY-Cut、12 项硬门禁、A01-A11 与公开论文验证
- **解析流水线升级（`scripts/parse_scientific_pdf.py`）**：
  - 实现双轴 `preflight_pdf`（认证状态 vs `extract_permission`，严格禁止 `DENIED` 时用渲染 OCR 绕过）与 `DeadlineBudget`（`600s` 软超时 / `720s` 硬超时 / `45s` 预留 + `SKIPPED_BUDGET` 优雅降级 + `_atomic_write_text` + `checkpoint.jsonl`）。
  - 升级 `xy_cut_order_with_diagnostics` 宽障碍分层机制：先按 `>= 55%` 宽障碍（通栏标题/`figure*`）切层再在各层内做列 X-Cut，彻底消除双栏/三栏对齐段落间隙导致的跨栏交错；输出表过滤后于发射阶段重编连续 `reading_order` `[0..M-1]`，解决表块跳过导致的排列缺号问题。
  - 升级 `assess_text_health` 至三层路由启发式（`score_kind = ROUTING_HEURISTIC_NOT_PROBABILITY`）、Zero-NFKC 原生科研符号保留、`INCONCLUSIVE_SHORT_BLOCK` 短块守卫、`SUSPECT` 孤立字符缺陷显式审计（`partial_symbol_encoding_suspect`）以及 `QUARANTINED`（`raw_text = null, normalized_text = null`）；原生块强制 `confidence = null` 与 `NATIVE_UNVERIFIED`。
  - 升级表格矩阵 `build_table_cell_matrix`（`header_path`、`sources`、`span_unresolved`）、HTML 序列化与往返检验、`removed_duplicate_rows` 审计、同页左栏底->右栏顶跨栏续表拼接，以及非侵入式 `<!-- block:<id> ... -->` Markdown 锚点、`structure.json` 与 `content_sha256`。
- **校验、评测与文档体系**：
  - 升级 `scripts/verify_parse.py` 强制执行 12 项硬门禁与双向（`md -> json` / `json -> md`）块级锚点校验，支持三层健康状态（未显式登记坏块硬拦截，已登记孤立符号缺陷给 warning）。
  - 新增 `scripts/evaluate_parsing.py`（`A01–A11` 故障注入 11/11、阅读顺序消融 `baseline_naive_yx` F1=0.625/交错率=0.6667 -> `skill_v2_full` F1=1.0/交错率=0.0、目录级真实 PDF 重复性与契约校验）。
  - 更新 `SKILL.md`、`SUBMISSION.md`、`references/parsing_contract.md`、`references/illustrative_example.json`，新增 `references/research_summary.md` 与 `references/test_manifest.json`。
- **端到端验证实测**：
  - `tests/test_pdf_parsing.py` 扩充至 **17 项** 单元/集成/反例测试，`pytest -v` 全部通过（17 passed in 0.70s）。
  - 仓库外临时目录下载实测 `arxiv-1706.03762.pdf`（15 页，2.026s）与 `SIGMOD2019-demo-duckdb.pdf`（4 页，0.435s），两篇均 `verify_passed: true` 且 `repeat_content_sha256_match: true`。

## 2026-12-14｜v1：确定性解析骨架、块级契约、单测与预检就绪
- 新增 `SKILL.md`（YAML frontmatter + 四维确定性 Harbor 流水线）与 `SUBMISSION.md`（好任务/好作品/好效果）。
- 新增规范文档与最小结构样例：
  - `references/parsing_contract.md`：区块级锚点标准（`page`、`physical_page_id`、`bbox`、`section_path`、`extraction_method`、`confidence`）、不可读/乱码诚实标注枚举与跨页续表门禁。
  - `references/illustrative_example.json`：标明仅作输出结构示意（非正式评测样例）。
- 实现纯标准库核心 + 可选后端适配器 `scripts/parse_scientific_pdf.py`（提交 `b20c8a4`）：
  - 递归 XY-Cut、跨页噪声过滤与脚注/题注保护、三线表提取与 8 特征 / 5 后验守恒跨页续表拼接、正文字号章节树、局部坏块隔离与选择性 OCR 影子通道。
- 实现 `scripts/verify_parse.py` 与 `tests/test_pdf_parsing.py`（v1 11 项通过，仓库零二进制 `.pdf`）。

## 2026-12-14｜初始化赛道仓库与规格核对
- 新建公开 GitHub 仓库：https://github.com/ershiwu07/bohrium-skill-pdf-parsing （HTTP 200 免登录访问已验证）。
- 拉取并核对赛题 `product-arena-08-3027d350`（`ARMI:2611.000030v16`）官方题面与 Harbor 运行时契约，沉淀至 `SPEC_SUMMARY.md`。
- 完成玻尔深度调研提示词初稿（`03-pdf-parse-bohrium-prompt.md`）。
