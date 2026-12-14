# 赛题一提交说明｜科研 PDF 文档解析 Skill（`bohrium-skill-pdf-parsing`）

- **赛题 ID**：`product-arena-08-3027d350`（官方规范 `ARMI:2611.000030v16`，评分策略 `llm_judge_topic_markdown`）
- **公开仓库**：https://github.com/ershiwu07/bohrium-skill-pdf-parsing
- **当前版本**：v2（深度调研工程落地 + 跨版式消融/故障注入 + 公开论文实测验证）

---

## 一、好任务（问题定义与科研场景价值）

科研人员与自动化文献 Agent 处理陌生学术 PDF 时，普遍面临五类机制性失真：
1. **双栏/三栏与通栏图表混排交错**：当双栏存在对齐段落空隙而页面含通栏标题或 `figure*` 跨栏图时，普通自上而下切片或未隔离宽障碍的切割会把左右栏交叉读乱；
2. **学术噪声与有效元素混淆**：页眉、页脚、线性变化页码、稿件行号和 arXiv 侧边竖排戳污染正文；简单按上下比例裁剪又会误删页面底部的学术脚注与图表题注；
3. **三线表（booktabs）与跨页/跨栏续表断裂**：无竖线三线表跨栏头、含 `±`/`[CI]` 置信区间碎片，以及跨页或同页跨栏续表（重复表头、仅重复叶子表头或无表头续接）易被错列或丢行；
4. **文本层编码缺陷与权限边界误处理**：缺失 `/ToUnicode` 但可读的正常文本与真实 `(cid:n)` / PUA / `\ufffd` / 控制字符坏块混为一谈，且 Unicode `NFKC` 归一化会悄悄篡改 `μ`、`²`、`10⁻⁶`、`H₂O`、`−` 等科研符号；同时所有者权限受限（禁止提取）不可靠渲染 OCR 绕过；
5. **非幂等性与预算超时失控**：900s Harbor 运行时下若缺少原子落盘、检查点与软/硬预算保护，长扫描件容易中途崩溃或产生不可核对的 Markdown。

本 Skill 在 Harbor 预算上限（64 次请求 / 900s / 16,384 tokens）下，以**纯确定性 Python 流水线（默认 0 次 LLM 请求，硬门禁上限 `<= 4` 次）**围绕「**提得全、排得对、拆得清、核得回**」完成全链路解析与自校验。

---

## 二、好作品（核心机制与工程架构）

坚持「从版面几何、字体分布、权限契约与统计不变性解决一类科研版式问题」，零期刊/样本硬编码：

1. **双轴前置预检与权限非绕过（`preflight_pdf`）**：
   - 将认证状态（`OPEN` / `UNLOCKED_EMPTY_USER_PASSWORD` / `UNLOCKED_USER_PASSWORD` / `PASSWORD_REQUIRED` / `PASSWORD_INVALID` / `CORRUPT_PDF`）与提取权限（`ALLOWED` / `DENIED` / `UNKNOWN`）严格解耦；当 `extract_permission == "DENIED"` 时直接返回 `permission_denied`，**严禁**以渲染 + OCR 绕过。
2. **宽障碍分层递归 XY-Cut 与噪声审计（`xy_cut_order_with_diagnostics`、`classify_page_noise_and_roles`）**：
   - 先保护图表题注、底部学术脚注与展示公式，再通过跨页归一化重复率、线性页码拟合（`a * page + b`）、外边距行号序列与竖排戳过滤噪声写入审计数组 `noise_blocks`；
   - 在含 `>= 55%` 宽障碍（标题、`figure*`）的页面，仅在宽障碍 Y-带边界处切层，避免双栏/三栏对齐段落空隙触发水平横切交错；非表块过滤后重新编号严格 `[0..M-1]` `reading_order` 排列，歧义回退标出 `reading_order_uncertain`。
3. **三层文本健康度启发式路由与 Zero-NFKC 局部隔离（`assess_text_health`）**：
   - 全程保留原始 Unicode 科研符号（Zero-NFKC），原生文本 `confidence = null`（`NATIVE_UNVERIFIED`）；
   - 按 `100 * clip(1 - 2*r_repl - 1.5*r_pua - 2*r_ctrl - 2*r_cid - 0.5*r_script - 0.25*d_extract - 0.2*font_risk, 0, 1)`（显式标注为路由启发式而非校准概率）划分三层：`healthy` 零容忍；`warning + SUSPECT`（如纯缺 `/ToUnicode` 元数据警告，或长科研段落内含孤立 `(cid:80)` 数学求和号）保留正文并显式写入 `unreliable_regions`/`uncertainty`（`partial_symbol_encoding_suspect`）；`corrupted + QUARANTINED` 将 `raw_text` 与 `normalized_text` 置 `null`，把转义证据隔离于 `quarantine`，保障健康邻块完整。短 clean 块（`<= 20` 非空白字符）走 `INCONCLUSIVE_SHORT_BLOCK` 守卫防误伤。
4. **结构化表格矩阵、HTML 可逆序列与跨页/跨栏续表拼接（`build_table_cell_matrix`、`ScientificTableStitcher`）**：
   - 支持有线表与无竖线三线表，片段合并保留 `±`/`+/-`/`[CI]`，输出含 `header_path`、`sources`、`span_unresolved` 的 `cells` 矩阵及 HTML（含往返校验 `html_rt=True`）；
   - 同时覆盖跨页续表与同页左栏底->右栏顶续表，通过 8 项几何语义特征、显式硬截断、5 项强制后验守恒门禁与 `stitch_audit.removed_duplicate_rows` 审计，确保行列与数值零丢失。
