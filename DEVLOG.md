# DEVLOG — 赛题一：科研 PDF 文档解析 Skill

## 2026-12-15｜v2.6 交付校验、契约补答与跨后端回归

- 历史记录中的章节数、表数和门禁通过率仅描述当时输出。回查发现旧版仍有漏表、错误题注和图内标签进入章节等问题。当前证据与限制见 [SUBMISSION.md](SUBMISSION.md)。
- 合并 CLI 解析、落盘复核和行动回执，区分任务待补、校验失败和受限停止。共享 output_contract 模块处理嵌套字段、证据引用与封闭契约投影。
- 调整候选题注分配、栏界、无框表、表头、中文标记与局部乱码处理。PyMuPDF 路径处理旋转坐标及缩小下移的文字标签。加强权限、OCR 失败与预算处理。
- 新增外部单元格检查和交付反例。公开论文按两个后端分别运行，结构、重复性和单元格抽查分开计量。CLI 重放不代表真实模型已正常早停。

## 2026-12-15｜v2.5：表/图题注隔离与下置支持、图区节点框拒收及 11pt 标题作者带收口
- 基于全新 NAACL 双栏盲测论文（`arxiv-1810.04805.pdf` / BERT 16 页）及 CVPR 论文（`arxiv-1512.03385.pdf` / ResNet 12 页）暴露的 3 类共性版式缺陷完成统一修复（零单篇特判）：
  1. **表/图题注严格分离与表下题注支持（`_TABLE_CAPTION_RE` / `_FIGURE_CAPTION_RE`、`_find_caption_and_body_context`）**：表格不再误挂邻近 `Figure N` 题注；当表上方无表注时，沿同列/水平重叠区向下检索 `Table N:` 题注（遇到 `Figure` 题注或长正文段落即停止，并排除邻栏无关表注）；
  2. **示意图内部网格与结构框过滤（`_is_inside_figure_region`）**：在 `lattice_table`/`semi_ruled_table` 与 `booktabs_vector` 通道上拦截无自身表注、紧邻下方 `Figure N` 题注且中间无正文/标题/表注隔断的流程图与架构节点框（同步保留带 `Table` 题注的真表、跨栏邻列真表与有正文隔断的表格）；
  3. **11pt/12pt 论文主标题字号比门限校准（`_classify_scientific_heading`）**：将首页顶部 `document_title` 阈值从 `>= 1.32` 放宽至 `>= 1.25`（加粗 `>= 1.20`，排除 `Abstract` 等无编号章节词），激活 `in_author_zone` 并防止单行居中加粗作者列误入章节树。
- 新增 3 组机制与反例单元测试，`pytest -v` 扩至 **36 passed**（0 failed / 0 skipped）；四篇真实公开论文（BERT / ResNet / Transformer / DuckDB）全部通过 `verify_parse.py` 12 项硬门禁且 100% 可重复。

## 2026-12-15｜v2.4：跨版式盲测泛化修复与三篇真实公开论文验证
- 针对跨版式双栏盲测论文（`arxiv-1512.03385.pdf` / ResNet 12 页）暴露的 5 类共性机制缺陷完成统一修正（全程无任何期刊或论文特判）：
  1. **Type1/TeX 粗体字体权重泛化（`_font_is_bold` / `_BOLD_FONT_RE`）**：扩展识别 `Medi`、`Demi`、`SemiBold`、`Black`、`Heavy` 与 `CMBX`/`SFBX`/`LMBX`/`BX\d` 等无 `Bold` 字样但用于标题的加粗权重（同步接入 `pdfplumber` 与 `fitz` 通道），并在 `_group_words_to_blocks` 对旋转差异 `> 15°` 的词强制分行切段，防止侧边竖排 arXiv 戳记前缀粘入首行编号标题；
  2. **2D 矢量图框与旋转 Y 轴标签抑制（`_is_mixed_orientation_plot_box`）**：识别框内或左侧紧邻 Y 轴区（保留 5% 外边距守卫，排除 100% 竖排横置表格与纯正立表格）混排 `90°/270°` 坐标轴标签与正立刻度/图例的曲线图框，统一拦截其误检为 `lattice_table` 或 `booktabs_vector`；
  3. **多行盒式表头半有线恢复、零数据行门禁与嵌套子表去重（`_deduplicate_overlapping_tables`）**：扩展 `1..3` 行全表头带框表走 `_extract_unruled_rows_below_header` 向下恢复（按同 X-band 下一真实表体限定 `bottom_limit`），提前跳过被更宽 `booktabs_vector` 覆盖 `>= 70%` 面积的内嵌子框，过滤无 `>= 2` 列非空数据行的图例/空表框架，并对重合 `>= 65%` 的表格按信息完整性择优去重；
  4. **两栏并排三线表独立成组与图注隔断保护（`extract_booktabs_tables_from_page`）**：按水平 X-band 分组水平线防止左右双栏并排三线表相互打碎；将 `caption`/`_CAPTION_RE` 与长正文同样视为水平线成组隔断屏障，并剔除横线间的图注行及纯单列摘要行，消除“横线夹图注”伪表。
