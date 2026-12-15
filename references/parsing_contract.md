# 解析与交付契约 v2.6

## 输入与产物

按 [SKILL.md](../SKILL.md) 运行。Agent 同时阅读任务文字和 case.json。脚本只读取传入的文件。相对 PDF 路径按 case 文件所在目录解析。多个候选且没有明确路径时，用任务指定的 `--pdf` 消除歧义。

- `--out` 指向最终 JSON。开放契约保留完整解析结果，含 case_id、status、sources、uncertainty、modifications 和 execution。
- `--work-dir` 下生成 parsed.md、structure.json 和运行检查点。检查点用于诊断，每次运行重置。结构文件包含正文块和表格，定位问题时应按需切片。
- `--brief` 读回主文件及已指定的辅助文件，校验后打印短回执。独立复核时使用相同 `--case` 并传入 `--result`、`--structure`、`--md`。
- `additionalProperties: false` 的封闭契约只向主文件投影声明字段并保留 case_id。完整记录放入 structure.json 的 canonical。未指定结构路径时默认生成同名 .structure.json。若契约禁止 case_id，会显式报冲突。仅接收主文件的系统看不到未声明的审计信息。

## 动态字段

[scripts/output_contract.py](../scripts/output_contract.py) 支持字段名列表、带 name 的字段列表、普通模板和含 properties 的对象模式。普通模板的字段默认必填，对象模式按 required 处理。覆盖嵌套对象、数组、类型、枚举、常量、长度、数值上下界和附加字段限制。未实现完整 JSON Schema，如引用和组合约束。遇到不支持的约束时检查回执和 contract_validation，不应宣称完整兼容。

title 从文档标题推导，outline 和 headings 映射章节，references 取参考文献路径下的块。text、content、full_text、parsed_markdown 指向 Markdown。普通模板里留空的 summary 默认返回解析统计。若任务要求概括方法或结论，Agent 需用证据覆盖该字段。未能自动给出的必答字段标记为 pending_fields，空占位不能作为答案通过。

### 带证据补答

对于要求对象 answer 的任务，先查标题、行键、列头和单位。以[合成样例](illustrative_example.json)第二页为例，若问题要求 Beta 的 Score，answers.json 可写为

```json
{
  "answer": {
    "value": {"score": 88.5},
    "evidence": ["stitch_p1_to_p2_t0:2:0", "stitch_p1_to_p2_t0:2:1"],
    "reason": "第二页续表中 Beta 行与 Score 列的交点"
  }
}
```

```bash
python3 -B /skills/weekly-skill/scripts/parse_scientific_pdf.py --case /input/case.json --out /app/output/result.json --work-dir /app/work --answers /app/work/answers.json --brief
```

重新解析时一次传入全部补答。仅补契约请求的领域字段，不改写原始块和表格。证据引用 block_id 或 `table_id:row:column`，行列都从 0 起，包含表头。支持 0 和 false。引用需能解析，值需满足字段约束。计算题提供所有输入和推导说明。脚本无法判断任意答案与证据是否语义相符，Agent 负责核对。

## 回执与降级

| next_action | 处理 |
|---|---|
| FINAL | verified 为真且任务文字已满足时停止工具调用，说明输出路径和必要限制。 |
| PATCH | 查看 pending_fields、blocking 和相关证据，补充 answers 后再跑。此时校验可返回退出码 1。 |
| REPAIR | 按具体报错修复输入、契约或文件问题。避免原样重试。 |
| FINAL_LIMITED | 权限、时限或无法可靠提取等问题阻断任务，说明限制和缺失项。 |

默认软时限 600 秒、CLI 子进程硬时限 720 秒。每次运行单独计时，Agent 需自行控制多次调用的总预算。超时后以最新回执和主文件为准，工作目录可能残留上次的辅助文件。

## 证据与校验

页码从 1 起，坐标按 PDF 点记录，原点在显示页左上角。Markdown 正文锚点示意为 `<!-- block:ID page:N physical_page_id:PID bbox:x0,y0,x1,y1 method:METHOD -->`。跨页表锚点含页范围，逐格来源见 cells[].sources。结构校验检查锚点和对象能否双向定位，并核对来源、坐标、顺序、表格矩阵、HTML 合并位置、续表记录和摘要。

原生文本的 confidence 为 null。路由分数是启发式指标。QUARANTINED 表示字符层损坏，查看隔离记录。OCR 候选保存在 ocr_shadow，标为 ocr_shadow_unverified。禁止绕过提取限制。partial_with_honest_annotations 允许可追溯的局部缺失，partial_with_ocr_shadow 不表示 OCR 已经核实。
