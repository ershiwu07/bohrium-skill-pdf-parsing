# 赛题一：科研 PDF 文档解析参赛规格摘要（Track 1）

- **赛题 ID**：`product-arena-08-3027d350`（`ARMI:2611.000030v16`）
- **第 1 期截止**：2026-12-15 24:00（北京时间）
- **公开仓库**：https://github.com/ershiwu07/bohrium-skill-pdf-parsing
- **评审策略**：`llm_judge_topic_markdown`（满分 100 分 + GitHub 公开链接最高 5 分）
  - 实际效果 40（完成度 15 + 正确性 15 + 完整性 5 + 可核验性 5）
  - 使用增益 25（质量增益 15 + 效率增益 5 + 增益可验证性 5）
  - 创新增益 15（新增能力 5 + 方法改进 5 + 创新证据 5）
  - 可靠体验 10（调用易用 3 + 运行稳定 4 + 异常处理 3）
  - 生态贡献 10（文档完整 3 + 可复用性 4 + 推广价值 3）

## 四大核心目标
1. **提得全**：逐字提取正文、图表题注、脚注、参考文献，剔除页眉页脚与行号噪声。
2. **排得对**：修正双栏/多栏、通栏图/表混排与跨页阅读顺序。
3. **拆得清**：还原多级章节层级、三线表/合并单元格/跨页续表，以及公式上下标与希腊字母。
4. **核得回**：保留页码与 `bbox` 定位，如实标注扫描件/CID 乱码/加密页/图片表格等不可靠区域。

## Harbor 运行时与提交硬约束
- 安装路径：`/skills/weekly-skill`，由 `DeepSeek Harness` 在 **3 个固定科研案例 × 3 次重复**上运行对比（基础 Agent vs Skill Agent）。
- 预算上限：**64 次模型请求 / 900 秒 / 16,384 tokens per response**。
- 输入输出：读取 `/input/case.json` 与 `task.md`（直接收到原始 PDF，无预提取答案层），写入 `/app/output/result.json`（**必须完整保留原 `output_contract` 所有字段及 `case_id`**，并如实记录 `status`、`sources`、`uncertainty` 与修改记录）。
- 容器预装工具：`scientific-python`、`pdf-text-tool`、`pdf-render-tool`、`ocr-tool`、`font-discovery`、`latex-compiler`、`office-renderer`、`browser-automation`。
- 提交包红线：根目录须含 `SKILL.md`（合法 YAML frontmatter）、`SUBMISSION.md`（好任务/好作品/好效果）、`GITHUB_URL.txt`；仅允许 UTF-8 文本文件（≤ 50 文件、单文件 ≤ 500 KB、总量 ≤ 2 MB、无符号链接、**严禁提交任何 `.pdf` 等二进制文件**、无预制正式答案、无凭证）。

## 只读参考路径
- 总控规格与调研提示词：`C:\Users\28065\WPSDrive\1880354518\WPS云盘\竞赛\02-FIA-玻尔大赛Skill版\research-prompts\03-pdf-parse-bohrium-prompt.md`
- FIA 可复用源码：`C:\Users\28065\WPSDrive\1880354518\WPS云盘\竞赛\02-FIA-玻尔大赛Skill版\backend\app\report\`（`document.py`、`table_stitch.py`、`pdf_cache.py`、`ocr.py`）
