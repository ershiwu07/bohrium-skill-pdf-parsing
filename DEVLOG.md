# DEVLOG — 赛题一：科研 PDF 文档解析 Skill

## 2026-12-14｜v1：确定性解析骨架、块级契约、单测与预检就绪
- 新增 `SKILL.md`（YAML frontmatter + 四维确定性 Harbor 流水线）与 `SUBMISSION.md`（好任务/好作品/好效果）。
- 新增规范文档与最小结构样例：
  - `references/parsing_contract.md`：区块级锚点标准（`page`、`physical_page_id`、`bbox`、`section_path`、`extraction_method`、`confidence`）、不可读/乱码诚实标注枚举与跨页续表门禁。
  - `references/illustrative_example.json`：标明仅作输出结构示意（非正式评测样例）。
- 实现纯标准库核心 + 可选后端适配器 `scripts/parse_scientific_pdf.py`：
  - 可读性与加密/权限前置分级（`unreadable_pdf`、`encrypted_password_required`、`owner_restricted_opened`）；
  - 递归 XY-Cut（含无宽跨块先分栏、宽跨块划分与微越界腐蚀回退）重建多栏/通栏混排阅读顺序，并支持表格按阅读顺序内联定位与表内文本去重；
  - 跨页重复率页眉/页脚、外边距行号与侧边竖排时间戳过滤，同时保护底部学术脚注与图表题注；
  - 三线表（booktabs）水平线 + 数据行 X 投影与 Voronoi 列领地跨列还原，以及去金融硬编码的 8 特征 / 硬截断 / 5 后验守恒跨页续表拼接（含 `GriTS`）；
  - 正文字号加权聚类与多风格中英文学术章节树；
  - 零 LLM 文本层健康度检测（`(cid:...)`、PUA `\ue000-\uf8ff`、`\ufffd`、控制字符）局部坏块隔离与单工人预算受控选择性 OCR 影子通道（`promoted_to_verified = False`）；
  - 动态保留 `case.json` 中 `case_id` 与 `output_contract` 全字段。
- 实现 `scripts/verify_parse.py`（结果契约校验与 `--preflight` 提交包合规预检）及 `tests/test_pdf_parsing.py`（11 项单元与内存生成 PDF 端到端集成测试，仓库零二进制 `.pdf`）。
- 下一步（等待玻尔深度调研报告后推进 v2）：
  - 融合玻尔深度调研报告结论，开展跨版式公开科研 PDF 对照实验与反例回归；
  - 推送 GitHub 并执行 `playground submit --dry-run`。

## 2026-12-14｜初始化赛道仓库与规格核对
- 新建公开 GitHub 仓库：https://github.com/ershiwu07/bohrium-skill-pdf-parsing （HTTP 200 免登录访问已验证）。
- 拉取并核对赛题 `product-arena-08-3027d350`（`ARMI:2611.000030v16`）官方题面与 Harbor 运行时契约，沉淀至 `SPEC_SUMMARY.md`。
- 完成玻尔深度调研提示词初稿（`03-pdf-parse-bohrium-prompt.md`）。
