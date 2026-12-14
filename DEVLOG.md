# DEVLOG — 赛题一：科研 PDF 文档解析 Skill

## 2026-12-14｜初始化赛道仓库与规格核对
- 新建公开 GitHub 仓库：https://github.com/ershiwu07/bohrium-skill-pdf-parsing （HTTP 200 免登录访问已验证）。
- 拉取并核对赛题 `product-arena-08-3027d350`（`ARMI:2611.000030v16`）官方题面与 Harbor 运行时契约，沉淀至 `SPEC_SUMMARY.md`。
- 完成玻尔深度调研提示词初稿（`03-pdf-parse-bohrium-prompt.md`）。
- 下一里程碑：
  - v1：构建 `SKILL.md`、块级锚点与状态规范、确定性 PDF 解析与校验器（`scripts/parse_scientific_pdf.py`、`scripts/verify_parse.py`）、单元测试与 preflight 自检；
  - v2：融合玻尔深度调研结论，运行跨版式离线对照实验与反例回归，推送 GitHub 并执行 `playground submit --dry-run`。
