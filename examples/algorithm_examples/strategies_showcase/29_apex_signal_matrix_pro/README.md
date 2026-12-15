# Apex Signal Matrix Pro

ASM Pro 的 Python 移植位于策略示例目录。研究层计算双向入场、强信号、退出、结构突破和扫流动性事件，并输出含入场、止损、三档目标及跟踪线的交易地图。长桥适配层按现有美股模拟账户能力执行买入和卖出平仓，空头信号可用于研究和独立选股。移植基于上游提交 `150aa19`。 [上游 Pine 源码](https://github.com/farbodghasemlu/apex-signal-matrix-pro/blob/150aa1963c554d3aecc3edea9fefe864ea6bd41a/src/asmPro.pine)

## 评分和时序

- `engine.py` 保留趋势、动量、市场结构、成交量参与度及 R:R 五项权重，默认 28%、28%、22%、10%、12%。加权后按高周期及行情状态调整，EMA 平滑后比较多空分差。默认入场 67 分、强信号 80 分、退出 48 分、方向优势超过 8 分，两侧共用 6 根冷却。
- 信号层使用已收盘 OHLCV。摆动高低点经过右侧窗口确认。基础周期在每根 K 线起点取得当时已结束的高周期值，历史和实时共用同一时间关系。美股适配默认 **1 小时 + 4 小时**，只用常规交易时段，按实际收市时间处理半日市和缩短的尾根。滑动预热窗口最多取 600 根 1 小时及 450 根 4 小时 K 线，分别至少 250 根。
- 原版 TP2 倍数决定 R:R，默认两侧均为 2。原版供需区裁剪后的 TP1 候选与固定倍数的地图 TP1 分开保留。TP1/2/3 为研究价位，退出由收盘固定止损、收盘跟踪止损、分数衰退或对手领先触发。
- 每次研究地图更新时默认重置跟踪线，避免反手继承旧方向保护线。要复现这一处原版状态行为，可用 `Settings(legacy_trail_carry=True)`。行情源、预热长度和高周期挂接的差异会影响与 TradingView 逐根对照的结果。

## 生成模拟账户股票池

从仓库根目录运行，环境需安装框架的 `longbridge` 扩展，并设置 `LONGBRIDGE_OAUTH_CLIENT_ID`。可将变量放在此示例目录的 `.env` 中，已导出的变量优先。选股使用只读行情连接。

```powershell
python -m examples.algorithm_examples.strategies_showcase.29_apex_signal_matrix_pro.screener --size 8
python -m examples.algorithm_examples.strategies_showcase.29_apex_signal_matrix_pro.screener --candidates AAPL,MSFT,NVDA,XOM --size 4
```

默认扫描内置的美股基础池。以截至最近完整交易日的 20 日平均成交额作流动性门槛，默认最低 2500 万美元，股价最低 10 美元。使用同一个 ASM 引擎，再过滤高周期方向、震荡和多空优势。结构空间以对侧供需区内侧约束 TP2，默认要求剩余收益距离至少为初始止损距离的 0.75 倍。先排强信号、普通信号，再按同向分、分差及结构空间排序。候选池是观察名单，实际订单仍需当时出现有效信号。

默认输出到 `resources/universe/YYYY-MM-DD-long.json`，其中包含行情截止时间、最新信号 K 线、入选理由字段及剔除原因。收盘后扫描会为下一个交易日生成清单。可使用 `--side short` 导出单独的空头研究清单。

## 长桥模拟账户

```powershell
python -m examples.algorithm_examples.strategies_showcase.29_apex_signal_matrix_pro.paper_app --mode check
python -m examples.algorithm_examples.strategies_showcase.29_apex_signal_matrix_pro.paper_app --mode paper --confirm-paper-account --iterations 0
```

预检写入 `resources/paper/preflight.json`。运行时每轮刷新当天多头清单，并写入 `health.json`。可用 `--universe-dir` 与 `--directory` 分别指定清单位置和模拟账户状态目录。模拟提交用实际卖一价重新核验结构空间和风险，默认单股最多使用 0.5% 净值风险，组合 2%，最多同时占用 4 个标的。信号仅在收盘后 120 秒内可开新仓。

清单缺失、过期或为空时暂停新开仓。掉池后取消剩余买单，有敞口则保留行情及退出管理。初始止损和跟踪状态按原买单保存，高周期行情缺失时仍按已确认基础周期检查价格保护。价格止损由模拟程序根据收盘数据触发卖出委托，收盘时段结束后的退出意图保留到可提交时段。

## 本地研究与验证

`engine.evaluate(bars, higher, higher_ends=ends)` 使用带时区、按开盘时刻排序的 Pandas OHLCV 表。高周期收盘时刻与 `higher` 逐行对应。`ApexSignalMatrix.generate_signal_series()` 输出框架的双向开平信号，按基础 K 线标签交给使用收盘价的向量回测。`prepare()` 返回因子和交易地图列，可用于逐根核对。常规时段框架数据可直接提供 1h 和 4h 两张表，扩展时段研究需提供实际高周期结束时间。

## 组合回测

用 `download.py` 通过长桥只读行情导出 30 或 60 分钟线、日成交额和交易日历。也可提供本地 CSV 或 Parquet。行情至少含 `Datetime`、`Symbol`、`Open`、`High`、`Low`、`Close`、`Volume`，时间须带 UTC 偏移。每个输入交易日需要完整正盘。用 `--source-minutes` 声明 1、5、30 或 60 分钟输入。日历列为 `Date,Close`，日成交额列为 `Symbol,Date,DollarVolume`。未提供日成交额时，使用各根输入线的收盘价乘成交量求和近似。

```powershell
$asm = "examples/algorithm_examples/strategies_showcase/29_apex_signal_matrix_pro/resources/backtest-2026"
python -m examples.algorithm_examples.strategies_showcase.29_apex_signal_matrix_pro.download --symbols AAPL MSFT NVDA AMD META TSLA AVGO JPM XOM UNH WMT CAT --start 2026-01-05 --end 2026-12-04 --directory "$asm/input"
python -m examples.algorithm_examples.strategies_showcase.29_apex_signal_matrix_pro.backtest --bars "$asm/input/hourly.parquet" --sessions "$asm/input/sessions.csv" --daily-turnover "$asm/input/daily-turnover.csv" --start 2026-07-15 --end 2026-12-04 --selection screener --output-dir "$asm/screener"
```

- 默认用至少 250 根已结束的 4h K 线及 250 根 1h K 线预热。回测从输入起点连续计算指标，模拟账户使用滚动预热窗口。报告从首个符合预热条件的完整交易日开始，或使用显式的 `--start` 与 `--end`。
- `--selection screener` 用前一交易日收盘的 ASM 分数和截至该日的 20 日均成交额重建当日股票池，默认每方向取前 8 只。`--selection fixed` 对同一输入标的比较仅取消股票池筛选时的表现。两种方式均保留入场信号和成交价的结构空间检查。
- 增频研究可用 `--selection rolling`，每个小时窗口的名单使用该窗口开盘时已确认的上一根小时线，成交额仍截至前一交易日。`--entry-trigger qualified_cross` 也允许各项入场条件从不齐全变为齐全时触发，连续合格不会反复触发。原触发方式使用 `--entry-trigger score_cross`，分数门槛和冷却期由 `--entry-threshold`、`--entry-cooldown` 设置。
- 对比 30 分钟入场可传 `--source-minutes 30 --signal-minutes 30 --pool-signal-minutes 60 --entry-cooldown 12`。这样每日名单使用 1h 分数和默认策略参数，入场和退出用 30 分钟信号，4h 过滤及正常交易时段约 6 小时的信号冷却保留。按根数定义的基础指标在 30 分钟设置下会覆盖更短的实际时间。
- 信号在收盘确认，委托在下一根可交易小时线开盘按滑点模型成交。新开仓信号不过夜，退出可以在下一交易日开盘成交。默认每边手续费 2.5 bps、滑点 2 bps，单股初始风险 0.5%、组合 2%、最多 4 仓、单股名义仓位 10%。默认只研究多头，`--side short` 或 `--side both` 可研究空头，模型未计借券费或可借量。
- 输出 `summary.json`、`trades.csv`、`equity.csv`、`universe.csv` 和 `open_positions.csv`。收益和最大回撤按小时收盘市值计算，期末未平仓单独列明用最后收盘价计值。下载时如果原始小时 OHLC 不自洽，会用同一小时内完整的 5 分钟数据重建并记入 `repairs.csv`。
- `summary.json` 的 `entry_funnel` 逐层记录标的与方向的 K 线数、合格数、候选信号和冷却后的信号。`skipped_entries` 记录股票池挡下、已有持仓、同根退出、结构空间不足和过期等原因。`universe.csv` 包含观察时间及名单生效时间，可核对盘中名单只使用已确认行情。

### 保留的验证候选

`--profile score_entry_trail` 用于复跑「原入场＋成交后跟踪线」。默认采用 1h 入场、4h 对齐、67 分门槛、6 根冷却、每日动态选股及相同的仓位预算。跟踪线的极值从模拟成交后开始累计。省略 `--profile` 可跑滚动跟踪线基线，显式参数优先，报告记录生效参数。

第三轮 24 股对照中，候选在 2025 年的 102 个交易日成交 30 笔，净盈亏由基线的 $584.21 提高至 $808.81。2026 年的 101 个交易日成交 21 笔，净盈亏由 −$223.37 提高至 −$144.60，其中共同成交的 20 笔合计减少 $7.91，差异主要来自一笔额外成交。两段历史结果作为默认参数的复现基准。 [第三轮对照](resources/pullback-round3/comparison-all.csv) · [逐笔归因](resources/pullback-round3/anchor-attribution.csv)

后续用新时段做同表对照，只切换跟踪线，分别记录常规成本及较高成本下的净盈亏、单笔期望、最大回撤和共同成交的盈亏变化。若收益差仍主要由一笔独有成交贡献，继续保留为研究候选。

### 回踩入场对照

在相同每日股票池中用 `--entry-pattern pullback_reclaim` 研究回踩确认。多头要求高周期过滤仍通过、EMA21 在 EMA55 上方、价格收盘回踩 EMA21 且守住 EMA55。随后 4 根信号 K 线内，收盘收复 EMA21、当根上涨且收盘抬高，并满足趋势、动量、分差及风险门槛。确认价距离 EMA21 最多 1.5 ATR，默认最低综合分 62。空头镜像。

- `pullback_break` 进一步要求确认收盘超过前一根的高点，空头要求低于前一根低点。`score_or_pullback` 合并原始入场和回踩确认，两类共用信号冷却。 `trades.csv` 的 `entry_kind` 可区分成交来源。
- `--pullback-confirmation momentum_turn --pullback-score 50` 可研究回踩后的动量回升。它要求趋势子分至少 60，且本方动量子分较前一根上升至少 3 分。分差、高周期、回踩窗口、最大延伸距离和结构空间检查继续生效。
- `--trail-basis entry` 以实际模拟成交后观察到的极值推进跟踪线。`--trail-basis pullback_entry` 仅对回踩入场这样计算。分别与默认的滚动极值模型比较，可以分辨增频来自新入场还是退出机制变化。
- 回测先计算原始每日名单，再替换入场候选。`download.py --sessions` 可导入外部归档的交易所日历，与长桥历史价量一同用于较早区间的回放。

```powershell
python -m unittest tests.test_apex_signal_matrix_pro tests.test_apex_signal_matrix_backtest -v
```

本目录的移植保留 FarbodGhasemlu 的上游版权声明，采用 GPL-3.0-or-later。 [上游授权声明](https://github.com/farbodghasemlu/apex-signal-matrix-pro/blob/150aa1963c554d3aecc3edea9fefe864ea6bd41a/LICENCE) · [GPL 正文](COPYING)
