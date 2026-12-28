# ParseCore 使用说明

## 适用读者

本文面向宿主产品开发、测试、实施和运维人员，说明如何把 ParseCore 作为解析中台使用。底层配置细节见 [configuration.md](configuration.md)，灰度部署见 [gray-deployment.md](gray-deployment.md)。

## 按场景查阅

- 首次启动与提交解析：看[快速启动](#快速启动)和[推荐解析流程](#推荐解析流程)。
- 结果待人工复核或正式发布：看[待审内容与正式发布](#待审内容与正式发布)。这条发布流程按产品需要启用，不是所有接入方的前置步骤。
- 按需扩展阅读页、质量诊断和字段：看[前端接入字段清单](#前端接入字段清单)与[Reader 最小渲染协议](#reader-最小渲染协议)。
- 按需排查本地 Provider、RAG 覆盖或 PDF 分片：看[Provider Comparison 产品字段](#provider-comparison-产品字段)、[Coverage 消费指南](#coverage-消费指南)和[大文件和超长 PDF](#大文件和超长-pdf)。
- 调整运行配置、鉴权、队列或部署：看[配置手册](configuration.md)、[灰度部署说明](gray-deployment.md)和[自检门禁](self-check-gate.md)。

## 使用形态

ParseCore 当前支持四种使用形态：

| 形态 | 适合场景 | 入口 |
| --- | --- | --- |
| 嵌入式 SDK | Python 产品内直接调用解析能力 | `parsecore.bootstrap.build_runtime` |
| HTTP API | 多产品共享解析服务 | `parsecore.cli serve` / ASGI `create_app` |
| Queue Worker | 大文件、长任务；生产使用前需完成目标环境验证 | `parsecore.cli worker` |
| CLI 工具 | 本地自检、压测、运维任务 | `python -m parsecore.cli ...` |

本地开发先使用默认 SQLite/inline 配置；需要独立 worker 时使用 `parsecore.queue.toml`。当前正式版本发布与待审内容读取仅支持 SQLite。Postgres/pgvector 可用于存储和索引联调，但正式版本原子发布、待审 run 读取和文档 run 隔离仍未实现/未验证；启用发布时，内置索引不支持 `rag` 产物 profile，不能据此认定生产发布链路可用。

## 快速启动

在仓库根目录创建虚拟环境并安装 API 与常用解析器依赖（Python 3.13 或以上）：

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[api,parsers]"
```

启动本地 API：

```powershell
.\.venv\Scripts\python.exe -m parsecore.cli serve --config parsecore.toml --host 127.0.0.1 --port 8090
```

检查服务：

```powershell
Invoke-RestMethod http://127.0.0.1:8090/health
Invoke-RestMethod http://127.0.0.1:8090/v1/runtime
Invoke-RestMethod http://127.0.0.1:8090/v1/parse/profiles
```

嵌入式 SDK 最小示例（输入文件由宿主提供）：

```python
from parsecore.bootstrap import build_runtime
from parsecore.models import ParseRequest

runtime = build_runtime("parsecore.toml")
outcome = runtime.submit(ParseRequest(
    doc_id="demo-doc", file_path="samples/demo.txt", media_type="text/plain",
    options={"profile": "auto"},
))
print(outcome.job.job_id, outcome.job.state)
document = runtime.get_document(doc_id="demo-doc", tenant_id="default")
```

## 推荐解析流程

### 提交作业、查状态、读结果

宿主默认采用异步 job：先把客户端文件上传到桥接入口，再用返回的服务端路径提交 job。以下例子用文本文件演示；Word、Excel、PDF 将文件名和 MIME 类型改成实际值。

```powershell
New-Item -ItemType Directory -Force .\samples | Out-Null
Set-Content -LiteralPath .\samples\demo.txt -Value "ParseCore demo: native text parsing." -Encoding UTF8
$upload = curl.exe -sS -F "file=@samples/demo.txt;type=text/plain" -F "doc_id=demo-doc" -F "profile=auto" http://127.0.0.1:8090/v1/parse/uploads | ConvertFrom-Json
$request = @{
  doc_id = "demo-doc"
  file_path = $upload.parsecore_server_file_path
  media_type = "text/plain"
  options = @{ profile = "auto" }
} | ConvertTo-Json -Depth 8
$job = Invoke-RestMethod -Method Post -ContentType "application/json" -Body $request http://127.0.0.1:8090/v1/parse/jobs
```

提交成功会返回 `job_id` 和 `state`。轮询该 job，直到 `done` 或 `failed`：

```powershell
$jobId = $job.job_id
for ($attempt = 0; $attempt -lt 60; $attempt++) {
  $status = Invoke-RestMethod "http://127.0.0.1:8090/v1/parse/jobs/$jobId"
  if ($status.state -in @("done", "failed")) { break }
  Start-Sleep -Seconds 1
}
if ($status.state -eq "failed") { throw "Parse job $jobId failed." }
if ($status.state -ne "done") { throw "Parse job $jobId is still $($status.state); check it again later." }
$status | Select-Object job_id, state
```

完成后读取 structured projection：

```powershell
$result = Invoke-RestMethod "http://127.0.0.1:8090/v1/parse/documents/demo-doc?projection=structured"
```

普通结果读取返回当前正式版本。若文档尚无正式版本，结果可能为空；若仍在复核中，可能读到上一正式版本。`job.state = done` 只表示任务执行完成，不表示该 run 已发布。需要消费这次待审结果时，再按下节核对 `publication`、预览指定 run 并根据产品审批流程发布。

普通发布仅接受尚未发布的稿件。重复发布当前稿或用最新代次重发已被替换的旧稿，均返回 HTTP 409。请求超时后先读取当前正式版本，确认目标是否已经生效，再决定是否需要重新复核。

同一文档并发处理时，自动发布会校验本次执行开始时的发布代次。迟到执行遇到冲突会失败，队列不会自动重试覆盖新稿。纯空白文本只产生自动标题，校验以 `empty_document` 拒绝，原正式版不变。差异对照使用上一次正式快照，跳过待审稿。暂存路径中的随机名不参与自动标题，缺少原文件名时使用文档编号。

JSON 提交的 `file_path` 是服务端路径，默认只允许对象存储目录内已存在的文件；客户端不要传本机路径。跨服务上传应使用 `/v1/parse/uploads` 返回的 `parsecore_server_file_path`。同步入口返回 `413 document_too_large_for_sync` 时切换到上传桥接和异步 job，不要反复提交同一个大文件。

### 待审内容与正式发布

只有宿主需要读取未发布内容或执行人工审核时才进入本节。SQLite 支持正式版本发布和待审 run 读取；Postgres/pgvector 联调配置不支持这条发布链路。

检查 publication：

```powershell
$publication = Invoke-RestMethod "http://127.0.0.1:8090/v1/parse/documents/demo-doc/publication"
```

若返回 `preview_run_id`，显式选择这个 run 查看待审正文：

```powershell
$runId = $publication.preview_run_id
$generation = $publication.publication_generation
Invoke-RestMethod "http://127.0.0.1:8090/v1/parse/documents/demo-doc/preview?run_id=$runId&projection=structured"
```

SDK 对应调用为 `runtime.get_document_preview(doc_id="demo-doc", parse_run_id=run_id, tenant_id="default")`。预览响应标注 `is_formal_version=false`、`pinned=false` 和 `served_run_id`；只允许读取指定文档、租户下已封存且可复核的未发布 run。预览不会替换普通 GET 返回的旧正式版本。没有正式版本时，普通 GET 仍不提供待审正文；已有 job 时可能返回 HTTP 200 和空正文，消费方应检查 `publication.is_formal_version` 与 `served_run_id`，不能只据 HTTP 状态认定已有正式结果。

人工核对后，提交选定的待审 run、复核开始时的正式版本代次和复核依据。

```powershell
$review = @{
  parse_run_id = $runId
  publication_generation = $generation
  reviewer = "reviewer-name"
  reason = "Checked source pages and confirmed this version."
} | ConvertTo-Json
Invoke-RestMethod -Method Post -ContentType "application/json" -Body $review "http://127.0.0.1:8090/v1/parse/documents/demo-doc/publication/publish"
```

复核期间若正式版本发生变化，服务返回 HTTP 409 和 `publication_rejected_stale`。重新读取 publication，对照最新正式版重新复核，再提交决定。仅替换代次自动重试会跳过复核。

`publication_generation` 应为非负整数，首次发布前为 `0`。传入时须同时指定待审 run，代次格式错误或缺少 run 会返回 HTTP 400。SDK 用 `runtime.publish_reviewed_run(doc_id="demo-doc", parse_run_id=run_id, expected_generation=generation, reviewer="qa-1")`。省略代次的旧调用沿用提交时读取的正式版本，只覆盖提交过程中的并发变化。

发布成功后，普通 GET、records 与导出读取同一正式 run。缺少必需产物或后端能力不能通过人工复核绕过；不要在未看过待审正文时自动调用 publish。

### 中小文档

不需要异步调度的中小文件也可使用同步 `/v1/parse` 入口直接取得解析响应；它适合单次请求或旧 parser-service 兼容场景。该入口不是宿主默认接入流程。

```powershell
curl.exe -sS -F "file=@samples/demo.txt;type=text/plain" -F "doc_id=demo-sync" -F "profile=auto" http://127.0.0.1:8090/v1/parse
```

### 大文件和超长 PDF

大文件使用上述异步 job 流程，并按文档类型显式选择合适的 profile；例如超大目录类 PDF 使用 `large-pdf-catalog`。以下命令为分片规划和异常 part 复跑示例：

解析完成后按需要读取 records、导出包或 part 视图。

规划 part：

```powershell
Invoke-RestMethod -Method Post -ContentType "application/json" -Body '{"target_pages_per_part":200}' "http://127.0.0.1:8090/v1/parse/documents/big-pdf/parts/plan"
Invoke-RestMethod "http://127.0.0.1:8090/v1/parse/documents/big-pdf/parts"
```

异常 part 复跑：

```powershell
Invoke-RestMethod -Method Post "http://127.0.0.1:8090/v1/parse/documents/big-pdf/parts/rerun" -ContentType "application/json" -Body '{"failed_only":true}'
```

### 宿主接入约定

- 默认传 `profile=auto`；灰度时记录请求策略与结构化结果 `profile_resolution.resolved_profile` 以便对比，仅在明确场景中覆盖策略。
- 新接入优先读取 `projection=structured`；兼容旧 parser-service 的消费者可继续使用 `compat`，`full` 主要用于排查。`reader`、`ir`、`coverage` 按对应场景选择。
- 将 `quality_signals` 作为可扩展字段保存或展示；遇到未知 signal code 时应兼容保留，避免把已知枚举写死为解析失败。
- 桥接上传也可通过 multipart 表单字段 `create_job=true` 在上传请求中一并创建 job，并直接取得 `job_id / state`；需要分离上传与调度时使用前文两步示例。
- 所有 HTTP 响应都会返回 `x-trace-id`；调用方可传入自己的 ID 关联宿主日志，未传时由 ParseCore 生成。

## Profile 选择

默认让宿主传 `profile=auto`。只有已知文件类型才显式覆盖：

这里的请求 `profile` 选择解析策略；配置中的 `runtime.run_artifact_profile` 选择发布所需产物，两者用途不同。一般保留后者为 `default` 即可查询 records 和导出，不需要设置为 `records`。当前 `records` 缺少 staged export 通道，`rag` 缺少内置的文档 run 隔离索引，启用发布时会在启动阶段拒绝这些组合。详见 [配置手册](configuration.md#runtime-配置)。

| Profile | 使用场景 |
| --- | --- |
| `default` | 普通 Word/PDF/文本 |
| `table-heavy` | 表格密集文档 |
| `excel-ledger` | Excel 台账、清单、明细表 |
| `large-pdf` | 长页数 PDF 或同步入口超限 PDF |
| `large-pdf-catalog` | 目录、产品清单、批准目录类超大 PDF |
| `large-pdf-ledger` | PDF 台账、明细表、大批量记录 |
| `ocr-heavy` | OCR 密集 PDF |
| `scan-pdf` | 扫描件 PDF 或图片 |

`large-pdf-catalog` 和 `large-pdf-ledger` 默认走 fast text path，优先产出可追溯 records。若必须高保真表格块或 OCR，可显式传：

```json
{
  "profile": "large-pdf-ledger",
  "post_process": {
    "dual_channel": true,
    "layout_reading_order": true
  },
  "enable_ocr": true
}
```

## PDF 首页字段定位

需要核对表头原值时，可以在 `pdf-text` 的 `[parsers.options.post_process]` 中启用 `header_evidence = true`。SDK 单次请求用 `options={"header_evidence": True, "enable_ocr": True}`。默认关闭。配置改变后需重新解析，旧正式版没有新增的坐标信息。

原始观测放在文档标题块的 `metadata.header_evidence`，包含首页上方 40% 范围内的词和检测框。坐标采用旋转后可见页面左上角为原点的 PDF 点，顺序为 `[x0, top, x1, bottom]`，无需再次应用旋转角。启用 OCR 时复用本地 RapidOCR，以 144 和 216 dpi 复读该区域。无文字层时再用 180 dpi。关闭 OCR 时只保留文字层。额外复读不向远程服务发送图像。出现 `error` 时该证据不可用。表头可能包含其他业务字段，仅向获授权的调用者提供。

```python
from parsecore.evidence import read_pdf_header

evidence = read_pdf_header(
    runtime, tenant_id=case_id, doc_id=document_id,
    run_id=served_run_id, source_sha256=registered_sha256,
)
```

SDK 校验当前正式版、封存状态和来源指纹，从同一快照读取观测。缺少证据或版本过期时停止本次处理。发动机报告的映射、错挂拦截和使用示例见[接入说明](../integrations/engine-evidence/README.md#维修报告首页复核)。

## PDF 跨页与表单证据

APU 档案可单独启用 `page_evidence`。安装 `parsers` 和 `pdf-page-evidence` 可选依赖，在 `pdf-text` 的 `[parsers.options.post_process]` 下设置 `page_evidence = true`，或在 SDK 解析请求的 `options` 中设置 `"page_evidence": True`。默认关闭，启用后需重新解析。无需同时启用首页字段定位。

标题块的 `metadata.page_evidence.pages` 保存每页原生词、可见非空文本表单和位置，`page_count` 记录原件总页数。原生词排除表单外观，文本表单跳过密码框及隐藏项。坐标为可见页面左上角起算的 PDF 点。启用本地 RapidOCR 时，每页分上下两个重叠区域识别，坐标映回原页后去重。关闭 OCR 后仍可读取全部页面的原生词和文本表单。全页采集会增加解析时间和存储开销。旧版仅含局部证据的快照需重新解析，缺页或顺序错误时停止复核。字段可能包含个人资料，仅向获授权的调用者提供。

正式读取使用 `parsecore.evidence.read_pdf_pages`，与 `read_pdf_header` 传参相同，结果取 `["page_evidence"]`。证据缺失、出错、超限或正式版本校验失败时拒绝读取。仅有表单且正文完全无法提取的 PDF 仍受原解析器限制。APU 专用映射、复核状态和复跑方法见[APU 档案复核](../integrations/engine-evidence/README.md#apu-档案复核)。

## Records 查询

解析完成后，中台会持久化 `pages / lines / records`。主文档响应默认不携带这些大 views，records 应通过专用入口分页读取：

`lines` 数据集在 PDF 坏页由实时 OCR 恢复时会额外保留 `bbox / confidence / source_kind / source_line_id / source_line_index / paragraph_index`，坐标已换算到原始 PDF 页面尺寸，可用于宿主阅读页定位和证据高亮。OCR 文本缓存只保存正文；缓存命中时中台会继续标记 `source_kind=pdf_ocr_fallback`，但不会伪造已经不可恢复的行框坐标。

```text
GET /v1/parse/documents/{doc_id}/records?limit=100&offset=0
GET /v1/parse/documents/{doc_id}/records?query=TC001A
GET /v1/parse/documents/{doc_id}/records?page_start=2000&page_end=2300
GET /v1/parse/documents/{doc_id}/records?quality_signal=column_shift_suspected
GET /v1/parse/documents/{doc_id}/records?field.certificate_or_project_no=PMA0013-01-XN
```

records 可能来自表格行，也可能来自目录/台账文本行聚合。消费方应优先使用：

- `record_id`
- `source`
- `fields`
- `raw_text`
- `normalized_text`
- `page_start / page_end`
- `quality_signal_codes`

表格的 `column_units` 按列排列，未知项为 `null`。记录中的 `field_units` 和 `field_locators` 按 `fields` 的实际键名查找。例如，`field_units["TSN (h)"]` 为 `h`，`field_locators["TSN (h)"]` 可为 `{"sheet_name":"Operations","cell":"E6"}`。同表有多个单位时省略共用 `unit`。证据不足的字段可能没有单位或坐标，合并单元格指向原值所在格。单位来自表头，业务换算和质量复核由宿主完成。

### 跨页、检索与导出使用同一正式版本

1. 首次请求 `GET /v1/parse/documents/{doc_id}/records?limit=100`。确认 `publication.is_formal_version=true`，保存 `publication.served_run_id` 和 `publication.publication_generation`。记录响应和部分导出行中的兼容字段 `parse_run_id` 仍是作业编号，不能用于固定版本。
2. 正式结果有下一页时，把 `next_page` 中的 `run_id`、`limit`、`offset` 合并到原请求，保留租户和所有筛选条件。读到 `next_page=null` 时停止。SDK 对应 `runtime.get_document_records_projection(doc_id=..., run_id=..., offset=..., limit=...)`。
3. 文档主投影、`/records`、`/search`、`/structure-search`、`/tasks/search` 和 `/exports` 均可传查询参数 `run_id`。`POST .../export-jobs` 也可以在 JSON 中传入同一值。同步导出的响应头 `X-ParseCore-Run-Id` 和 `X-ParseCore-Publication-Generation` 标识正式版本，导出包清单用 `publication` 标识生成时的版本。
4. `run_id` 要求本次读取的正式版与指定值相符，不能借此读取历史版本。收到 HTTP 409 时放弃本批结果，从首屏重新读取并核对。未传参数的旧调用仍按每次请求读取当前版，连续请求可能跨版。

检索返回实际使用的 `publication`。尚无正式版时，检索模式为 `not_ready`。无法从正式快照核实 `high_precision` 层时，正文检索返回 HTTP 200、空 `items`、`index_layer_available=false` 和 `retrieval_mode=index-layer-unavailable`。宿主应区分索引层不可用和检索无匹配。

## 导出数据

同步导出适合中小结果集和排查：

```powershell
Invoke-WebRequest "http://127.0.0.1:8090/v1/parse/documents/demo-doc/exports?dataset=records&format=jsonl" -OutFile records.jsonl
Invoke-WebRequest "http://127.0.0.1:8090/v1/parse/documents/demo-doc/exports?dataset=records&format=sqlite" -OutFile records.sqlite
Invoke-WebRequest "http://127.0.0.1:8090/v1/parse/documents/demo-doc/exports?dataset=records&format=xlsx" -OutFile records.xlsx
```

大结果集可使用导出包接口。`POST /v1/parse/documents/{doc_id}/export-jobs` 在请求内生成文件并落盘后返回 `202`，records 数据集可能全量读取。生成完成后可通过 `/download` 分块下载文件。

```powershell
$body = @{
  include = @("pages", "lines", "records", "quality_signals", "parse_units")
  formats = @{ records = "sqlite"; lines = "csv"; pages = "jsonl"; quality_signals = "jsonl"; parse_units = "tsv" }
} | ConvertTo-Json -Depth 8

Invoke-RestMethod -Method Post -ContentType "application/json" -Body $body "http://127.0.0.1:8090/v1/parse/documents/demo-doc/export-jobs"
```

支持的 dataset：

```text
pages | lines | tables | quality_signals | parse_units | records
```

支持的格式：

```text
jsonl | csv | tsv | sqlite | xlsx
```

## 质量信号与抽检

上线灰度时至少观察：

- `/v1/parse/documents/{doc_id}/quality`
- `/v1/parse/documents/{doc_id}/parts?state=warning|failed`
- `/v1/parse/metrics`
- `/v1/parse/events?limit=100`
- `/v1/parse/prometheus`

业务抽检建议优先查看：

- `quality_summary.total`
- `quality_summary.by_code`
- `column_shift_suspected`
- `record_field_missing`
- `table_ragged_rows`
- `ocr_failed_page`
- `truncated_table`

## 生产配置建议

生产或灰度建议：

- 需要正式发布和待审读取时，以 `parsecore.queue.toml` 的 SQLite 配置作为验证起点。
- 使用 `queue-worker`，不要让 API 进程承接所有大文件解析。
- Postgres/pgvector 仅用于对应存储和索引的独立联调，正式发布链路需后续实现与验收。
- 设置 `runtime.api_key_env`，除 `/health` 外保护所有 HTTP 入口。
- 保留 `runtime.max_upload_bytes`，同步入口超限后切到 `/v1/parse/uploads + /v1/parse/jobs`。
- 为大 PDF 设置 `runtime.max_active_parts_per_doc = 2-4` 起步。
- 保存 `var/self-check`、导出包目录、数据库备份和灰度基线快照。

## 交付验收

交付给宿主产品前，建议完成：

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[api,parsers,test]"
.\.venv\Scripts\python.exe -m pytest -q
git diff --check
.\.venv\Scripts\python.exe -m parsecore.cli describe --config parsecore.toml
Invoke-RestMethod http://127.0.0.1:8090/health
```

对于真实业务样本，至少抽检：

1. 一个 Word 或普通 PDF。
2. 一个 Excel 表格文档。
3. 一个表格密集 PDF。
4. 一个大 PDF part 解析样本。
5. 一次 records SQLite 或 JSONL 导出。

这些本地/集成检查通过后，可评估宿主侧试运行。生产灰度还需通过目标环境的配置、持久化、权限、备份与回滚验证；本地 SQLite 正式发布验收不代表 Postgres/pgvector 或生产部署已验证。

---

## 契约接入顺序

核心接入流程是提交 job、查询状态并读取结果。本节保留历史锚点；下面列出的是按产品功能选用的投影，没有固定先后，也不要求所有接入方全部实现：

| 场景 | 端点 | 用途 |
| --- | --- | --- |
| 阅读页 | `GET /v1/parse/documents/{doc_id}/reader` | 获取可渲染 blocks、`reader_summary` 和 `quality_gate` |
| 质量诊断 | `GET /v1/parse/documents/{doc_id}/quality` | 查看 `quality_signals`、`attention_summary` 和质量门禁 |
| Provider 排查 | `GET /v1/parse/documents/{doc_id}/providers` | 查看实际 Provider、对比报告与建议动作 |
| PDF 分片运维 | `GET /v1/parse/documents/{doc_id}/parts` | 查看 part 状态、质量信号和复跑能力 |
| RAG 覆盖审计 | `GET /v1/parse/documents/{doc_id}/coverage` | 查看页级和 unit 级 coverage gap |
| 深度集成 | `GET /v1/parse/documents/{doc_id}?projection=ir` | 获取完整结构化中间表示 |

消费时按 `schema_version` 处理契约兼容。遇到 `quality_gate.gate` 为 `accept_with_warning`、`local_rerun` 或 `manual_review` 时，结合质量信号给出宿主提示。可参考 `rag_coverage_quality.recommended_action` 和 `comparison_report.summary` 呈现复核信息，按宿主策略决定是否触发复跑。

## 前端接入字段清单

以下为前端渲染最常用的字段及来源投影：

### Reader 投影（阅读器渲染）

| 字段路径 | 类型 | 说明 |
| --- | --- | --- |
| `blocks[].reader_block_id` | string | 阅读块标识 |
| `blocks[].source_block_ids` | string[] | 对应源块的标识 |
| `blocks[].type` | string | 块类型，取值为 `title`、`text`、`table` 或 `figure` |
| `blocks[].text` | string | 阅读页文本 |
| `blocks[].semantic_role` | string | 语义角色：`body_section` / `table` / `image` / `header_footer` 等 |
| `blocks[].bbox` | array/null | 页面包裹框 [x1,y1,x2,y2] |
| `blocks[].page_number` | int | 页码 |
| `blocks[].reading_order` | int | 阅读顺序序号 |
| `blocks[].source_kind` | string | 来源类型，例如 `native_text`、`ocr_text` 或 `pdf_image` |
| `pages[].page_number` | int | 页码 |
| `pages[].quality_signal_codes` | string[] | 页级质量信号码 |
| `reader_summary` | object | 文档摘要统计 |

### Quality 投影（质量红点与复核）

| 字段路径 | 类型 | 说明 |
| --- | --- | --- |
| `quality_signals[].code` | string | 信号代码，如 `column_shift_suspected` |
| `quality_signals[].severity` | string | 严重级别：`info` / `warning` / `error` |
| `quality_signals[].page_number` | int/null | 信号关联的源页 |
| `attention_summary` | object | 需关注的 part/页汇总 |
| `quality_gate.gate` | string | 诊断建议，包括 `accept`、`accept_with_warning`、`local_rerun`、`manual_review` 和 `disabled` |

### Coverage 投影（RAG 入库审计）

| 字段路径 | 类型 | 说明 |
| --- | --- | --- |
| `coverage.pages[].page_number` | int | 页码 |
| `coverage.units[].unit_id` | string | KnowledgeUnit ID |
| `coverage.units[].should_index_for_rag` | bool | 是否建议 RAG 入库 |
| `coverage.units[].skip_reason` | string/null | 跳过原因 |
| `rag_coverage_quality.gate` | string | 覆盖质量判断，例如 `accept` 或 `manual_review` |
| `rag_coverage_quality.recommended_action` | string/null | 建议动作 |

## API 错误码参考

所有 API 错误响应统一格式：

```json
{
  "error": "<code>",
  "code": "<code>",
  "message": "<human-readable message>",
  "trace_id": "<request trace id>"
}
```

| 错误码 | HTTP 状态 | 说明 | 常见触发场景 |
| --- | --- | --- | --- |
| `document_not_found` | 404 | 文档不存在 | doc_id 拼写错误或文档已清理 |
| `job_not_found` | 404 | 解析任务不存在 | job_id 不存在 |
| `part_not_found` | 404 | Part 不存在 | part_id 不存在或尚未规划 |
| `schema_not_found` | 404 | Schema 不存在 | schema name 拼写错误 |
| `export_not_found` | 404 | 导出任务不存在 | export_job_id 不存在或文件已过期 |
| `missing_doc_id` | 400 | 缺少 doc_id | 请求体未传 doc_id |
| `invalid_projection` | 400 | 无效投影类型 | projection 参数不在允许枚举中 |
| `invalid_run_id` | 400 | 正式版参数无效 | 空字符串、类型不符或导出请求中两处参数冲突 |
| `publication_rejected_stale` | 409 | 版本或代次冲突 | 重新读取正式版，放弃旧批次或重新复核 |
| `preview_run_id_required` | 400 | 未显式选择待审 run | `/preview` 缺少 `run_id` |
| `preview_run_not_found` | 404 | 待审 run 不存在或归属不匹配 | run、文档或租户不匹配 |
| `preview_run_not_available` | 409 | 指定 run 不能作为待审内容读取 | 未成功、未封存、已发布、被拒绝等 |
| `run_preview_unavailable` | 503 | 当前后端不支持待审 run 读取 | 未启用 SQLite 发布能力 |
| `invalid_limit` | 400 | 无效的 limit 参数 | limit 非正整数或超范围 |
| `invalid_since_hours` | 400 | 无效的 since_hours | since_hours 非正数 |
| `invalid_sample_size` | 400 | 无效的 sample_size | sample_size 非正整数 |
| `invalid_recent_limit` | 400 | 无效的 recent_limit | recent_limit 非正整数 |
| `invalid_trend_window_hours` | 400 | 无效的趋势窗口 | trend_window_hours 非正数 |
| `invalid_records_query` | 400 | 无效的 records 查询 | query 参数格式错误 |
| `invalid_index_layer` | 400 | 无效的索引层 | index_layer 不在允许枚举中 |
| `invalid_part_rerun` | 400 | Part 复跑参数错误 | 参数缺失或冲突 |
| `invalid_export_job` | 400 | 导出任务参数错误 | dataset/format 不支持 |
| `invalid_multipart` | 400 | Multipart 解析失败 | 上传文件格式错误 |
| `invalid_base64_encoding` | 400 | Base64 解码失败 | 文件 base64 编码损坏 |
| `invalid_quota_units` | 400 | 配额单位无效 | quota 计算参数错误 |
| `file_required` | 400 | 缺少文件 | 上传请求未附带文件 |
| `file_path_not_allowed` | 403 | 文件路径不允许 | 路径在允许目录外 |
| `empty_file` | 400 | 空文件 | 上传文件大小为零 |
| `document_too_large_for_sync` | 413 | 文档超同步限制 | 需改用异步 `/v1/parse/jobs` |
| `quota_exceeded` | 429 | 配额超限 | 租户解析量超出窗口限额 |
| `too_many_inflight_jobs` | 429 | 并发任务过多 | 当前 doc 的 inflight jobs 达上限 |
| `batch_parse_failed` | 400/500 | 批量解析失败 | 批量请求中部分或全部失败 |
| `query_required` | 400 | 缺少查询参数 | 搜索/语义端点未传 q 参数 |

## Reader 最小渲染协议

宿主产品阅读页应基于 `GET /v1/parse/documents/{doc_id}/reader` 投影实现渲染，以下为最小渲染协议：

### 渲染流程

1. **按页分组**：将 `blocks` 数组按 `page_number` 分组。
2. **读序排序**：每个 page 内的 blocks 按 `reading_order` 升序排列。
3. **过滤隐藏块**：`reader_policy = "hidden"` 的 block 不进正文（页眉页脚、页码、解析工件）。
4. **渲染表格块**：`reader_policy = "table"` 或 `type = "table"` 的 block，使用 `table.cells`、`table.header`、`table.caption` 渲染结构化表格。
5. **渲染图示块**：`reader_policy = "source_snapshot"` 或 `type = "figure"` 的 block，使用 `figure.caption`、`figure.alt_text`、`figure.figure_id` 渲染图示区域。
6. **渲染文本块**：`reader_policy = "inline"` 的 block，使用 `text` 字段渲染段落。

### 质量提示与诊断层

- **质量信号**：当 block 的 `quality_signal_codes` 非空时，在该 block 局部展示质量提示徽标（如黄点、红点），具体严重级别从 `/quality` 端点获取。
- **诊断信息隔离**：`semantic_role` 为 `parse_artifact`、`header_footer` 等诊断类 block 应进入提示层或隐藏，不混入正文渲染。
- **RAG 状态指示**：使用 `should_index_for_rag`、`embedding_state`、`skip_reason` 字段可渲染 RAG 入库状态指示（如绿色“已入库”、灰色“已跳过”、红色“失败”）。

### 字段映射参考

| 渲染需求 | 字段 | 说明 |
| --- | --- | --- |
| 页码 | `blocks[].page_number` | 页面编号 |
| 阅读顺序 | `blocks[].reading_order` | 块在页内的阅读顺序 |
| 块类型 | `blocks[].type` | `title` / `text` / `table` / `figure` |
| 显示样式 | `blocks[].display_kind` | `text` / `table` / `figure` / `artifact` |
| 渲染策略 | `blocks[].reader_policy` | `inline` / `hidden` / `table` / `source_snapshot` |
| 正文文本 | `blocks[].text` | 渲染用文本 |
| RAG 文本 | `blocks[].rag_text` | RAG 入库文本（可与正文不同） |
| 结构化表格 | `blocks[].table` | 表格 cells/header/caption 结构 |
| 图示信息 | `blocks[].figure` | 图示 caption/alt_text/figure_id |
| 知识单元 | `blocks[].knowledge_units` | 块关联的 KnowledgeUnit 数组 |
| 质量信号 | `blocks[].knowledge_units[].quality_signal_codes` | 单元级质量信号 |
| 元数据 | `blocks[].provenance` | Provider 来源信息 |

## 视觉抽检样本清单

阅读页替换 Markdown 补丁前，应使用以下固定样本做视觉抽检，确保 reader 投影渲染符合最小渲染协议。

### 样本矩阵

| 样本类型 | 覆盖目的 | 预期渲染验证点 | 来源 |
| --- | --- | --- | --- |
| 多栏 PDF | 读序低置信检测 | `reading_order_confidence < 0.5` 时出现质量提示徽标 | 固定 fixture |
| 表格 PDF | 表格 block 结构化渲染 | `reader_policy = "table"` 的 block 渲染 `table.cells`/`header`/`caption` | 固定 fixture |
| 标题层级 PDF | heading block 类型验证 | `display_kind` 与 `semantic_role` 对应正确的层级样式 | 固定 fixture |
| 图示 PDF | figure block caption/alt_text | `reader_policy = "source_snapshot"` 的 block 渲染 `figure.caption`/`alt_text` | 固定 fixture |
| 页眉页脚 PDF | hidden block 过滤 | `reader_policy = "hidden"` 的 block 不出现在正文 | 固定 fixture |
| 目录重复项 PDF | skip_reason: toc_duplicate | 目录项 `should_index_for_rag = false`，RAG 状态指示为"已跳过" | 固定 fixture |

### 抽检流程

1. **准备样本**：将上述六类样本 PDF 上传到 ParseCore 测试环境，记录每份文档的 `doc_id`。
2. **查看 reader 投影**：访问 `GET /v1/parse/documents/{doc_id}/reader`，按最小渲染协议验证每类 block 的渲染行为。
3. **核对质量信号**：检查 `quality_signal_codes` 是否按预期出现，质量提示徽标级别正确。
4. **核对 RAG 状态**：检查 `should_index_for_rag`、`embedding_state`、`skip_reason` 字段，确认 RAG 入库状态指示正确。
5. **回归对比**：与历史快照（`var/self-check/` 或 `.tmp/validation/`）的 reader blocks 数量、`reading_order` 序列对比，偏差应在 ±5% 以内。

### 抽检通过标准

- 六类样本全部通过渲染验证。
- 无 block 被错误隐藏或错误展示。
- 质量信号与 RAG 状态字段与预期一致。
- 回归对比偏差在允许范围内。

## RAG 侧接入说明

ParseCore 负责将文档解析为结构化 KnowledgeUnit，下游 RAG 系统（如 pgvector、Milvus 等）负责存储和检索。本节说明 RAG 侧如何正确消费 ParseCore 的输出。

### KnowledgeUnit 数据流

```
文档上传
    │
    ▼
[解析] ── Provider 产出 blocks
    │
    ▼
[KnowledgeUnit 构建] ── ir.py _knowledge_units() / _coverage_units()
    │                    每个 block 生成 1~N 个 unit
    │                    unit 含 unit_id / text / rag_text / should_index_for_rag / skip_reason
    ▼
[分块] ── stubs.py ParagraphChunkBuilder
    │      将 unit.text 或 unit.rag_text 切为 chunks
    │      chunk 含 chunk_id / text / embedding
    ▼
[Embedding] ── embeddings.py embed_text()
    │            对每个 chunk 生成向量
    │            状态写入 chunk.embedding_state
    ▼
[RAG 存储] ── 下游系统写入 pgvector/Milvus
              含 chunk_id / text / embedding / metadata
```

### 核心字段说明

| 字段 | 位置 | 说明 |
| --- | --- | --- |
| `unit_id` | `knowledge_units[]` | 单元唯一标识，用于追踪和去重 |
| `should_index_for_rag` | `knowledge_units[]` | `true` 表示该单元应进入 RAG 索引；`false` 表示应跳过 |
| `skip_reason` | `knowledge_units[]` | 跳过原因枚举：`empty_text`/`semantic_role:*`/`toc_duplicate`/`diagnostic_text`/`low_confidence_ocr`/`figure_caption_missing`/`index_policy_skip` |
| `text` | `knowledge_units[]` | 原始文本（用于分块） |
| `rag_text` | `knowledge_units[]` | RAG 专用文本（可能经过清理，如表格展开为自然语言） |
| `embedding_state` | `knowledge_units[]` | 枚举：`pending`/`embedded`/`failed`/`skipped` |
| `embedding_model` | `knowledge_units[]` | 使用的 embedding 模型标识（nullable） |
| `embedding_error_category` | `knowledge_units[]` | 失败类别：`model_unavailable`/`quota_exceeded`/`timeout`/`invalid_dimension`/`unknown`（nullable） |
| `chunk_ids` | `knowledge_units[]` | 关联的 chunk ID 列表 |

### Embedding 状态机

```
pending ── embed 成功 ──▶ embedded
   │
   ├── embed 失败 ──▶ failed (embedding_error_category 记录原因)
   │
   └── should_index_for_rag=false ──▶ skipped
```

下游 RAG 系统应仅检索 `embedding_state = "embedded"` 的 chunk。

### 查询接口

| 端点 | 用途 |
| --- | --- |
| `GET /v1/parse/documents/{doc_id}` | 获取完整文档 IR，含 `knowledge_units` 和 `chunks` |
| `GET /v1/parse/documents/{doc_id}/coverage` | 获取覆盖度报告，含每个 unit 的 RAG 状态和 skip_reason |
| `GET /v1/parse/documents/{doc_id}/reader` | 获取 reader 投影，含 `embedding_state` 用于 UI 展示 |
| `POST /v1/parse/documents/{doc_id}/re-embed` | 重新 embedding 指定文档（模型升级或失败重试时使用） |
| `GET /v1/parse/documents/{doc_id}/quality` | 获取质量信号，含 `quality_signal_codes` 和严重级别 |

### RAG 侧接入检查清单

1. **单元过滤**：只消费 `should_index_for_rag = true` 的 KnowledgeUnit。
2. **文本选择**：优先使用 `rag_text`（若存在），否则使用 `text`。`rag_text` 通常包含表格展开文本、图示描述等 RAG 友好内容。
3. **Embedding 状态同步**：消费 chunk 时检查 `embedding_state`，仅处理 `embedded` 状态的 chunk。
4. **去重**：使用 `unit_id` 做去重，避免重复入库。
5. **质量信号**：检查 `quality_signal_codes` 非空的 unit，决定是否降低检索权重或标记为低质量。
6. **重 embedding**：当 embedding 模型升级时，调用 `POST /re-embed` 端点重新生成向量，无需重新解析文档。
7. **覆盖度监控**：定期检查 `/coverage` 端点，确保 `coverage_state` 为 `covered` 的 unit 比例不低于阈值（建议 ≥ 80%）。

### 典型接入代码

```python
import requests

BASE = "http://localhost:8000"
doc_id = "your-document-id"

# 1. 获取 KnowledgeUnit 列表
resp = requests.get(f"{BASE}/v1/parse/documents/{doc_id}")
doc = resp.json()
units = doc.get("knowledge_units", [])

# 2. 过滤应入库的单元
indexable = [u for u in units if u.get("should_index_for_rag")]

# 3. 获取 chunk 文本和 embedding
for unit in indexable:
    rag_text = unit.get("rag_text") or unit.get("text", "")
    chunk_ids = unit.get("chunk_ids", [])
    # 将 rag_text 和 metadata 写入向量库
    # vector_db.upsert(unit_id=unit["unit_id"], text=rag_text, ...)

# 4. 检查覆盖度
coverage = requests.get(f"{BASE}/v1/parse/documents/{doc_id}/coverage").json()
for unit in coverage.get("units", []):
    if unit["coverage_state"] == "covered":
        print(f"Unit {unit['unit_id']}: OK")
    else:
        print(f"Unit {unit['unit_id']}: {unit['coverage_state']} - {unit.get('skip_reason')}")
```

## 动作合同（Action Suggestion）

ParseCore 在质量门禁、part rerun、coverage gap 等场景中输出 `action_suggestions` 数组，每个建议代表一个可执行动作。动作合同遵循 inspect → compare → execute → verify 四阶段模式。

### Action Suggestion 字段

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `action_id` | string | 动作唯一标识，如 `rerun_part`、`rechunk_document` |
| `label` | string | 人类可读的动作名称 |
| `method` | string | HTTP 方法，如 `POST`、`GET` |
| `endpoint` | string | 调用的 API 端点路径 |
| `scope` | string | 作用域，如 `document`、`part`、`page` |
| `reason_codes` | string[] | 触发该动作的质量信号或原因编码 |
| `auto_execute` | boolean | 是否可自动执行（`false` 表示需人工确认） |
| `payload` | object | 预填充的请求体（可选） |
| `params` | object | URL/查询参数（可选） |
| `context` | object | 附加上下文，如 `page_number`、`part_id`、`unit_ids`（可选） |

### 四阶段模式

```
[inspect] ── 质量门禁/coverage gap 检测
    │         产出 action_suggestions[]
    ▼
[compare] ── 宿主产品评估动作建议
    │         检查 reason_codes / auto_execute / scope
    ▼
[execute] ── 调用 endpoint (method + payload + params)
    │         auto_execute=true 可自动调用
    │         auto_execute=false 需人工确认
    ▼
[verify] ── 通过 /quality、/coverage、/parts 验证结果
              确认 reason_codes 清空或降级
```

### 典型场景

| 场景 | action_id | scope | reason_codes 示例 |
| --- | --- | --- | --- |
| 表格覆盖率低 | `rerun_part` | `part` | `rag_table_without_unit` |
| 图示缺 caption | `rerun_part` | `part` | `rag_figure_caption_missing` |
| 读序低置信 | `rerun_part` | `part` | `reading_order_low_confidence` |
| 重新分块 | `rechunk_document` | `document` | `coverage_gap` |
| 重新 embedding | `reembed_document` | `document` | `chunks_not_embedded` |

## Provider Comparison 产品字段

`GET /v1/parse/documents/{doc_id}/providers` 返回的 `comparison_report` 字段包含 provider 对比信息。

### 核心字段

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `schema_version` | const | `"2026-06-provider-comparison"` |
| `primary_provider_id` | string (nullable) | 当前路由计划的 primary provider |
| `best_provider_id` | string (nullable) | 质量评分最高的 provider |
| `summary` | object | 对比汇总统计（completed/failed/skipped 计数等） |
| `rankings` | array | 各 provider 的排名详情（provider_id/score/coverage_ratio 等） |

### primary vs best 偏差判断

- `primary_provider_id == best_provider_id`：路由与质量一致，无需调整。
- `primary_provider_id != best_provider_id`：路由 primary 与质量 best 不一致。此时应检查：
  1. `rankings` 中两个 provider 的分数差距是否在偏差预算内（`max_samples_best_provider_differs_from_route_primary`）。
  2. best provider 是否已通过 gate（`gate_status == "passed"` 且 `route_ready == true`）。
  3. 是否存在 identity drift（`provider_version` / `adapter_version` 不一致）。

### 宿主产品消费建议

1. **展示**：在文档详情页展示 `primary_provider_id` 和 `best_provider_id`，偏差时标注风险等级。
2. **动作**：偏差超出预算时，`comparison_actions` 中可能包含切换 primary 的建议。
3. **监控**：持续跟踪 `primary_provider_id` 与 `best_provider_id` 的偏差率，作为 provider 准入门禁指标。

## Coverage 消费指南

Coverage 投影（`GET /v1/parse/documents/{doc_id}/coverage`）提供页级和单元级覆盖度数据。

### 页级字段（coverage.pages[]）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `page_number` | int | 页码 |
| `parsed_text_chars` | int | 该页解析出的文本字符数 |
| `table_count` | int | 该页表格数量 |
| `figure_count` | int | 该页图示数量 |
| `block_count` | int | 该页 block 总数 |
| `unit_ids` | string[] | 该页所有 KnowledgeUnit ID |
| `indexable_unit_ids` | string[] | 应入库的 unit ID（should_index_for_rag=true） |
| `skipped_unit_ids` | string[] | 跳过的 unit ID（should_index_for_rag=false） |
| `indexable_unit_count` | int | 应入库 unit 数量 |
| `chunked_unit_count` | int | 已分块的 unit 数量 |
| `unchunked_unit_ids` | string[] | 未分块的 unit ID（RAG 入库缺失） |
| `unembedded_unit_ids` | string[] | 未 embedding 的 unit ID |
| `table_ids_without_units` | string[] | 缺少 indexable unit 的表格 ID |
| `figure_ids_missing_caption` | string[] | 缺少 caption 的图示 ID |
| `chunk_ids` | string[] | 该页所有 chunk ID |
| `embedded` | boolean | 该页 chunk 是否全部 embedding 完成 |
| `missing_reason` | string (nullable) | 缺失原因（见下表） |
| `provider_ids` | string[] | 该页参与的 provider ID |
| `reading_order_confidence` | float (nullable) | 读序置信度 |
| `quality_signal_codes` | string[] | 该页的质量信号编码 |

### missing_reason 枚举

| 值 | 含义 | 下一步动作 |
| --- | --- | --- |
| `no_indexable_units` | 该页无应入库的 unit | 检查 index_policy 是否为 skip |
| `no_chunks_for_indexable_units` | 有应入库 unit 但未分块 | 检查 chunk builder 配置 |
| `chunks_not_embedded` | 已分块但未 embedding | 检查 embedding provider 状态 |
| `skipped` | 所有 unit 被 skip | 检查 skip_reason 字段 |
| `missing_chunks` | chunk 数量不匹配 | 重新 rechunk |

### 单元级字段（coverage.units[]）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `unit_id` | string | 单元唯一标识 |
| `coverage_state` | string | 覆盖状态：`covered`/`no_indexable_units`/`no_chunks_for_indexable_units`/`chunks_not_embedded`/`skipped`/`missing_chunks` |
| `should_index_for_rag` | boolean | 是否应入库 |
| `skip_reason` | string (nullable) | 跳过原因枚举 |
| `chunk_ids` | string[] | 关联的 chunk ID |
| `chunk_count` | int | chunk 数量 |
| `embedded_chunk_count` | int | 已 embedding 的 chunk 数量 |
| `embedding_state` | string | `pending`/`embedded`/`failed`/`skipped` |
| `quality_signal_codes` | string[] | 单元级质量信号 |

### 消费建议

1. **页级监控**：优先检查 `missing_reason` 非空的页面，这些是覆盖度缺口。
2. **单元级下钻**：从页级 `unchunked_unit_ids` / `unembedded_unit_ids` 下钻到单元级，查看具体 unit 的 `coverage_state` 和 `skip_reason`。
3. **表格/图示专项**：`table_ids_without_units` 和 `figure_ids_missing_caption` 指出哪些结构化内容缺少 RAG 文本，需要 part rerun 修复。
4. **读序监控**：`reading_order_confidence < 0.5` 的页面需要关注读序质量问题。
