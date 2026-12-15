# 赛题一提交说明｜科研 PDF 文档解析 Skill（`bohrium-skill-pdf-parsing`）

- **赛题 ID**：`product-arena-08-3027d350`（官方规范 `ARMI:2611.000030v16`，评分策略 `llm_judge_topic_markdown`）
- **公开仓库**：https://github.com/ershiwu07/bohrium-skill-pdf-parsing
- **当前版本**：v2.4（跨版式盲测泛化修复 + FIA 进阶工程能力移植 + 33 项单测与反例 + 三篇真实公开论文端到端验证）

---

## 一、好任务（问题定义与科研场景价值）

科研人员与自动化文献 Agent 处理陌生学术 PDF 时，普遍面临五类共性机制失真：
1. **双栏/三栏与混排错序**：对齐段落空隙被横切、居中双栏作者网格与左对齐正文错序、第 1 页大字号论文标题因与奇数页页眉同名而被误滤；
2. **紧凑字距词间黏连**：固定 `x_tolerance` 对紧密排版的 `pdflatex`/ACM 字体产生大面积粘连（如 `Theimmense...`、`Providedproper...`）；
3. **学术噪声、脚注、参考文献与底部章节混判**：底部加粗编号大标题（`2 DESIGN AND IMPLEMENTATION`、`3 Model Architecture`）或 `[1] ...` 参考文献条目与真实底部脚注（`∗ Equal contribution`、`1 https://...`）混淆；
4. **图表矢量框/热力图误检与退化表抢占**：流程图方框或注意力微网格误报为 `lattice_table`，以及退化 1 列线框表抢占三线表导致未走 X-投影分列；
5. **编码坏块与权限边界失守**：缺失 `/ToUnicode` 与真实 `(cid:n)`/PUA/`\ufffd` 混淆、`NFKC` 破坏 `μ`/`²`/`10⁻⁶`/`H₂O`、所有者权限 `DENIED` 被 OCR 绕过及非幂等超时。

本 Skill 在 Harbor 预算上限（64 次请求 / 900s / 16,384 tokens）下，以**纯确定性 Python 流水线（默认 0 次 LLM 请求，硬门禁上限 `<= 4` 次）**围绕「**提得全、排得对、拆得清、核得回**」完成全链路解析与自校验。

---

## 二、好作品（核心机制与工程架构）

坚持「从版面几何、字体分布、权限契约与统计不变性解决一类科研版式问题」，零期刊/样本硬编码：

1. **双轴前置预检与权限非绕过（`preflight_pdf`）**：将认证状态与 `extract_permission` 解耦；`DENIED` 或解锁失败时严格停机，严禁以渲染 + OCR 绕过。
2. **自适应词距与排版保真（`_pdfplumber_extract_words_adaptive`、Zero-NFKC）**：基于字号比例缩放词间容差（`x_tolerance_ratio=0.16`，旧版回退至页内中位字号估算），并全程保留原始 Unicode 科研符号（Zero-NFKC）。
3. **宽障碍分层 XY-Cut 与列制式边界切分（`xy_cut_order_with_diagnostics`）**：
   - 含 `>= 55%` 宽障碍时仅按宽障碍 Y-带切层；无宽障碍时仅在 `x_bands` 存在垂直 Y 重叠才做垂直分栏，并在相邻水平带的列区间出现非左对齐制式跃迁（`min_iou < 0.50` 且非齐左包含）时切分不同列布局区（如居中作者网格 vs 左对齐正文）；
   - 先做题注与「排版受约束脚注（排除加粗/大字号编号标题及常规字号 `[n]` 文献条目，兼容 `\u2217` 星号算符）」保护，再过滤跨页页眉页脚（排除 `>= 1.15 * body_size` 主标题）、外边距行号与竖排戳；发射层重编 `[0..M-1]` 连续 `reading_order` 排列。
4. **结构化章节树、图框抑制与三线表优先通道（`build_scientific_section_index`、`extract_booktabs_tables_from_page`、`ScientificTableStitcher`）**：
   - 章节识别拒绝少于 2 个字母/汉字的孤立符号与单字母图注（`A`、`L C`、`?`），并禁用图/表区域及首页标题-正文间作者带的无编号字体聚类回退；
   - `lattice_table` 与 `booktabs_vector` 统一过滤 `< 2` 列、无 `>= 2` 列非空数据行、混排 `90°/270°` Y 轴标签的 2D 矢量图框与中位列宽 `< 16pt` 的 `>= 12` 列热力图；按水平 X-band 分组两栏并排三线表，支持 `1..3` 行全表头盒式表的半有线恢复及嵌套子表去重；支持 `cells` 矩阵、`header_path`、HTML 往返检验与 8 特征/5 守恒跨页+同页跨栏续表拼接。
