# SpiderKit v0.1

**测试版 · Windows 优先 · 面向 AI 调试和小规模验证**

SpiderKit 把一次采集拆成可配置的任务。它能限定访问范围和请求量，从 HTML 或 JSON 提取字段，把中断位置存下来，并告诉你哪些记录收到了、哪些还缺。业务字段和验收基准由使用者定义。

## 功能

| 入口 | 能做什么 |
|---|---|
| `crawl` | 按 JSON 任务清单采集 HTML、JSON 和指定的动态页面。检查来源、路径、重定向和 robots 规则，记录请求预算、冷却和暂停原因。 |
| `crawl-replay` | 从已经保存的 HTML／JSON 重新抽取字段，便于离线调试。 |
| Playwright 与 Edge | 执行任务允许的脚本，处理同源 JSON 分页与游标。已确认的 JSON 页可在续跑时本地重放。 |
| `bikini-ca-top100` | 离线检查保存的加拿大泳装榜单，报告缺失名次。 |
| `bikini-de-top100`、`bikini-de-audit` | 离线读取德国站同批 HTML，按名次和 ASIN 校验榜位，分别记录榜单 ASIN 和详情页实际 ASIN，并与独立榜单基准对账。 |

```mermaid
flowchart LR
    A[任务清单] --> B[范围与请求队列]
    B --> C[HTTP 或受控浏览器]
    C --> D[解析与分页校验]
    D --> E[SQLite 结果与断点]
    E --> F[JSONL 与诊断报告]
    G[本地 HTML 或 JSON] --> D
```

## 下载

在 [GitHub v0.1 预发行页](https://github.com/impartOvo/SpiderKit/releases/tag/v0.1) 下载 **Source code (zip)**，解压后在该目录打开 PowerShell。仓库为私有，下载前需用有访问权限的 GitHub 账号登录。

也可以用 Git 获取固定版本。

```powershell
git clone --branch v0.1 https://github.com/impartOvo/SpiderKit.git
Set-Location SpiderKit
```

## 环境与快速开始

- 已在 Windows 10、CPython 3.13.16 和系统 Microsoft Edge 验证。建议使用 Python 3.13。
- 普通采集和快照重放安装 `requirements-concept.txt`。要跑动态页面、德国受控演示或全量浏览器回归，安装 `requirements-render.txt` 并确认系统 Edge 已安装。渲染功能调用系统 Edge。
- Git 只用于克隆和版本管理。SQLite 随 Python 使用。

先确认 `python --version` 显示 3.13，再运行以下命令。首次演示只访问自己启动的本机回环服务。

```powershell
python -m venv .venv
$py = Join-Path $PWD '.venv/Scripts/python.exe'
& $py -m pip install -r requirements-concept.txt
& $py -B -m examples.concept_lab --profile quick --out .\data\quick
```

快速演示预期读 6 个数据页，写出 18 条记录。从输出里找到本次运行目录，查看采集任务配置、样本和结果。动态演示和全量回归可按以下方式运行。

```powershell
& $py -m pip install -r requirements-render.txt
& $py -B -m examples.bikini_de_lab --out .\data\de-local-demo
& $py -B -m unittest discover -s tests -q
```

`de-local-demo` 每次演示使用新目录。它在本机生成自有页面，演练两页从 30 到 50、列表重渲染、停在 30 和进程中断。其 100 条记录均为人工构造的测试数据。

## 用于自己的任务

1. 从快速演示生成的 `job.json` 开始改。先确定获准访问的来源、路径、要取的字段、每条记录的唯一键和请求上限。
2. 用下面的命令开跑。暂停后使用同一份配置和同一个输出目录继续。字段、范围或快照版本变更时开新目录。
3. 用 `report.json` 和 `events-*.jsonl` 查看结果、停因和已通过的检查。用独立样本核对漏项、重复、字段和值的口径。

```powershell
& $py -B run.py crawl --job .\job.json --out .\data\my-job
& $py -B run.py crawl-replay --job .\job.json --url '<快照原始 URL>' --body .\snapshot.html
```

明确的拒绝响应和访问确认页会保留状态。普通网络错误、预算耗尽与分页错误都有各自的诊断。v0.1 的采集试用优先使用 `crawl`，旧 Spider 接口的普通 HTTP 路径用于兼容已有用法。详细的德国榜单清单和复跑入口见[维护交接](HANDOFF.md)。

## 从原型到 v0.1

最初的目标是让 HTML 和 JSON 任务能稳定停下来、再接着做。随着动态页测试增多，问题转到翻页完整性。浏览器显示了 30 条，后台可能还有 20 条。游标失效，有的接口会直接报错，有的会把第一页再发一次。于是把「完成」改成可核对的条件：确认页数和实际名次、记录来源版本、验对键，再提交断点。

之后把本机实验、公开小样本和业务留存分开记录。德国榜单是最近一次业务对账：PulsarFetch 的同批结构化基准齐全，两页 100 个榜位和 100 份详情，含 1 个关联变体。经补查仍缺同批 HTML，SpiderKit 真实对账覆盖为 **0/100 榜位、0/100 详情**。因此这次发的是**测试版**，适合复现、人工验收和找问题。公开第三方接口自然过期后的同版本冷恢复、真实站点长期速度和错误率仍待实测。

[维护交接](HANDOFF.md) · [发布验收记录](docs/发布验收.md)
