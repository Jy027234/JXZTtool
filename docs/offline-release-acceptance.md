# 私有语料离线发布验收

私有语料只在获准的本机读取。本机保留原有 Full 清单和严格自检，另验 218 页实样、1,235 页合成扫描件、顺序、结构和待核表格。全部通过后签署不含原始路径、内容或业务标识的计数摘要。[发布作业](../.github/workflows/parsecore-ci.yml)在快速检查通过后，校验带注释标签、版本、提交、签名和门禁。工作流不接收本地清单或原始报告。

## 执行前核对

- 在获准使用整套 Full 语料的离线环境中，从干净的候选仓库根目录运行。核对 `git rev-parse HEAD` 与待发布提交一致，检查 `git status --short`。只允许读取已批准的样本，预装项目依赖，隔离其他资料、生产凭据和外部服务。无法保证这些条件时停止，记录未验收。
- 在当前进程设置 `PARSECORE_REGRESSION_FIXTURE_ROOT` 指向只读语料根。离线检查 `var/regression/suite.full.json` 引用的基线，以及 `provider-suite.full.json` 中的直接样本和基线。核对各基线的 `fixture_root_env`、相对路径、实际文件名与 `fixture_name`、链接最终目标和已登记摘要。先确认每个目标都在授权范围内。
- **语料根只影响查找顺序，不能隔离文件访问。** [清单解析](../tools/corpus_manifest.py)可能探测记录的原路径，根内缺项时可能读取原路径或按同名文件查找。[回归执行](../tools/regression_baseline.py)会再次解析路径。[Provider](../tools/provider_comparison_report.py)也有独立的路径回退，字符串条目可直接按清单所在目录解析。即使预检也要在隔离环境执行。
- 使用无 CI 输出变量和提交覆盖变量的终端，尤其检查 `GITHUB_OUTPUT`、`GITHUB_SHA`、`PARSECORE_BUILD_COMMIT`。下方 `$private` 指向仓库外尚不存在、本地受限且不同步的目录。报告、终端输出及同目录下的 Provider 产物可能包含路径、样本信息和日志，全部留在本机。

## 发布者与公钥

Windows 运行环境需有 PowerShell 7、Git、Python 3.13、项目 release 与 test 依赖、三个本地 PDF 解析器及已备齐的离线模型。发布者在可信的本机用户账户首次执行 `pwsh -NoProfile -File tools/release_key.ps1 -Action Init`。密钥由 Windows CNG 保管且不可导出。仅将返回的公钥登记为仓库 Actions 变量 `PARSECORE_RELEASE_PUBLIC_KEY`。已有密钥时用 Public 读取，不能用 Init 覆盖。公钥轮换必须单独核对授权。新公钥不能验证旧密钥签发的历史标签。

签名信任本机发布账户及其执行环境。不要在该账户运行不受信任的候选代码，须保护可修改工作流、变量和发布标签的权限。签名表明该账户对指定提交的验收声明负责，远端没有独立读取实样。

## 本机入口

在新建干净候选工作树设置当前进程的语料根、私有输出路径和预定标签。不要使用已跑过的数据库和合成文件。预先与仓库登记值比对公钥。

```powershell
$env:PARSECORE_RELEASE_PUBLIC_KEY = pwsh -NoProfile -File tools/release_key.ps1 -Action Public
if ($LASTEXITCODE -or !$env:PARSECORE_RELEASE_PUBLIC_KEY) { throw '无法读取验收公钥' }
python tools/release_attestation.py accept --tag $tag --private $private --fixture-root $env:PARSECORE_REGRESSION_FIXTURE_ROOT
if ($LASTEXITCODE) { throw '发布阻断，检查本地受限报告' }
```

[执行器](../tools/release_checks.py)在本次新目录运行 corpus_manifest.py --require-verified 和 self_check.py --profile slow --require-verified-corpus。按[自检报告说明](self-check-gate.md)核对所有检查、提交、5 项实样和每项 3 个必测解析器。每个测试的跳过计数如实保留。Full 失败时仍可收集扩展测试结果，但不会生成签名。单个未决表格、输出缺失、版本不符、上次报告或失败的命令均不能签发。

只有验收通过且已获发布授权时，才可在同一提交执行以下命令。不要改写已有标签。主线如产生不同提交，必须对新提交重新验收。

```powershell
git tag -a $tag -F "$private/tag-message.txt"
if ($LASTEXITCODE) { throw '标签创建失败' }
python tools/release_attestation.py verify --tag $tag
if ($LASTEXITCODE) { throw '签名与当前提交或标签不匹配' }
git push origin "refs/tags/$tag"
```

GitHub 以当前登记公钥复验，缺少签名、轻量标签、错版或非标签手工触发均不能通过正式发布门禁。签名附在标签注释中，无需将私有报告写入仓库。