5. **三层文本健康路由、字体权重泛化、安全审计与硬门禁（`assess_text_health`、`verify_parse.py`）**：
   - 区分 `healthy` / `warning + SUSPECT` / `corrupted + QUARANTINED`，并保留 `prompt_injection_suspect` 审计与目录页 `is_toc_page` 防章节污染；`_font_is_bold` 覆盖 Type1/TeX 粗体权重（`Medi`、`Demi`、`CMBX`/`SFBX`/`LMBX`/`BX\d`）并在 `_group_words_to_blocks` 按旋转差异切分侧边戳；
   - 新增单次打开检测（`_inspect_pdf_document_once`）、可复用 OCR 渲染句柄（`PdfRenderSession`）、半有线表恢复（`_extract_unruled_rows_below_header`）、16,384-token 分块预算规划（`build_token_budget_plan`）、冻结阈值漂移校验（`FROZEN_THRESHOLDS` / `frozen_thresholds_drift`）及主列语义/顺序核验（`key_column_alignment_matches`）；
   - Markdown 与 `structure.json` 通过 `<!-- block:<id> ... -->` 100% 双向覆盖；内置 `DeadlineBudget` 与 `checkpoint.jsonl`。

---

## 三、好效果（v2.4 实测结果与适用边界）

1. **自动化单元测试（`pytest -v`）**：**33 passed**（0 failed / 0 skipped），覆盖 v2–v2.3 全部契约与反例及 v2.4 新增的 Type1/TeX 粗体识别与常规字体反例、2D 曲线图混排/Y 轴标签拦截与纯正立/纯横置表格反例、多行表头半有线恢复与子框去重、以及横线夹图注防误检与跨规则隔离。
2. **提交包预检（`verify_parse.py --preflight .`）**：纯文本 UTF-8、无二进制/PDF/符号链接，文件数与体积均大幅低于 Harbor 限制。
3. **故障注入与阅读顺序消融（`evaluate_parsing.py --run-offline-bench`）**：
   - `A01–A11`：**11 / 11 全部通过**（`ok: true`）；
   - 双栏混排对齐间隙消融：`baseline_naive_yx` F1=`0.625` / 交错率=`0.6667` → `skill_v2_full` **F1=`1.0` / 交错率=`0.0`**。
4. **真实公开科研论文实测对比（PDF 存放在仓库外 `D:\bohrium-skills\.tmp\eval_pdfs`）**：
   - **`SIGMOD2019-demo-duckdb.pdf`**（4 页，`0.428s`，`verify_passed=True`，0 errs / 0 warns，`repeat_content_sha256_match=True`）：
     - 首块即准确输出 `# DuckDB: an Embeddable Analytical Database` → 两位作者与邮箱 → `# ABSTRACT` → 左栏 → 右栏；
     - `sections_detected = 8` 零杂质（`2 DESIGN AND IMPLEMENTATION` 完整保留，无作者名/问号误入）；`tables_detected = 0`（清除 p.3 全部 3 个架构图空框误报）；正文字词空格完整还原。
   - **`arxiv-1706.03762.pdf`**（15 页，`1.587s`，`verify_passed=True`，仅 p.4 孤立 `(cid:80)` 诚实警告，`repeat_content_sha256_match=True`）：
     - 全文词间空格还原（`Provided proper attribution is provided...`）；
     - `tables_detected = 4`（准确命中全文唯一 4 张真实三线表：`p.6` 4 列、`p.8` 4 列、`p.9` 修复为 `7` 列 23 行 `booktabs_vector`、`p.10` 3 列，并清除了 p.13–15 注意力热力图微网格误检）。
   - **`arxiv-1512.03385.pdf`（v2.4 新增跨版式盲测，ResNet，12 页，`1.748s`，`verify_passed=True`，0 errs / 0 warns，`repeat_content_sha256_match=True`）**：
     - 凭 `_font_is_bold`（识别 `NimbusRomNo9L-Medi` 权重）与旋转差异分行切分，完整召回全部 **`15` 个真实章节**（含无 `X ` 污染的 `1. Introduction`、`3. Deep Residual Learning`、`4. Experiments` 及附录 `A/B/C`）；
     - 经 2D Y 轴旋转框抑制、两栏并排水平线独立成组、横线间图注隔离及嵌套子框去重，准确提取 **`15` 张有效实验表格**（0 曲线图框误检、0 图注伪表、0 嵌套残框，p.12 两栏并排 Localization 三线表完整还原）。
5. **诚实说明适用边界**：当前在 Windows 环境实测通过 `pypdf`、`pdfplumber`、`pdfminer`、`pypdfium2`、`PIL`、`numpy` 通路；Harbor Linux 容器内的 PyMuPDF（`fitz`）、`pdftotext`、`Tesseract`/`RapidOCR` 引擎与官方隐蔽测试集尚未直接运行。