- 新增 4 组机制与反例单元测试，`pytest -v` 扩至 **33 passed**（0 failed / 0 skipped）；在 ResNet（15 章节全召回、15 张有效表零曲线图/图注误检）、Transformer（`arxiv-1706.03762.pdf`，29 章节 / 4 表零回归）与 DuckDB（`SIGMOD2019-demo-duckdb.pdf`，8 章节 / 0 表零回归）三篇真实公开论文上全面验证通过。

## 2026-12-15｜v2.3：移植并科研泛化原 FIA 5 项进阶工程能力
- 从 `backend/app/report/`（`pdf_cache.py` / `document.py` / `table_stitch.py`）移植并科研泛化 5 项通用机制（零财报硬编码）：
  1. **单次打开与共享渲染会话**：新增 `_inspect_pdf_document_once`（单次 `pypdf.PdfReader` 打开同时完成双轴预检、`/ToUnicode` 字体风险与书签抽取，实测 `open_calls == 1`）与线程安全 `PdfRenderSession`（OCR 多区域渲染复用同一 `pypdfium2` 句柄，且带 `_ACTIVE_HUNG_THREAD` 防死锁守卫）；
  2. **半有线表恢复（`semi_ruled_table`）**：新增 `_extract_unruled_rows_below_header`，当 `find_tables()` 遇到单行带框多列表头时沿列 Voronoi 区域向下恢复无框数据行并在段落/标题边界处安全终止（带单行方框正文呼应块反例保护）；
  3. **目录页识别与排除（`is_toc_page`）**：识别中英文目录页与点线引导条目，输出单条 `toc` 记录而不污染正文章节树与 `section_path`；
  4. **外部指令注入审计与 Token 分块预算**：新增 `_PROMPT_INJECTION_RE` / `detect_prompt_injection_blocks`（写入 `prompt_injection_suspect` 审计并保持原文原样输出），以及 `estimate_tokens` / `build_token_budget_plan`（沿 `<!-- block:` 锚点按 Harbor `16,384` 上限安全分块，`allow_heuristic=False` 诚实返回不可用）；
  5. **冻结阈值防漂移与主列对齐门禁**：新增 `FROZEN_THRESHOLDS`、`thresholds_match_frozen`、`verify_parse.py` `frozen_thresholds_drift` 校验、`key_column_alignment_matches` 与第 0 列数据类型冲突硬截断。
- 新增 5 组单元测试与反例，`pytest -v` 扩至 **29 passed**；两篇公开论文端到端评估耗时进一步下降且全部零回归。

## 2026-12-14｜v2.2：跨栏邮箱断块、竖排单字戳、编号去重与密集数字分列
- 新增 4 项跨版式共性修复（[parse_scientific_pdf.py](scripts/parse_scientific_pdf.py)）：
  1. `_pdfplumber_extract_words_adaptive` 透传 `upright` 标志并由 `WordBox.rotation` → `TextLine.rotation` → `TextBlock.rotation` 传递，自动识别并过滤 `A`/`2`/`]` 等竖排单字符 arXiv 侧边戳（禁止竖排与正立文本跨行粘连）；
  2. `_group_words_to_blocks` 在合并文本行前检测下方长行是否横跨 `>= 2` 个并列窄块或大幅向左越界，禁止把全宽作者邮箱行或注释粘进最右侧窄块（消除作者块与 `SIGMOD` p.2 图表重叠框）；
  3. `xy_cut_order_with_diagnostics` 在窄标题横向横跨下方 `>= 2` 列作者网格时强制先切标题再切作者列，修正 `Attention Is All You Need` 标题与首名作者次序；
  4. `build_scientific_section_index` 采用剥离前导序号的标题键去重同页书签与编号标题（`arxiv-1706.03762.pdf` 章节从 38 条去重为 28 条）；`_merge_line_words_to_fragments` 收紧密集表列容差至 `max(3.0, 0.45 * med_h)` 并保持 `±`/`[CI]`/科学计数指数粘连。
- 新增 4 项单测与反例（`pytest -v` 扩至 **24 passed**），两篇真实论文端到端 `verify_parse` 全项通过。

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
