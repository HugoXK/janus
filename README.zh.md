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
  <img alt="Status" src="https://img.shields.io/badge/status-0.3.0%20research-blue">
</p>

<p align="center"><a href="README.md">English</a> | 中文</p>

---

> **状态：** `v0.3.0` 研究版。point-in-time 存储（SQLite 与 PostgreSQL）、技术指标引擎、预测账本、校准服务、情景与分位数预测、复盘/反事实闭环、paper portfolio、DSH 插件、Web 控制台、45 个工具的 MCP server、point-in-time 检索索引和 9 个数据源适配器已经就位。尚未就位的是：已发布的真实市场成绩、托管多租户和公开 leaderboard。这是研究工具，不是投资建议，也不执行交易。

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
- [环境变量](#环境变量)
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
| 审计链能发现被改写的行并对追加去重；迁移前的行会被回填 | `tests/test_audit_chain.py`、`tests/test_audit_backfill.py`、`janus audit verify`、`janus audit backfill` |
| 配置优先级与 doctor 有测试 | `tests/test_config.py`、`janus config doctor` |
| 未来数据永远不会进入 as-of 视图 | `tests/test_asof.py` |
| published / observed 两种模式、快照、分页 | `tests/test_asof.py` |
| as-of 性质在生成输入下成立 | `tests/test_asof_hypothesis.py` |
| Tiingo 复权字段正确，重复摄入幂等 | `tests/test_tiingo.py` |
| 每个已交付适配器都能通过 `janus ingest` 进入 scheduler | `tests/test_ingest_cli.py` |
| 已存储行情可按 point-in-time 物化出大盘、行业与个股面板 | `tests/test_features_from_store.py` |
| 实体图能解析 ticker、CIK、名称 | `tests/test_entities.py` |
| 证券主数据与指数成分按 point-in-time 生效 | `tests/test_security_master.py` |
| 公司行动驱动显式、可重放的价格复权 | `tests/test_corporate_actions.py` |
| 引用解析到精确来源 span，而不是摘要 | `tests/test_source_spans.py` |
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
| 流动性/ADV、价差、冲击与容量都是显式的 as-of 数值 | `tests/test_liquidity.py`、`janus liquidity` |
| 特征漂移、覆盖率与新鲜度共同裁决 promotion | `tests/test_drift.py` |
| Dashboard contracts 可验证 | `tests/test_dashboards.py` |
| baseline logistic 模型与 model card | `tests/test_baseline_model.py` |
| 校准服务（Platt / isotonic） | `tests/test_calibration_service.py` |
| conformal 方向集合与区间保持有限样本覆盖率 | `tests/test_conformal.py`、`janus conformal` |
| 时间衰减的重新校准会报告有效样本量与漂移告警 | `tests/test_online_calibration.py`、`janus calibration` |
| 预测组合按已结算成员加权，并限制集中度 | `tests/test_combination.py`、`janus forecast combine` |
| settlement 解析方向，禁止重复结算 | `tests/test_settlement.py` |
| 复盘归因占比和为 1 | `tests/test_debrief.py` |
| 判断生命周期迁移带引用、可回退、防篡改 | `tests/test_thesis_lifecycle.py` |
| 人设权重会改变证据排序 | `tests/test_persona_weighting.py` |
| MCP service 往返 | `tests/test_mcp_service.py` |
| BeliefBench runner 与 baselines | `tests/test_beliefbench.py` |
| 时间泄漏套件能抓住未来、重述、重复与被打乱顺序的行 | `tests/test_leakage.py`、`janus eval leakage` |
| GDELT / RSS 映射为 observation | `tests/test_gdelt.py`、`tests/test_rss.py` |
| 复盘/人设工具同时暴露给 CLI 与 MCP | `tests/test_review_interface.py` |
| 预测/复盘 CLI 流程可脚本化且有测试 | `tests/test_cli_forecast_review.py` |
| 反事实重放与人设 tournament 是确定性的 | `tests/test_counterfactual.py`、`tests/test_persona_tournament.py` |
| blob 按内容寻址，GC 只回收未被引用的载荷 | `tests/test_blob.py` |
| 分位数/情景工具通过 MCP service 暴露 | `tests/test_forecast_interface.py` |
| 分位数、情景与 walk-forward 的成本/泄漏都有测试 | `tests/test_quantiles.py`、`tests/test_scenarios.py`、`tests/test_backtest.py` |
| brief/snapshot CLI 命令可脚本化 | `tests/test_cli_brief_snapshot.py` |
| 本地 API 暴露请求指标与 X-Request-ID | `tests/test_server.py` |
| 本地 JSON API 发布 OpenAPI 契约 | `tests/test_server.py` |
| DSH 面板无需构建即可渲染同一份 API 载荷 | `dsh-plugin/src/panel-render.ts`、`dsh-plugin/test/panel-render.test.js` |
| 共享 SQLite 访问在多个工作线程之间串行化 | `tests/test_store_threading.py` |
| 冲突事实两侧都保留，并按留审计的策略裁决 | `tests/test_conflicts.py` |
| 基本面是 as-filed 的、带 provenance 链接，事件标记引用 id | `tests/test_fundamentals.py` |
| 快照归档防篡改，且能重放出完全相同的特征 | `tests/test_snapshot_archive.py` |
| 研究 bundle 对快照、模型、预测与报告取哈希 | `tests/test_bundle.py`、`janus bundle verify` |
| transcript 是 point-in-time 的，可按说话人/章节查询，缺失电话会报错 | `tests/test_transcripts.py` |
| 保留策略只删除已过期行；脱敏是深拷贝且不改动原数据 | `tests/test_retention.py` |
| 研究报告是确定性的、受 as-of 约束并引用来源 | `tests/test_report.py` |
| 重试、dead letter、replay，以及被隔离的存储故障 | `tests/test_scheduler.py` |
| 存储完整性、备份校验、恢复、统计与 vacuum 都有测试 | `tests/test_maintenance.py` |
| 数据质量检查能抓住重复、未来、过期数据 | `tests/test_quality.py` |
| 预测不可变，只能结算一次 | `tests/test_ledger.py` |
| RSI 有界；MACD / Bollinger / OBV 行为正确 | `tests/test_indicators.py` |
| 离线闭环不需要付费 API，且输出匹配 golden file | `tests/test_demo_golden.py` |
| 存储契约同时跑在 SQLite 与 PostgreSQL 上；未配置 DSN 时是带名字的 skip | `tests/test_store_contract.py`、`tests/test_store_dialect.py`、`tests/test_postgres_ddl.py` |
| 滚动窗口摄入与到期源轮询在 CLI 层被钉住 | `tests/test_ingest_window.py`、`tests/test_poll_run.py`、`janus sources poll-run` |
| 首次运行报告存储里真实有什么，而不是画一份契约示例 | `tests/test_quickstart.py`、`tests/test_cli_doctor.py`、`tests/test_web_first_run.py` |
| point-in-time 汇率只在发布时刻之后可见；缺失货币对是带类型的拒绝 | `tests/test_fx_rates.py`、`janus fx` |
| 交易日历按 as-of 例外表回答场馆交易日 | `tests/test_calendar.py`、`janus calendar` |
| 数据商授权窗口同时把关摄入与导出 | `tests/test_entitlements.py`、`janus license` |
| 应计与现金转换由 as-filed 基本面计算 | `tests/test_fundamentals.py`、`core/janus/analysis/earnings.py` |
| 检索从 point-in-time 索引作答，并给出精确引用 span | `tests/test_retrieval.py`、`janus retrieve` |
| regime 模型是 point-in-time 的高斯 HMM，并带 walk-forward 卡片 | `tests/test_regime_model.py`、`tests/test_regime_eval.py`、`janus regime` |
| NAV 按所选货币、以 as-of 汇率报告 | `tests/test_portfolio_fx.py` |
| 每个 MCP 工具都声明时间契约；无法遵守 `as_of` 的读工具会让构建失败 | `tests/test_mcp_temporal_contract.py` |
| MCP 调用方各写各的库；未认证调用是带名字、不含路径的拒绝 | `tests/test_mcp_tenancy.py`、`tests/test_mcp_unauthenticated.py` |
| MCP 返回的文本被清洗并截断，并点名被截断的字段 | `tests/test_mcp_text.py` |
| MCP 的 consensus surprise 工具返回与 CLI 相同的文档 | `tests/test_mcp_consensus_surprise.py` |
| 审批可跨调用方存储列出，并写回拥有它的那一个库 | `tests/test_team_approvals.py`、`tests/test_team_export.py` |
| 审计检查点用 Ed25519 签名，只凭公钥即可验证 | `tests/test_audit_sign.py` |
| 公开的 leaderboard 带分离式 Ed25519 签名 | `tests/test_leaderboard_sign.py` |
| 真实数据 walk-forward 报告在其提交夹具上逐字节可复现 | `tests/test_real_report.py`、`scripts/real_report.py` |
| 人设进化只有在 hold-out 上严格变好时才写入新版本 | `tests/test_persona_evolution.py`、`janus persona evolve` |
| 有界只读研究计划可校验、可重放 | `tests/test_agent_plan.py`、`janus agent plan` |
| 控制台对读视图分页，并说明当前显示的范围 | `tests/test_web_pagination.py` |
| 信念提醒是账本记录的状态，不是价格波动 | `tests/test_web_desk_alerts.py` |
| 信念页展示存储已保存的、带引用的生命周期日志 | `tests/test_web_lifecycle.py` |
| 每周发布规划器可离线分配下一个版本 | `tests/test_weekly_release.py`、`scripts/weekly_release.py` |
| 发布清单是确定性的、可签名的，并从 `uv.lock` 解析组件 | `tests/test_release_manifest.py`、`tests/test_release_asym.py`、`tests/test_sbom_lock.py` |
| 判断、预测与结果字段静态加密；轮换与退役中断后可续跑 | `tests/test_encryption_at_rest.py`、`janus keys` |

Demo 会展示：20 条可见观察、排除一条未来数据、计算 RSI、记录并结算一个预测、在一个玩具样本上计算 Brier / ECE、匹配一个人设。数字只是冒烟测试，不是 benchmark。

## 功能状态

| 模块 | 现在 | 下一步 |
| --- | --- | --- |
| **Memory** | 跑在 SQLite 或 PostgreSQL 上的 bitemporal 存储、published/observed 模式、快照、实体图、provenance、带签名检查点的审计链、保留策略、带密钥轮换的字段级加密、point-in-time 检索索引 | 近重复检测、分布式/多写存储 |
| **Foresight** | 预测账本、baseline logistic 与 GBDT 分位数模型、情景树、conformal 区间、校准服务、在线 drift、settlement、model registry、regime model card | 真实市场验证、更丰富的模型库 |
| **Analysis** | RSI/MACD/ATR/Bollinger/OBV、宽度、规则与 HMM regime、行业 RRG、含应计与现金转换的基本面、因子、事件、流动性/容量、VaR/CVaR 与压力测试、协方差收缩、期权、情绪、transcript、feature store、dashboard contracts | 变点 regime、更深的基本面模型 |
| **Review** | 复盘、归因、反事实重放、人设 tournament、hold-out 人设进化 | 叙事化复盘 |
| **Taste** | 10 题 profile、大师先验、人设条件证据排序、hold-out 门后的 AgentDescent proposer | — |
| **Interface** | CLI 命令面（见 `janus --help`）、MCP server（45 个工具）、DSH 插件 panel/command/cron 与可安装的 PWA、无构建 Web 控制台、带审批的团队工作区、签名分享、有界只读 agent 计划 | 托管/多用户界面、更深的移动端打磨 |
| **Evaluation** | BeliefBench runner、FinanceBench/FinBen/StockBench/InvestorBench 适配器、leakage fuzz、指标、baselines、版本化 pack、签名 leaderboard、纯价格 walk-forward 报告框架 | 由操作者发布的真实数据报告、公开 leaderboard |
| **Data** | Tiingo、yfinance（日线与盘中）、AkShare、Tushare、BaoStock、SEC EDGAR、FRED / ALFRED、GDELT 与 GKG、RSS、带轮询计划的 scheduler、data quality、cache、blob store、交易日历、point-in-time 汇率、按源授权窗口 | 期权/情绪/transcript 采集 |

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
│  Agent loop · cron · skill · 可安装的 PWA 面板           │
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
   已交付的适配器      默认离线             可选叙述
   Tiingo/yfinance     模板叙述             OpenAI 兼容
   SEC/FRED/GDELT      + 本地模型           --provider-url
   中国/港股数据源     （无需 key）         （你自己的 key）
```

**为什么是 DSH：** 插件模型直接给面板、命令与 cron，不必重做一套 UI。审批、分享与
调度都在 Python 核心里，壳可以换而不丢它们。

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
`panel:market`、`panel:sector` 和每个实体一个向量；`--serve` 启动本地 API，配合
`--real` 时才会打开控制台，`--open` 则单独打开浏览器并同样启动本地 API。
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

其余开关由所属界面读取，而不是由加载器读取：本地 API 用 `JANUS_API_TOKEN` 与
`--team-tokens`，MCP 调用方用 `JANUS_MCP_ISOLATION` 与 `JANUS_MCP_TOKEN(S)`，静态
加密用 `JANUS_MASTER_KEY`（或 `JANUS_MASTER_KEY_FILE`），可观测性用
`JANUS_TRACES` / `JANUS_METRICS`。数据商凭证见[数据源](#数据源)；每个开关在
[docs/MCP.md](docs/MCP.md)、[docs/AUDIT-CHAIN.md](docs/AUDIT-CHAIN.md)、
[docs/COLLABORATION.md](docs/COLLABORATION.md) 与
[docs/OBSERVABILITY.md](docs/OBSERVABILITY.md) 中随所属界面一起说明。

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

设计只有一件事：在某一瞬间读一本账。默认的**研究台**回答“扫一眼”的问题：
regime、宽度、波动、校准与覆盖五个 KPI（每个 KPI 都能打开解释它的面板或页面）；
带指数点位与 regime 概率的态势卡；行业轮动图（RS 比率对 RS 动量，气泡大小为宽度）
配领先/落后一行与精确数值表；可靠性图；自选列表；各实体最新存储行；一行数据健康
说明（点名最新一行与任何过期数据源）；**信念提醒**卡列出此刻状态为 `weakened`
或 `strengthened` 的信念（减弱优先，最多八条，并说明它画的是哪一段）；以及最新
信念。页眉带 `as of` 时点、逐日按钮与 `Now`，每张卡都服从它。可分享的 hash 路由
钉住你正在读的东西：`#/desk`、`#/entities`、`#/entity/ACME`、`#/thesis/<id>`、
`#/ledger`、`#/panels/market`、`#/calibration`，`?as_of=` 附在 hash 上；旧的
`?view=&entity=` 链接仍然可用。`Search`（`/` 或 `⌘K`）在一个列表里搜索分区、
面板、实体与信念，每个视图有自己的 `document.title`。

下钻是页面，不是侧栏：**实体**是可筛选的覆盖索引，合并“有观察的实体”和
“有可见信念的实体”；**实体档案**是一条记录，含以市场状态呈现的带引用读出、
已存储的价格路径、说明自己画了哪一段历史的观察/信念时间线、预测簿与 provenance
卡；**信念**是一条判断，含假设、催化、风险与反证条件、记录的概率、读取存储已有
带引用且带摘要链的状态迁移的**状态历史**卡，以及更早/更新导航。**账本**在此之上
加自由文本与实体筛选，并在原地展开每一行。可能超出一屏的列表分页而不是滚动：
覆盖索引每页 50 行，账本 25 行，面板数值列表先画 60 个点并提供
`Show all N points`，分页器显示 `x–y of N · page i/j`，筛选、搜索、实体或时点
变化时回到第一页。

它只调用文档里的 `/api/*`，是只读的。token 在启动时生成后，同源部署可以在
代理层注入 bearer token，浏览器永远看不到它；本地实例则只需粘贴一次 token，
默认只留在当前标签页，勾选后才记在本机。页面发送严格的
`default-src 'self'` 策略，除自身源外不发起任何请求，键盘可完整操作，
在窄视口下会重排（最窄断点 520 px），并尊重 `prefers-reduced-motion`。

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
研究台显示带写入命令的空状态；契约示例只在显式点击“预览示例”后加载，并在横幅与
它所替代的数值处都带标注。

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
`--json` 形状与退出码见 [docs/CLI.md](docs/CLI.md)。运行 `janus --help` 查看完整
命令面：47 个命令组与 20 个顶层命令。

## 数据源

仓库交付 9 个适配器，都可通过 `janus ingest --source` 调用；其中 3 个需要凭证，
6 个不需要。默认免费——遵守每个数据源的服务条款，不要转售数据。

| 需要 | 已交付的数据源 | 凭证 | 注意 |
| --- | --- | --- | --- |
| 行情（美股） | `tiingo`、`yfinance` | Tiingo 需要 `TIINGO_API_KEY` | yfinance 非官方，会断；`--interval` 可读盘中 bar |
| 行情（中国 / 港股） | `akshare`、`tushare`、`baostock` | Tushare 需要 `TUSHARE_TOKEN` | AkShare 与 BaoStock 不需要凭证；港股代码会解析出自己的市场与货币 |
| 基本面 / 公告 | `sec_edgar` | `SEC_USER_AGENT`（可选） | SEC 最权威；重述不会覆盖 as-filed 事实；未设置时使用默认 User-Agent |
| 宏观 | `fred` | `FRED_API_KEY` | `--vintage` 读取 ALFRED 的 point-in-time 序列 |
| 新闻 / 事件 | `gdelt`、`rss` | 无 | GDELT 噪声大，并带 GKG 适配器；RSS 需要 `--feed`，并用条件 GET 复验 |

付费源只是增强，本仓库并不提供它们的适配器。加载器同时读取
`NEWSAPI_API_KEY` 与 `MARKETAUX_API_KEY`（让操作者配置的 key 能被识别），但没有
任何已交付的适配器会用到它们。

已知陷阱：延迟/非官方行情、财报重述、幸存者偏差、公司行动、发布时间 vs 抓取时间、新闻转载重复、股票代码变更。存储层会保留足够元数据来显式处理。

## 仓库结构

```
core/janus/
  data/          适配器契约、9 个数据源适配器、scheduler、日历、汇率、授权
  memory/        models、SQLite 与 PostgreSQL 后端、迁移、as-of 辅助、审计链
  retrieval/     带精确引用 span 的 point-in-time 词法索引
  analysis/      指标、宽度、regime（规则与 HMM）、行业、基本面、流动性
  forecast/      预测账本、校准、baseline 与分位数引擎
  thesis/        判断跟踪与带引用的生命周期迁移
  review/        复盘、归因、反事实重放、case file
  persona/       profile 向量、大师先验、hold-out 进化
  portfolio/     paper portfolio、配置器、VaR/CVaR、风险预算
  eval/          BeliefBench、pack、leaderboard、leakage、walk-forward 报告
  mcp/           MCP server、按调用方隔离的存储、工具注册表、鉴权
  agent/         有界只读研究计划
  share/         审批优先的签名分享
  brief/         定时 brief、drift 与 quality 作业、叙述
  dx/            让文档里的契约保持可执行的检查
  web/           由 `janus serve` 提供的无构建控制台
  cli.py         本地 CLI
  server.py      只读本地 JSON API
  markets.py     场馆注册表：MIC、时区、货币、代码后缀
  demo.py        离线端到端 demo
  （顶层其余）    config、contracts、api schema、logging、metrics、status、team、release、telemetry

dsh-plugin/      DSH 插件（TypeScript）：面板、命令、cron、可安装的 PWA
docs/            架构、数据模型、预测、品牌、ADR、backlog 记录
mkdocs.yml       文档站点：严格构建、生成的 API 参考
tests/           as-of、存储契约、控制台与账本测试
examples/        离线 demo 入口、case study、日历夹具
schemas/         冻结的领域 JSON Schema
config/          brief 与 schedule 的示例配置
deploy/          每周发布的 cron 示例
scripts/         发布、SBOM、文档与检查脚本
.github/         CI、review 与 merge 门禁、nightly、安全与发布 workflow
uv.lock          每个 job 安装的依赖解析结果
```

## 路线图

历史的 50 个 issue 计划见 [docs/BACKLOG.md](docs/BACKLOG.md)。v0.3.0 发布说明见 [CHANGELOG.md](CHANGELOG.md)；v0.1.0 计划保留在 [docs/RELEASE_0.1.0.md](docs/RELEASE_0.1.0.md)。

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
- [x] V1.1：AgentDescent 人设进化
- [x] V1.2：多市场与中国/港股适配器
- [x] V1.2：paper portfolio 组合构建
- [x] V1.2：协作工作区与审批
- [ ] V1.2：托管多租户
- [ ] 公开 leaderboard
- [ ] 由操作者发布的真实数据报告

## 评测

Janus 不声称 alpha。它声称预测可以被检查。

**BeliefBench** 是一个 lookahead-free 的评测框架：

- 历史 as-of 场景 + 解决时间；
- 证据 grounding：每个 claim 必须能落到来源 span；
- point-in-time 正确性：不用未来数据，不用重述数据；
- 校准：Brier、log loss、可靠性、ECE；
- 稳健性：按 horizon 与 tag 切分，pack 覆盖按 regime 计数。

Baseline 包括 random、always-up、always-down；RSI-only 与 buy-and-hold 计划中。
pack 带版本，holdout pack 由摘要钉住，且只在 `--allow-holdout` 之后加载；公开的
leaderboard 带分离式 Ed25519 签名。

`scripts/real_report.py` 在纯价格面板上跑 walk-forward 报告，评分五个确定性
arm（`always_up`、`always_down`、带种子的 `random`、`logistic`、`gbdt`），holdout
面板单独评估。仓库交付的是这套框架和一份合成夹具；面板由操作者提供，其摘要随
报告一起走。见 [docs/REAL-DATA-RUNBOOK.md](docs/REAL-DATA-RUNBOOK.md)。没有
walk-forward、交易成本和明确样本，就不发布任何收益数字。

## 安全与隐私

- 默认本地优先；SQLite 存在 `~/.janus/janus.db`，或使用你在 `JANUS_DSN` 里指定的 PostgreSQL DSN。
- 本地 API 没有凭证就不提供服务：`janus serve` 会自己生成一个（或读取 `JANUS_API_TOKEN` / `--team-tokens`）；唯一的免认证路径是进程内的 `allow_unauthenticated=True` 选项，它拒绝非回环主机，只用于仅回环的测试。
- 没有有效 token 的 MCP 调用方会以 `token_invalid` 被拒绝；每个调用方写自己的库，每一次被放行的读取都会留审计。
- 审计链防篡改，检查点可用 Ed25519 签名，`janus team audit` 把每个调用方库的审计轨迹投影成一份导出。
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
不会。没有券商接入，也没有下单路径。`janus exec simulate` 只在已记录的流动性上
重放成交、成本与容量，不下任何单。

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
它是 `v0.3.0` 研究版：不变量和门禁有测试覆盖，walk-forward 框架随仓库交付但只带
合成夹具，还没有发布真实市场成绩。用来探索、保留可审计的研究记录，不要用来管钱。

## 发布

版本字符串会在 `pyproject.toml`、`core/janus/__init__.py`、
`dsh-plugin/package.json` 和 `dsh-plugin/package-lock.json` 之间交叉检查。

```bash
python3 scripts/release.py --root .          # check
python3 scripts/release.py --bump 0.3.0      # dry-run
python3 scripts/release.py --bump 0.3.0 --write --message "..."  # apply
make release                                  # check + wheel/sdist + DSH tarball + SBOM + manifest
make release-image                            # local Docker image
```

tag workflow 会重新构建 Python 分发包与 DSH 插件 tarball，从 `uv.lock` 解析 SBOM，
在单独持有密钥的 job 里签名清单，通过可信发布推到 PyPI，把 `linux/amd64` 与
`linux/arm64` 镜像推到 GHCR，并把每个产物的 sha256 写进 release notes。

`scripts/weekly_release.py` 依据已发布的 tag 与
[docs/releases/README.md](docs/releases/README.md) 里的节奏规划下一个版本：UTC 周五
12:00 触发、13:00 补跑，每个 ISO 周一个版本，记录在
`docs/releases/abandoned.json` 里但没有 release 的 tag 仍然占用它的版本号。它只用
标准库，可离线运行。`janus release manifest`、`janus release sign-asym` 与
`janus release verify` 逐字节构建、签名并复核 `dist/`；
[docs/RELEASE.md](docs/RELEASE.md) 说明了安装方可以验证的签名。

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
