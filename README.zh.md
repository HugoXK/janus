<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/janus-wordmark-dark.svg">
    <img src="docs/images/janus-wordmark.svg" alt="Janus" width="420">
  </picture>
</p>

<p align="center">
  <b>回望以推理，记忆以预测。</b><br>
  一个有记忆、也有前瞻的市场 Agent：记住你相信过什么，再把这份记忆变成可校准的概率判断。
</p>

<p align="center">
  <a href="https://github.com/HugoXK/janus/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/HugoXK/janus/actions/workflows/ci.yml/badge.svg?branch=main"></a>
  <img alt="Python" src="https://img.shields.io/badge/python-%E2%89%A53.11-3776AB?logo=python&logoColor=white">
  <img alt="DSH" src="https://img.shields.io/badge/DSH-plugin-3B5BFD">
  <img alt="MCP" src="https://img.shields.io/badge/MCP-server-6366f1">
  <a href="LICENSE"><img alt="License" src="https://img.shields.io/badge/license-Apache_2.0-green"></a>
  <img alt="Status" src="https://img.shields.io/badge/status-0.2.0%20research-blue">
</p>

<p align="center"><a href="README.md">English</a> | 中文</p>

---

> **状态：** `v0.2.0` 研究版。point-in-time 存储、技术指标引擎、预测账本、校准服务、情景与分位数预测、复盘/反事实闭环、paper portfolio、DSH 插件、Web 控制台、38 个工具的 MCP server 和 6 个免费数据适配器已经就位。下一个里程碑是真实数据验证、中国/港股适配器和首用体验。这是研究工具，不是投资建议，也不执行交易。

Janus 有两张脸。**Memory** 记录你相信过什么、当时知道什么、后来对不对；**Foresight** 把这份记录变成关于未来的、可校准的概率。

大多数市场工具要么把你淹没在数据里，要么直接卖你一个预测。Janus 保留证据、记住推理，并在你错的时候告诉你。它本地优先、point-in-time、可审计。

## 目录

