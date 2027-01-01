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

## 区域和正文复核

- 对错位文字层，只有在两种分辨率下都能用复读一致的定位行或连续矢量线解释区域墨迹，且所用行能定位到最终正文时，才登记为已解释。依据保存在块的 `ocr_region_evidence`。裁切缺字、图像重叠、表格遮罩或无法确认时保留 `ocr_region_failure`。可用的 `region_reason` 包括 `image_overlap`、`masked_table`、`line_not_confirmed`、`line_not_located`、`uncovered_ink` 和 `unverified_region`。
- 正文已有两次异读不一致时，可再扩大边距复核。`ocr_unconfirmed_fragment` 表示极短片段墨迹稀少且四次复读均空，可能存在定位偏差。它没有可替换的读法。长段中的可疑片段也保留供核对。没有匹配到段落的异常行在 `unassigned_ocr_reviews` 中按页保留。跨页段落以异常行自身页码为准。
- 非扫描表格中的窄竖条只有在两次渲染都匹配同一条跨行矢量格线、未发现字符或其他墨迹时才按空位处理。此时 `ocr_visual_blanks` 记录 `blank_basis=cross_row_vector_rule`，空位不能当零值使用。
- 基线检查超限时，`[check][drift]` 分开列出总块、段落、表格及其他块的变化，并区分块起点、物理页、跨页范围和内容证据。旧基线缺少物理页统计时，不据此推断丢页或自动换算容差。
- 少量拉丁字符夹在中文正文中时，单一语种比例告警不直接触发整页覆盖。仅单栏、无其他行级异常且两个原生提取器逐字逐坐标吻合的页面可记录 `native_script_verified`。有表格时另核对排除表格后的正文，单元格仍独立检查。插图与正文分离时保留图内 OCR 行及异读。跨界、正文有未决异读、强制 OCR、显式图片区域识别和隐藏文字等情形继续走原路径。该标记只证明文字层相互印证。
- `image_overlap` 的 `image_detail` 区分图内无对应行、图内或图外剩余墨迹、已有行异读和缺少复读证据。`review_bbox` 只缩小查看范围，完整来源仍以原 `bbox` 为准。
- 对 `ocr_unconfirmed_fragment`，`fragment_evidence` 区分存在深色墨迹、证据不足和至少三页同位置图像区域像素相同。后者用文档内的 `fragment_group` 和 `fragment_pages` 提示并排比对。重复出现不能证明属于水印，仍须逐项处理。
- 错位文字层整页识读后，若邻行之间有独立长行墨迹却没有定位行，标记 `missed_ocr_line`。双分辨率一致只生成候选。单栏常规解析还会用独立渲染器检查裁切和相邻行上下文。仅几何位置、完整读法、段落顺序均吻合且不含数字的普通正文可补回，依据保存在 `ocr_region_evidence`。若补回行无法定位到最终段落，重新标记待审。此检查不保证发现所有漏行。确认缺字时须修订后重跑，不应接受原样发布。
- 同位重复底图出现不同横读时，若至少三页逐页证实相同角度的两条斜向长行，且能完整映射到原正文，横读移到 `unassigned_ocr_reviews`，标记 `background_excluded`。预览仍提供原读和坐标。不得据此推断水印含义。
- 数字密集行的单字符异读会触发复核。只有候选与原框内两种原生读取的字形、位置和可见性完全一致且能逐行对应时，才使用核实后的文字。保留 `ocr_original` 和初读置信度。显式强制整页 OCR 保留原路径。
- 历史标注中的 CID 占位和 Unicode 替代字符会触发 `undecoded_anchor`。AI 辅助生成拒绝写入这样的审批，已批准的旧标注在队列检查和评分中仍会被拦截。须定位原页、表格和单元格，用受控证据核对替代标注，再重新审批，不能沿用旧签审或删除锚点来提高分数。
