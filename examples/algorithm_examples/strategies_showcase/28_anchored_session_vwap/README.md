# 美股日内 Session VWAP 均值回归

以 SPY.US、QQQ.US 为固定模拟组合，使用已收盘的正盘 5m K 线，只做多。信号规则独立实现自 Serghey Dimitroglo 的 [SessionVWAP_Strategy.pine](https://github.com/sergheydimitroglo-arch/anchored-session-vwap/blob/main/SessionVWAP_Strategy.pine)。上游版权为 Copyright (c) 2026 Serghey Dimitroglo，采用 [MIT 许可](https://github.com/sergheydimitroglo-arch/anchored-session-vwap/blob/main/LICENSE)。

## 策略规则

- 每个美东交易日从 09:30 重新累计典型价 HLC3 的成交量加权均值与总体标准差。当日首根、开盘锚点缺失或盘中缺根后，均不产生入场信号。
- 当根最低价触及或跌破下方 2σ，前一根最低价严格高于其自身下方 2σ，当根成交量严格大于此前 20 根正盘均量的 1.2 倍。同向信号间隔至少 10 根。量均线和冷却在相邻交易日间延续。
- 只有收盘价处于下方 3σ 与 VWAP 之间才发出开仓意图。原买单冻结这两个绝对价格，成交后分别作为止损与目标。模拟盘再按实际卖一价复核入场空间，单笔名义仓位上限 5%，整股向下取整，单笔初始止损风险上限为净值的 0.5%。资金较少时可能买不到一股。
- 可选 SPY 趋势过滤比较同日最近两根已完成 15m 的收盘价，以及对应时刻的当日 5m 累计 VWAP。两者都下降时跳过开仓。未形成两根完整 15m 或基准缺失时也暂停开仓。两组实验都按原始触带信号计冷却。
- 收盘前 5 分钟开始退出。完整交易日为 15:55，半日市为 12:55（美东）。模拟盘先撤冲突挂单，确认终态并重查实际持仓，再提交卖单。

## 离线回放

在仓库根目录安装框架及长桥额外依赖，示例命令如下。离线 CSV 回放本身只使用 pandas 和 NumPy。

```shell
poetry install -E longbridge
cd examples/algorithm_examples/strategies_showcase/28_anchored_session_vwap
```

在本目录的 `.env` 中配置 `LONGBRIDGE_OAUTH_CLIENT_ID`，或在终端导出同名变量。下载和模拟盘入口都会读取本目录的 `.env`，终端已设置的变量优先。下面的下载命令通过只读历史行情接口取得两个 ETF 的未复权分钟线和实际交易日历。下载范围只接受已经结束的历史日期。

```shell
poetry run python download.py --start 2025-03-03 --end 2025-03-14 --directory resources/history
poetry run python backtest.py --minutes resources/history/QQQ.US-1m.csv --spy-minutes resources/history/SPY.US-1m.csv --sessions resources/history/sessions.csv --start 2025-03-05 --fee-bps 2.5 --slip-bps 2 --trades resources/qqq-trades.csv
```

替换 `--minutes` 为 SPY 文件可研究 SPY 本身。两个 ETF 各自回放、各自记账，不能把两份收益相加作为共享资金组合收益。建议在统计起始日期前提供至少两个完整交易日作预热。

自备分钟 CSV 使用 `Datetime,Open,High,Low,Close,Volume`，时间戳含 UTC 偏移，表示该分钟的**开始**。日历 CSV 使用 `Date,Close`，例如 `2025-11-28,13:00`。逐日核对开收市区间，遇到缺分钟立即报告具体日期，避免把缺失行情当作提前收市或虚构成交路径。

| 输出模型 | 入场 | 退出 |
|---|---|---|
| `close` | 使用信号根收盘价 | 固定价格触发；从信号收盘后的第一分钟开始检查 |
| `next_open` | 下一分钟开盘价加单边滑点，超出冻结区间则跳过 | 跳空按开盘价处理，否则按触发价，卖出再扣单边滑点 |

两个模型都使用整股、同样的仓位限制、提前清仓和双边费用，方便衡量成交假设造成的差异。回放在开盘价已穿越阈值时先按开盘处理；否则，同一分钟两侧都触及时按止损先到并计数。`closed_trade_max_drawdown` 只按每笔平仓后的净值计算。费率和滑点为研究参数，需按自己的费用表和模拟盘成交记录调整。

## 长桥模拟盘

### 盘前股票池

在开盘前或上一交易日收盘后运行 `universe.py`。它查询美股交易日历，取目标交易日前 **20 个已结束交易日**，逐只读取未复权日线的美元成交额。候选文件包含 `symbol,asset,group` 三列。`asset` 为 `stock` 或 `etf`。`group` 用于限制同组风险，可按行业或主要风险暴露维护。自带候选表是可编辑的起始名单，历史研究应保存当时使用的候选表。

昨收至少 10 美元、20 日成交额中位数至少 1 亿美元且日线齐全的标的，按成交额降序取前 30 只，每组最多 5 只普通股。可通过 `--candidates` 更换候选表，`--size`、`--sector-cap` 调整上限。名单保存在 `resources/universes/YYYY-MM-DD.json`，包含生成时间、日线截止日和筛选记录。可用 `--events` 读入 `trading_date,symbol,event` CSV 来标记已知财报或公司行动。事件标记用于研究记录。

在本示例目录执行：

```shell
poetry run python universe.py
poetry run python paper_app.py --mode check --universe-dir resources/universes --directory resources/paper
poetry run python paper_app.py --mode paper --confirm-paper-account --universe-dir resources/universes --directory resources/paper --iterations 0
```

模拟盘每天读取当日开盘前发布的名单。已持仓、工作委托和待对账提交继续保留；名单缺失或过期时，只管理现有敞口。多只同时触发时，先处理退出，再按「扣除双边费用、估算退出滑点和半边盘口价差的回归空间 ÷ 每股止损距离」降序处理新信号。已持仓或有工作买单的风险组占用一个组名额。风险预算仍为最多 2 笔及 1% 组合初始风险。排序估算可通过 `--fee-bps` 和 `--exit-slip-bps` 调整，默认分别为单边 2.5 bp 和 2 bp。排序位置和得分可在 `health.json` 核对。

### 固定 SPY、QQQ 基线

省略 `--universe-dir` 使用固定双 ETF 基线。切换时沿用已有账本目录，原股票池的持仓、工作委托和待对账提交会继续管理。只有 SPY 和 QQQ 可以开新仓。

```shell
poetry run python paper_app.py --mode check --directory resources/paper
poetry run python paper_app.py --mode paper --confirm-paper-account --directory resources/paper --iterations 0 --spy-filter
```

默认执行一次只读检查。确认 OAuth 授权对应长桥模拟账户后，用 `--mode paper --confirm-paper-account --iterations 0` 持续运行。长桥说明 OAuth 凭据决定实际访问的账户，SDK 的模拟开关无法校验账户类型。美股模拟订单仅在正盘交易。参考[账户环境说明](https://open.longbridge.com/docs/qa/general)和[模拟盘交易时段](https://open.longbridge.cn/docs/qa/trade)。

使用独立于其他策略的账户账本目录，重启时沿用原目录。两只 ETF 共享资金、两笔持仓上限和 1% 组合初始风险额度。每轮同步已知成交后重新检查券商持仓、可用现金及未知委托。共享账户可添加 `--peer-directory` 读取其他策略账本进行对账。使用 `--allow-external-positions` 时，账本之外的持仓记入 `external_positions`，对应标的禁止 VWAP 开新仓，其他标的按本地账本运行。本地持仓数量差异、未知委托、现金不足和查询故障仍会暂停开仓，已有持仓继续处理退出。

两种股票池模式下，模拟盘在提交买单前重新检查买一是否仍高于止损价，以及扣除费用、滑点和价差后的目标空间是否为正。5 分钟信号收盘后 90 秒内有效。盘口超过 30 秒未更新时向长桥刷新快照。分钟 CSV 不含盘口，无法复现这些执行过滤条件。

`preflight.json` 记录正盘状态、盘口和账户对账结果。`health.json` 的 `positions` 包含尚被卖单预留的持仓，`working_orders` 显示已成交和剩余股数，以及券商是否确认正在撤单。撤单终态确认之前保留委托，成交后按实际剩余股数处理。用 `recent_orders` 核对券商订单编号、终态、成交数量和累计均价，确认平仓后 `positions` 和 `working_orders` 已清空。止盈、止损卖单分别标记 `vwap_target`、`vwap_stop`，并保留触发时的买一价、冻结阈值和 `exit_id`。

模拟盘在分钟轮询时观察买一价并触发市价退出。进程停机、行情过期或无流动性均可能延迟退出；回放的分钟高低价触发也可能发生在两次轮询之间。比较时应同时查看信号价、入场委托、实际成交价、退出原因及剩余持仓。`generate_signal_series()` 仅用于核对开仓候选，收益比较使用本目录的分钟回放入口。

### 股票池组合回放

在本示例目录内，先取得长桥未复权正盘行情，再用共享资金回放。`--snapshot` 指定固定对照池，其 `size` 和 `sector_cap` 同时用于逐日重建。逐日池每个交易日只使用此前 20 个已结束交易日的数据；候选母池和行业分组取自运行时提供的 CSV，历史退市或成分变更需要独立的候选记录。

```shell
poetry run python universe_history.py --start 2026-09-06 --end 2026-12-04 --snapshot resources/universes/2026-12-07.json --directory resources/three-month-2026-12-04
poetry run python universe_backtest.py --directory resources/three-month-2026-12-04 --capital 20000 --fee-bps 2.5 --slip-bps 2
```

回放按下一分钟开盘价加滑点估算入场，按扣成本后的目标空间与止损距离排序。所有标的共享现金、两笔持仓上限、风险组名额和 1% 初始风险额度。退出使用分钟价格，跳空按开盘价处理，同分钟触及两侧时止损优先。历史盘口、限价单等待和部分成交没有逐笔数据，回放采用整笔成交假设。`coverage.csv` 记录缺线，`opening_range_adjustments.csv` 记录正盘首根 K 线的高低范围扩大。当源数据开盘价超出原高低范围时，原开盘、收盘和成交量保留。`summary.json`、`equity.csv`、`monthly.csv` 和 `trades.csv` 保存组合表现。使用样本期结束后的固定池做历史回放含有前视偏差，适合用作对照。

在仓库根目录执行离线测试：

```shell
poetry run python -m unittest tests.test_anchored_session_vwap tests.test_anchored_vwap_paper -v
```