- [为什么叫 Janus](#为什么叫-janus)
- [它是什么](#它是什么)
- [它不是什么](#它不是什么)
- [今天已经交付什么](#今天已经交付什么)
- [功能状态](#功能状态)
- [它是怎么工作的](#它是怎么工作的)
- [架构](#架构)
- [快速开始](#快速开始)
- [网页控制台](#网页控制台)
- [Demo 输出](#demo-输出)
- [Command-line quickstart](#command-line-quickstart)
- [数据源](#数据源)
- [仓库结构](#仓库结构)
- [路线图](#路线图)
- [评测](#评测)
- [安全与隐私](#安全与隐私)
- [FAQ](#faq)
- [发布](#发布)
- [贡献](#贡献)
- [License](#license)
- [构建于](#构建于)

## 为什么叫 Janus

```
Observe → Analyze → Predict → Decide (paper) → Review → Calibrate → Improve
   ↑                                                                    │
   └──────────────────── memory / provenance ──────────────────────────┘
```

Janus 是罗马神话里的门神、过渡之神、开端与终结之神，**January（一月）** 就以他命名。市场充满门槛：每一次决策，都站在“已知”和“未知”之间。

两张脸不是“两面派”。它们是这个产品的两种纪律：**记忆**与**前瞻**。Janus 不是神谕，是仪器。

命名决策见 [docs/adr/0001-name.md](docs/adr/0001-name.md)，完整品牌规则见 [docs/BRAND.md](docs/BRAND.md)。

## 它是什么

- 个人化的、point-in-time 的市场记忆：观察、判断、预测、结果，全部带来源和时间。
- 带校准的概率预测账本，不是价格预言机。
- 面向大盘、行业、个股的分析引擎。
- 一个 Python 核心，外加 DSH 插件与 MCP 服务。
- 本地优先、默认免费数据、模型无关。

## 它不是什么

- 不是荐股工具，不是交易机器人。
- 不接券商，不执行交易。
- 不承诺收益。
- 不是 Bloomberg 终端。
- 不是“事后诸葛亮”：每个预测都在结果之前落库。
- 不是投资建议。

## 今天已经交付什么

先不谈收益。当前版本先证明不变量：

| 不变量 | 位置 |
| --- | --- |
| 领域契约与 JSON Schema 已冻结 | `schemas/janus.schema.json`、`tests/test_contracts.py` |
| 迁移确定、可重复执行 | `tests/test_migrations.py`、`janus migrate` |
| 配置优先级与 doctor 有测试 | `tests/test_config.py`、`janus config doctor` |
| 未来数据永远不会进入 as-of 视图 | `tests/test_asof.py` |
| published / observed 两种模式、快照、分页 | `tests/test_asof.py` |
| as-of 性质在生成输入下成立 | `tests/test_asof_hypothesis.py` |
| Tiingo 复权字段正确，重复摄入幂等 | `tests/test_tiingo.py` |
| 每个已交付适配器都能通过 `janus ingest` 进入 scheduler | `tests/test_ingest_cli.py` |
| 已存储行情可按 point-in-time 物化出大盘、行业与个股面板 | `tests/test_features_from_store.py` |
| 实体图能解析 ticker、CIK、名称 | `tests/test_entities.py` |
| provenance trace 与 as-of 搜索 | `tests/test_provenance.py` |
| yfinance 复权字段映射 | `tests/test_yfinance.py` |
| FRED 最新值与 ALFRED vintage | `tests/test_fred.py` |
| SEC 重述不会覆盖 as-filed 事实 | `tests/test_sec_edgar.py` |
| 公开文案没有收益承诺 | `tests/test_copy.py` |
| 宽度、regime、行业轮动是确定性的 | `tests/test_breadth.py`、`tests/test_regime.py`、`tests/test_sector.py` |
| 特征是 point-in-time 且带 hash | `tests/test_features.py` |
| 因子暴露是确定性的、按 as-of 截断、且带 hash 可寻址 | `tests/test_factors.py` |
| 盈利质量按 as_of 选择当时可见的 vintage，并标记重述 | `tests/test_earnings.py` |
| 源健康度基于实际运行记录，零运行记录不会被伪造为分数 | `tests/test_sources_health.py` |
| 特征漂移、覆盖率与新鲜度共同裁决 promotion | `tests/test_drift.py` |
| Dashboard contracts 可验证 | `tests/test_dashboards.py` |
| baseline logistic 模型与 model card | `tests/test_baseline_model.py` |
| 校准服务（Platt / isotonic） | `tests/test_calibration_service.py` |
| settlement 解析方向，禁止重复结算 | `tests/test_settlement.py` |
| 复盘归因占比和为 1 | `tests/test_debrief.py` |
| 人设权重会改变证据排序 | `tests/test_persona_weighting.py` |
| MCP service 往返 | `tests/test_mcp_service.py` |
| BeliefBench runner 与 baselines | `tests/test_beliefbench.py` |
| GDELT / RSS 映射为 observation | `tests/test_gdelt.py`、`tests/test_rss.py` |
| 重试、dead letter、replay | `tests/test_scheduler.py` |
| 数据质量检查能抓住重复、未来、过期数据 | `tests/test_quality.py` |
| 预测不可变，只能结算一次 | `tests/test_ledger.py` |
| RSI 有界；MACD / Bollinger / OBV 行为正确 | `tests/test_indicators.py` |
| 离线闭环不需要付费 API，且输出匹配 golden file | `tests/test_demo_golden.py` |

Demo 会展示：20 条可见观察、排除一条未来数据、计算 RSI、记录并结算一个预测、在一个玩具样本上计算 Brier / ECE、匹配一个人设。数字只是冒烟测试，不是 benchmark。

## 功能状态

| 模块 | 现在 | 下一步 |
| --- | --- | --- |
| **Memory** | bitemporal 存储、published/observed 模式、快照、实体图、provenance、审计链、保留策略、加密 blob | 近重复检测、分布式/多写存储 |
| **Foresight** | 预测账本、baseline logistic 与 GBDT 分位数模型、情景树、conformal 区间、校准服务、在线 drift、settlement、model registry | 真实市场验证、更丰富的模型库 |
| **Analysis** | RSI/MACD/ATR/Bollinger/OBV、宽度、regime、行业 RRG、基本面、因子、事件、流动性/容量、期权、情绪、transcript、feature store、dashboard contracts | HMM/变点 regime、更深的基本面模型 |
| **Review** | 复盘、归因、反事实重放、人设 tournament | 叙事化复盘、人设进化 |
| **Taste** | 10 题 profile、大师先验、人设条件证据排序 | AgentDescent 风格的人设进化 |
| **Interface** | CLI 命令面（见 `janus --help`）、MCP server（38 个工具）、DSH 插件 panel/command/cron、无构建 Web 控制台、审批、签名分享 | 托管/多用户界面、移动端打磨 |
| **Evaluation** | BeliefBench runner、FinanceBench/FinBen/StockBench/InvestorBench 适配器、leakage fuzz、指标、baselines、leaderboard | 真实数据 walk-forward 报告、公开 leaderboard |
| **Data** | Tiingo、yfinance、SEC EDGAR、FRED / ALFRED、GDELT、RSS、scheduler、data quality、cache、blob store | 中国/港股适配器、期权/情绪/transcript 采集、盘中 |

## 它是怎么工作的

### 三个时间

每条观察都带：

- `published_at`：世界什么时候可能知道；
- `observed_at`：Janus 什么时候真的抓到；
- `valid_from` / `valid_to`：这条事实自身的有效期。

as-of 查询只看 `published_at` 和有效期。未来的数据可以已经在库里，但对历史视图不可见。这是回测和幻想的分界线。

### 预测账本

预测在结果之前写入：概率、horizon、模型版本、特征 hash。预测本身没有编辑路径，唯一允许的变更是在结果出来之后挂上 outcome。一个不能被证伪的预测，也无法被校准。

### 校准闭环

结果出来之后，Janus 打分、归因、写复盘。账本积累后，它能回答单次回测回答不了的问题：

- 高波动 regime 下，模型是不是过度自信？
- RSI 在震荡市有用、在趋势市反而有害吗？
- 哪个人设在哪个 horizon 上校准得更好？
- 证据变化之前，我们到底相信什么？

## 架构

```
┌─────────────────────────────────────────────────────────┐
│                      DSH (TypeScript)                    │
│  UI: 大盘 / 行业 / 个股 / 判断 / 校准                    │
│  Agent loop · cron · approvals · skill                   │
└───────────────────────────┬─────────────────────────────┘
                            │ MCP
┌───────────────────────────▼─────────────────────────────┐
│                    Janus Core (Python)                   │
│  data → memory → analysis → forecast → review → persona  │
│  bitemporal store · entity graph · feature store         │
│  calibration · BeliefBench · CLI                         │
└───────────────────────────┬─────────────────────────────┘
                            │
        ┌───────────────────┼───────────────────┐
        ▼                   ▼                   ▼
   免费数据             本地模型            可选付费
   Tiingo/yfinance      DeepSeek/Qwen       Polygon/FMP
   SEC/FRED/GDELT       Ollama/vLLM         (增强)
```

**为什么是 DSH：** 插件模型直接给 UI、cron、审批；也能接 FlyBot 和 bot-social。

**为什么是 Python：** 数据、指标、财报、回测、校准都在 Python 生态里。核心可以脱离 DSH 使用。

**为什么是 MCP：** 核心应该能被 Claude、ChatGPT、OpenCode、Cursor 调用。DSH 是第一个壳，不是唯一的壳。

更多见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) 和 [docs/adr/0002-architecture.md](docs/adr/0002-architecture.md)。

## 快速开始

需要 Python 3.11+ 和 [uv](https://docs.astral.sh/uv/)。

```bash
uv sync --locked --extra dev
uv run janus quickstart
uv run janus demo
uv run pytest
```

要让控制台读取真实存储数据，加上可选数据适配器并运行一条命令：

```bash
uv sync --locked --extra dev --extra data
uv run janus quickstart --serve --real
```

`--real` 会先检查数据源再写入，摄入默认美股宇宙，用刚写入的行物化
`panel:market`、`panel:sector` 和每个实体一个向量；`--serve` 启动本地 API 并打开控制台，`--open` 也可单独打开浏览器（同样会启动本地 API）。
`--skip-ingest` 只物化已有行；`janus doctor` 打印存储计数和某个时点已物化的面板。

或者：

```bash
make install
make demo
make test
```

`make install` 也会安装拒绝直接推送到 `main` 的 pre-push 钩子；不在 git 检出目录中时，它会打印一行说明并继续。

`pip` 备用：

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"
janus demo
```

Demo 完全离线，不需要 API key，也不需要网络。

## 环境变量

加载器读取以下变量；命令行参数优先于环境变量，环境变量优先于 `config.toml`，都未设置时使用默认值。

| 变量 | 设置项 | 默认值 | 可接受形式 |
| --- | --- | --- | --- |
| `JANUS_HOME` | 数据目录（`home`） | `~/.janus` | 文件系统路径；会展开 `~` |
| `JANUS_DB` | SQLite 存储（`db_path`） | `<home>/janus.db` | 文件系统路径；会展开 `~` |
| `JANUS_CONFIG` | 配置文件 | `<home>/config.toml` | 文件系统路径；会展开 `~` |
| `JANUS_TIMEZONE` | 时间戳渲染时区（`timezone`） | `UTC` | IANA 名称，如 `Asia/Shanghai`；未知名称会被拒绝 |
| `JANUS_LOG_LEVEL` | 日志阈值（`log_level`） | `INFO` | `DEBUG`、`INFO`、`WARNING`、`ERROR` 或 `CRITICAL`；会转为大写 |
| `JANUS_DSN` | Postgres DSN（`dsn`） | 未设置 | `postgresql://…`，需要 `postgres` 可选依赖；未知协议按名称拒绝 |

## 网页控制台

`core/janus/web/` 是无需构建的控制台：原生 HTML、CSS 和 JavaScript，
没有 CDN，也没有打包器。服务端把它和 API 一起提供：

```bash
uv run janus serve --port 8801
# 打开 http://127.0.0.1:8801/
```

`janus serve` 不会以开放 API 启动。未配置任何凭证时，它生成随机 token，
只在启动行打印一次；此后任何没有 `Authorization: Bearer <token>` 的 `/api/*`
请求都返回 `401`。要自选 token，导出 `JANUS_API_TOKEN`；要按席位分权，使用
`--team-tokens <文件>`。`/health`、`/metrics`、`/openapi.json` 和静态控制台
无需 token 即可访问，且 `/metrics` 的按路径计数有上限（多余路径折叠进一个
溢出桶），不能被无界增长。服务仍只绑定回环地址：这并不代表可以公开暴露。

它只表达一件事：在某一瞬间读一本账。页眉是 `as of` 时点；左页是当时相信的
记录，右页是账本当时对下一步的预期。切换标的会在同一时点重读两页，
所以日期是问题的一部分，而不是装饰。

它只调用文档里的 `/api/*`，是只读的。token 在启动时生成后，同源部署可以在
代理层注入 bearer token，浏览器永远看不到它；本地实例则只需粘贴一次 token，
默认只留在当前标签页，勾选后才记在本机。页面发送严格的
`default-src 'self'` 策略，除自身源外不发起任何请求，键盘可完整操作，
在 375 px 宽度下依然成立，并尊重 `prefers-reduced-motion`。

所有界面文案都带中英两读：选择中文后，导航、筛选、按钮、空状态、aria 文案、
图表坐标轴和日期都会切换，选择记在 `janus.locale`；数据本身（代码、来源、
信念原文）不翻译。日期按所选语言确定格式化（`7 Dec 2026`、
`2026年12月7日`），不跟随浏览器区域设置。页眉还可切换亮色与暗色，选择保存在
`janus.theme`，启动脚本在首帧前应用，暗色读者不会先看到一闪而过的亮色。

### 真实数据

控制台自己不发请求。最快路径是 `janus quickstart --serve --real`；下面两个
命令是同一流程，适合你自己选择数据源、窗口和代码：

```bash
# 1. 写入观察。Tiingo 需要 TIINGO_API_KEY；FRED 可加 --vintage。
janus ingest --source tiingo --entities SPY,QQQ,IWM,XLK,XLF \
  --start 2025-01-01 --end 2026-12-07

# 2. 用这些行物化研究台要读的向量。
janus features materialize --from-store --entity-id panel:market \
  --as-of 2026-12-08T00:00:00+00:00 --universe SPY,QQQ,IWM
janus features materialize --from-store --entity-id panel:sector \
  --as-of 2026-12-08T00:00:00+00:00 --benchmark SPY \
  --sector XLK=Technology --sector XLF=Financials
janus features materialize --from-store --entity-id ACME \
  --as-of 2026-12-08T00:00:00+00:00 --benchmark SPY
```

`--from-store` 只读 `published_at <= --as-of` 的行，所以物化过去的时点不会
借用后来才发布的行情。同一时点、同一批行重复物化是幂等的（哈希相同）；
同一时点写入不同向量会报 `conflict`，要显式 `--allow-revision`。历史不足
会明确拒绝，而不是画成 0：大盘向量至少需要 200 条可见收盘价，行业每个代码
至少 84 条。不传 `--sector` 时按 11 只 SPDR 行业 ETF 计算。`--index
SYMBOL=LABEL` 会把另一个已摄入代码的点位以你给的名字加入大盘。没有物化向量时，
研究台显示带写入命令的空状态；契约示例只在显式点击“预览示例”后加载，并始终带标注。

## Demo 输出

```text
Janus demo
============================================================
as_of:                 2026-01-15T00:00:00+00:00
observations visible:  20 (future row excluded)
current RSI(14):       85.5
thesis:                ACME remains constructive while RSI stays above 50 and price...
prediction:            P(up over 1M) = 0.65
prediction settled:    True
brier score:           0.1175
expected calib. error: 0.3333
taste match:           Lynch (0.96)
============================================================
This demo is research tooling, not investment advice.
```

数字来自玩具样本，只演示机制，不代表能力。

## Command-line quickstart

```bash
janus brief AAPL --json
janus snapshot AAPL --as-of 2026-01-02T00:00:00+00:00 --out snap.json
janus consensus import snapshot.json
janus consensus show ACME --as-of 2026-02-02T00:00:00+00:00 --metric eps --json
```

`consensus` 读取支持 `--mode published|observed`（默认 `published`）。
详见 [docs/CONSENSUS.md](docs/CONSENSUS.md)。

六组命令（`thesis`、`forecast`、`review`、`persona`、`features`、`beliefbench`）的
`--json` 形状与退出码见 [docs/CLI.md](docs/CLI.md)。

## 数据源

默认免费，付费源只是增强。遵守每个数据源的服务条款，不要转售数据。

| 需要 | 默认 | 备用 | 注意 |
| --- | --- | --- | --- |
| 行情 | Tiingo EOD | yfinance、Stooq | yfinance 非官方，会断 |
| 基本面 / 公告 | SEC EDGAR | FMP、Alpha Vantage | SEC 最权威；带 User-Agent |
| 宏观 | FRED / ALFRED | World Bank、IMF | point-in-time 用 ALFRED vintage |
| 新闻 / 事件 | GDELT | Marketaux、NewsAPI、RSS | GDELT 噪声大；RSS 更稳 |
| 中国 | AkShare | BaoStock、Tushare | 抓取型接口需要 fallback |

已知陷阱：延迟/非官方行情、财报重述、幸存者偏差、公司行动、发布时间 vs 抓取时间、新闻转载重复、股票代码变更。存储层会保留足够元数据来显式处理。

## 仓库结构

```
core/janus/
  data/          适配器契约与免费数据源
  memory/        models、SQLite store、as-of 辅助
  analysis/      指标、宽度、regime、行业
  forecast/      预测账本、校准、baseline
  thesis/        判断跟踪
  review/        debrief 与归因
  persona/       profile 向量与大师先验
  eval/          BeliefBench 与 walk-forward 骨架
  mcp/           可选 MCP server
  cli.py         本地 CLI
  demo.py        离线端到端 demo

dsh-plugin/      DSH 插件（TypeScript）：面板、命令、cron
docs/            架构、数据模型、预测、品牌、ADR
tests/           as-of、指标、账本测试
examples/        离线 demo 入口
```

## 路线图

历史的 50 个 issue 计划见 [docs/BACKLOG.md](docs/BACKLOG.md)。v0.2.0 发布说明见 [CHANGELOG.md](CHANGELOG.md)；v0.1.0 计划保留在 [docs/RELEASE_0.1.0.md](docs/RELEASE_0.1.0.md)。

- [x] 仓库脚手架
- [x] 领域契约与 JSON Schema
- [x] Schema 迁移
- [x] 配置加载与 `janus config doctor`
- [x] Golden demo 与 property-based as-of 测试
- [x] point-in-time 存储与 as-of 查询
- [x] published / observed 查询模式、快照、分页
- [x] Tiingo EOD 适配器
- [x] yfinance fallback 适配器
- [x] SEC EDGAR submissions 与 XBRL 适配器
- [x] FRED / ALFRED vintage 适配器
- [x] 实体图与 alias resolution
- [x] Provenance traversal API
- [x] Review gate、merge gate、PR 流程
- [x] Secret scan 与 release workflow
- [x] GDELT 事件摄入
- [x] RSS / IR 摄入
- [x] Ingestion scheduler 与 dead-letter queue
- [x] 数据质量检查
- [x] 技术指标引擎
- [x] 宽度、regime、行业轮动特征
- [x] point-in-time feature store
- [x] 大盘 / 行业 / 个股 dashboard contracts
- [x] 预测账本与校准原语
- [x] baseline 方向模型
- [x] 校准服务（Platt / isotonic）
- [x] 预测结算与 outcome resolver
- [x] 复盘与归因 baseline
- [x] 人设条件证据权重
- [x] 人设 profile 与大师先验
- [x] 离线 demo 与测试
- [x] 大盘 / 行业 / 个股 DSH UI
- [x] 预测引擎与情景树
- [x] 判断跟踪与复盘 baseline
- [x] 反事实重放
- [x] MCP server v1
- [x] DSH 插件 panel/command descriptors
- [x] DSH UI 与 cron
- [x] BeliefBench：lookahead-free 评测
- [x] 评测指标与 baselines
- [x] V1.1：期权 / 情绪特征
- [ ] V1.1：AgentDescent 人设进化
- [ ] V1.2：多市场与中国/港股适配器
- [x] V1.2：paper portfolio 组合构建
- [ ] V1.2：协作与托管多租户

## 评测

Janus 不声称 alpha。它声称预测可以被检查。

**BeliefBench** 是一个 lookahead-free 的评测框架：

- 历史 as-of 场景 + 解决时间；
- 证据 grounding：每个 claim 必须能落到来源 span；
- point-in-time 正确性：不用未来数据，不用重述数据；
- 校准：Brier、log loss、可靠性、ECE；
- 稳健性：按 regime、horizon、persona 切分。

Baseline 包括 random、always-up、always-down；RSI-only 与 buy-and-hold 计划中。没有 walk-forward、交易成本和明确样本，就不发布任何收益数字。

## 安全与隐私

- 默认本地优先；SQLite 存在 `~/.janus/janus.db`。
- 不保存券商凭证，不执行交易，不碰真钱。
- 仓库不提交密钥；`.env`、key、本地数据都被忽略。
- 数据留在你的机器上，除非你显式导出。
- Janus 不是投资建议。在中国，证券投资咨询需要牌照；Janus 定位为个人研究工具，不是荐股服务。

## FAQ

**这是投资建议吗？**
不是。它是研究工具，不推荐买卖。

**它会预测价格吗？**
不会。它给概率、情景、regime 估计，并在事后打分。

**必须用付费 API 吗？**
不用。核心闭环设计为免费数据 + 本地模型可跑，付费源只是增强。

**它会交易吗？**
不会。V1 不接券商。

**为什么叫 Janus？**
罗马门神、过渡之神；January 以他命名。两张脸是记忆与前瞻，不是两面派。

**为什么基于 DSH？**
插件模型直接提供 UI、cron、审批；Python 核心保持独立，壳可以换。

**能和 Claude、ChatGPT、OpenCode 一起用吗？**
可以，通过 MCP。DSH 只是第一个壳。

**和别的开源金融 Agent 有什么不同？**
大多数优化“交易决策”；Janus 优化“记忆 + 校准”的闭环：point-in-time 证据、不可变预测账本、会改变下一次预测的复盘。

**最难的技术点是什么？**
point-in-time 正确性和校准。LLM 不是最难的部分。

**能上生产吗？**
它是 `v0.2.0` 研究版：不变量和门禁有测试覆盖，但还没有发布真实市场成绩。用来探索、保留可审计的研究记录，不要用来管钱。

## 发布

版本字符串会在 `pyproject.toml`、`core/janus/__init__.py`、
`dsh-plugin/package.json` 和 `package-lock.json` 之间交叉检查。

```bash
python3 scripts/release.py --root .          # check
python3 scripts/release.py --bump 0.2.0      # dry-run
python3 scripts/release.py --bump 0.2.0 --write --message "..."  # apply
make release                                  # check + wheel/sdist + DSH tarball
make release-image                            # local Docker image
```

tag workflow 会重新构建 Python 分发包、DSH 插件 tarball 和容器镜像，然后
把产物上传到 GitHub release。

## 贡献

见 [CONTRIBUTING.md](CONTRIBUTING.md)。一句话：

- point-in-time，否则不算；
- LLM 负责推理，软件负责计算；
- 不做建议、不做执行、不承诺收益；
- 默认免费；
- 小接口，测不变量。

## License

Apache-2.0，见 [LICENSE](LICENSE)。

## 构建于

- [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)：插件壳与 agent loop。
- [MCP](https://modelcontextprotocol.io/)：工具契约。
- Python、pandas、NumPy、SQLite。
- 作者其他项目中的想法与模式：FlyBot、bot-social、AgentDescent、Fledge。Janus 是独立项目，不声称与它们存在隶属关系。
