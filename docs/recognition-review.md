# 识别异常复核

解析结果出现未读单元格、原生字符与符号冲突、上下文异读、正文异读、CID 乱码或 OCR 失败区域时，验证器生成逐项清单并保留预览。已发布版本继续提供正式读取。新规则从重新解析的版本起生效。

1. 读取 `GET /v1/parse/documents/{doc_id}/publication`，保留 `publication_generation`、`preview.run_id` 和 `preview.review_items`。页码和表序号从 1 开始，`row_index` 和 `col_index` 从 0 开始。清单仅保存位置和原因，页级异常只列一次。
2. 用 `GET /v1/parse/documents/{doc_id}/preview?run_id=...` 对照同一版块和本机原件。候选只供核对。正文复读仅针对本地 OCR 的部分短行和数字密集行，每页最多 4 行，每行使用两种边距。两次一致的异读仍需核对。没有触发复读不代表已验证。受信任的解析适配器可在提交前将独立比对发现的分歧记入块的 `metadata.lines[]`，保留原有行号和边框，设置 `review_reason` 为 `ocr_numeric_conflict` 或 `ocr_text_conflict`。只对应到段落时不要编造行级证据。
3. 无法确认时保留预览。需要修正内容时重新解析并复核新版。仅在确认全部可按原结果采用时，向 `POST /v1/parse/documents/{doc_id}/publication/publish` 提交下列字段。示例为只有一项的合成对象。

```json
{
  "parse_run_id": "example-run",
  "publication_generation": 2,
  "reviewer": "example-reviewer",
  "reason": "已对照该版原页",
  "review_decisions": [
    {"item_id": "example-run:1", "decision": "accept_as_is", "reason": "已确认该格确为空白"}
  ]
}
```

提交使用读取时的租户和版本。服务端在切换正式版本的事务里检查清单，拒绝漏项、重复、跨版本决定和过期代次。复核通过时保留原验证结论，决定随 `run_published` 事件记录。复核人字段由宿主提供，宿主负责身份认证及授权。理由请勿写入原始读数、签字或客户信息。没有逐项异常的旧流程沿用原契约。

产品的单份文档复核与软件定版分开。严格发布验收仍会阻断存在未决识别项的实样。历史检查只读保留，禁止用测试审批代替业务复核。