5. **非侵入式 HTML 注释锚点、预算检查点与 12 项硬门禁（`verify_parse.py`）**：
   - Markdown 与 `structure.json` 通过 `<!-- block:<id> page=<p> bbox=[...] method=<m> -->` 实现 100% 双向映射（`md -> json` 与 `json -> md`）；
   - 内置 `DeadlineBudget`（`600s` 软超时 / `720s` 硬超时 / `45s` 收尾预留）、`SKIPPED_BUDGET` 优雅降级、`_atomic_write_text` 原子写入与 `checkpoint.jsonl`。

### 仓库结构
- `SKILL.md`：v2 Harbor 执行工作流与参数规范（`--case` / `--structure-out` / `--work-dir` / `--soft-timeout` / `--hard-timeout`）
- `SUBMISSION.md` & `DEVLOG.md`：赛题提交说明与迭代研发日志
- `references/parsing_contract.md`：v2 块级锚点、双轴预检、三层健康状态、表格矩阵与 12 项硬门禁规范
- `references/research_summary.md`：文献依据、容器能力边界与启发式阈值汇总
- `references/test_manifest.json`：开源评测清单 `S01–S12` 与故障注入类 `A01–A11` 索引（无二进制文件）
- `references/illustrative_example.json`：通过 `verify_parse.py` 校验的 v2 最小输出示意（非正式测试案例）
- `scripts/parse_scientific_pdf.py`：核心确定性解析流水线与可选后端适配
- `scripts/verify_parse.py`：12 项契约/几何/隔离/双向锚点校验器与 `--preflight` 包预检器
- `scripts/evaluate_parsing.py`：离线消融评测、`A01–A11` 故障注入套件与目录级 PDF 重复性/契约评估器
- `tests/test_pdf_parsing.py`：17 项单元、端到端合成 PDF 及负向反例自动化测试

---

## 三、好效果（实测验证结果与适用边界）

1. **自动化单元测试（`pytest -v`）**：
   - 在 `D:\bohrium-skills\bohrium-skill-pdf-parsing` 运行 `pytest -v`：**17 passed in 0.70s**（0 skipped / 0 failed），覆盖宽障碍双栏/三栏 vs 单栏反例、双轴加密与权限非绕过、`INCONCLUSIVE_SHORT_BLOCK` 与 Zero-NFKC、三层文本健康与未记录坏块反例、表格矩阵与同页跨栏续表、断链锚点/`raw_text` 泄露/`model_requests > 4`/虚假 `HUMAN_VERIFIED` 负向反例、软超时 `SKIPPED_BUDGET` 与确定性哈希复现。
2. **故障注入与阅读顺序消融（`scripts/evaluate_parsing.py --run-offline-bench`）**：
   - `A01–A11` 故障注入套组：**11 / 11 全部通过**（`ok: true`）；
   - 混排双栏对齐间隙基准对比：`baseline_naive_yx` 得 `successor_pair_f1 = 0.625`、`kendall_tau = 0.9444`、`block_id_ned = 0.2222`、`cross_column_interleave_rate = 0.6667`；`skill_v2_full` 达到 **`successor_pair_f1 = 1.0`**、**`kendall_tau = 1.0`**、**`block_id_ned = 0.0`**、**`cross_column_interleave_rate = 0.0`**、`verify_passed = true`。
3. **真实公开科研论文实测（PDF 下载于仓库外临时目录 `D:\bohrium-skills\.tmp\eval_pdfs`）**：
   - `arxiv-1706.03762.pdf`（15 页，SHA-256 `bdfaa68d8984f0dc02beaca527b76f207d99b666d31d1da728ee0728182df697`）：耗时 **2.026s**，提取 166 块、过滤 16 噪声块、识别 13 表 / 37 章节，**`verify_passed: true`**（0 errors，仅在含孤立 `\sum` `(cid:80)` 符号的 `p4_b12` 诚实给出 1 条 `suspect_block_has_isolated_glyph_defect:p4_b12` 警告而完整保留上下文）、**`repeat_content_sha256_match: true`**（Markdown 69,966 chars vs 裸 `pypdf` 39,600 chars）。
   - `SIGMOD2019-demo-duckdb.pdf`（4 页，SHA-256 `43fd71e165449dfce26f3e15b7c6452ac6c7f3bbedfaac41fd30949bb4bbbd9a`）：耗时 **0.435s**，提取 45 块、过滤 5 噪声块、识别 4 表 / 13 章节，**`verify_passed: true`**（0 errors / 0 warnings）、**`repeat_content_sha256_match: true`**（Markdown 23,533 chars vs 裸 `pypdf` 20,253 chars）。
4. **提交包合规预检（`scripts/verify_parse.py --preflight .`）**：全部纯文本 UTF-8，无二进制/PDF/符号链接，文件数、单文件体积与总体积严格达标。
5. **诚实说明尚未覆盖的适用边界**：
   - 本地 Windows 环境未安装 PyMuPDF（`fitz`）、`pdftotext` 与 `Tesseract` / `RapidOCR`（`pypdf`、`pdfplumber`、`pdfminer`、`pypdfium2` 实测可用），因此容器内 `fitz` 与 OCR 真实引擎通路尚待 Harbor Linux 环境验证；
   - 尚未获取或运行官方 Harbor 隐蔽正式评测集及真实执行轨迹（严禁伪造评测轨迹或平台得分）。
