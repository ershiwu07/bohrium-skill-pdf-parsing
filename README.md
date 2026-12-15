# 科研 PDF 解析 Skill · v2.6

从科研 PDF 生成带页码和坐标的 Markdown、结构化正文、章节、表格及不确定项。参赛说明见 [SUBMISSION.md](SUBMISSION.md)，Agent 入口见 [SKILL.md](SKILL.md)。

## 本地运行

推荐 Python 3.12、pypdf 7.1.0、pdfplumber 0.11.10。解析不调用模型。PyMuPDF 可作为次选后端，pypdf 单独使用仅提供页级位置。离线 OCR 还需要 pypdfium2、Pillow 和 RapidOCR 或带相应语言包的 Tesseract。测试依赖 pytest 和 Pillow。

在仓库外准备 PDF 与输出目录。以下命令从仓库根目录执行，示例路径均可替换。

```bash
python -B scripts/parse_scientific_pdf.py --pdf /data/paper.pdf --out /data/out/result.json --work-dir /data/work --brief
python -B scripts/verify_parse.py --result /data/out/result.json --md /data/work/parsed.md --structure /data/work/structure.json
```

有任务文件时将 `--pdf /data/paper.pdf` 换成 `--case /data/case.json`，验证时也传相同的 `--case`。支持相对 PDF 路径。多个候选请按任务明确指定 `--pdf`。用 `--backend fitz` 或 `--backend pdfplumber` 单独检查后端，用 `--no-ocr` 关闭 OCR。

`--brief` 已含校验。读取 `next_action`，FINAL 表示文件通过程序检查，仍应确认任务文字要求。PATCH 表示尚有必答字段，按 [契约](references/parsing_contract.md) 补证。REPAIR 表示需要修复输入或校验问题，FINAL_LIMITED 表示权限、超时等限制。退出码 0 表示程序检查通过或只请求了写盘，1 表示校验未过，2 表示输入或执行失败。程序检查无法判定任意科研结论真伪。

## 复现

```bash
python -B -m pytest -q -p no:cacheprovider
python -B scripts/evaluate_parsing.py --run-offline-bench --tmp-dir /data/synthetic
python -B scripts/evaluate_parsing.py --pdf-dir /data/papers
python -B scripts/verify_parse.py --preflight .
```

请把 TEMP、TMP 设在仓库外。公开论文入口在 [清单](references/test_manifest.json)，示例结构见 [合成样例](references/illustrative_example.json)。测试集含合成故障与回归样例。真实批测禁用 OCR，每篇运行两次并比较内容摘要。重复性与结构校验均不能证明逐字准确率。

### 按单元格核对结果

人工对照原页，在仓库外建 checks.json。以 PDF 文件的 SHA-256 小写十六进制字符串为键，每个键对应一组抽查项。下例演示合成样例的格式，使用时替换键和标注。

```json
{
  "<sha256>": [
    {"page": 2, "caption_prefix": "Table 1", "row_key": "Beta", "header": ["Score"], "value": "88.5"}
  ]
}
```

```bash
python -B scripts/evaluate_parsing.py --pdf-dir /data/papers --checks /data/checks.json --backend auto
```

page 是目标单元格来源页，row_key 是首列原文。可将 header 换成从 0 起算的 column。值按原始字符串逐字核对，多义或缺失均失败。failed_checks 为从 0 起算的失败标注索引。请同时查看 cell_checks，未提供标注的文件只做结构和重复性检查。评测器独立读取检查文件，解析脚本不读取标注。
