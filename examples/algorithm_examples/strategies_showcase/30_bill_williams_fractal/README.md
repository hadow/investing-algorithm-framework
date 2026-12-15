# Bill Williams 五维分形突破

策略在确认分形后挂突破单，同向新分形允许分批加仓。保护线取反向分形，缺少有效分形时以 Wilder ATR 回退。五个维度达到反向阈值后发出全平指令。默认参数来自 Pine 策略版，包括左右各 2 根、1 tick 突破缓冲、13 周期平衡线右移 8 根、最多 6 个单位，以及关闭固定止盈和反手。 [上游 Pine 策略](https://github.com/mabdullahns007/BILL-WILLIAMS-FRACTAL-THEORY-INDICATOR/blob/main/bw-fractal-theory-strategy.pine)

## 模块与策略模式

`profitunity/` 按指标、市场状态、信号、风险和股票池组织。`strategy.py` 接收已收盘的 OHLC 数据，`signals/aggregator.py` 统一决定入场和加仓来源，`risk/trailing_stop.py` 更新持仓保护线。`execution.py` 负责离线盘中撮合，长桥运行入口使用相同的信号和风控模块。

| 模式 | 行为 |
| --- | --- |
| `pine`（默认） | 复用既有 Pine 口径、股票池和模拟账本。按同向未突破分形入场和加仓，用反向分形、ATR 和五维全平管理退出。 |
| `profitunity` | 三线 Alligator 判定方向。首仓等顺势分形突破，持仓后由 Saucer + 平衡线回调或 Zone 提供加仓，并增加 Zone 保护线。 |

扩展模式 Alligator 使用 Jaw 13/8、Teeth 8/5、Lips 5/3，并检查三线顺序及 Jaw 与 Lips 的距离。默认最小距离为 `0.10 × ATR`，用 `alligator_min_spread_atr` 调整。突破位须在 Teeth 的顺势一侧。Saucer 使用零轴同侧的连续柱形态，默认要求最近 3 根已结束 K 线触碰平衡线且当前收盘回到顺势一侧，可用 `balance_pullback_bars` 调整。 [Alligator 定义](https://www.metatrader5.com/en/terminal/help/indicators/bw_indicators/alligator) · [AO Saucer 定义](https://www.tradingview.com/support/solutions/43000501826-awesome-oscillator-ao/)

Zone 根据 AO、AC 相邻柱的变化产生颜色及连色计数。顺势同色第 2 至 4 根且收盘延续方向时允许 Zone 加仓。第 5 根起停止 Zone 加仓，用该根极值外侧 1 tick 作为保护候选，后续同色 K 线可以继续收紧。同根同时满足两种加仓时优先 Saucer。两种加仓都在信号棒极值外挂 STOP，最早下一根成交。这个成交约定沿用项目对 Pine 突破单的时序。 [Zone 规则参考](https://www.mql5.com/en/articles/2049)

单标的、批量回放、选股和模拟账户都支持 `--profile profitunity`，也可以在参数 JSON 中指定 `profile`。扩展模式的选股和组合账本默认使用 `resources/universe-profitunity` 与 `resources/paper/portfolio-profitunity`，按同一模式启动两端。回放的 `reason` 及 `signal_bar` 可核对 Saucer、Zone 加仓和 Zone 止损。

## 美股小时趋势参数

[`configs/hourly_trend.json`](./configs/hourly_trend.json) 是可选的多头配置。开仓和加仓都要求最新收盘价高于 70 根已完成 K 线前的收盘价，最多持有 3 个单位。初始止损沿用反向分形和 ATR 回退。此后的每根小时线收盘时，取原保护价与 `收盘价 − 8 × ATR(14)` 向下取整至报价单位后的较高值，下一根起生效。关闭五维反向全平，让趋势有更长的延续时间。将 `momentum_lookback` 设为 0 可关闭价格动量过滤，省略 `close_trail_atr` 可恢复分形跟踪。

以下比较使用固定股票集合，每只股票独立从 10 万美元空仓开始，按窗口前收盘价确定每单位 1 万美元对应的股数。每股每边佣金 0.005 美元，滑点 1 tick。净收益按各账户初始等权计算，最大回撤用同步加总的逐小时净值计算。各窗口独立结算，期末按收盘价估值。动态选股和 4 个仓位共享资金的组合需要单独验证。

| 样本和窗口 | 基线净收益 | 趋势净收益 | 基线最大回撤 | 趋势最大回撤 | 平仓次数（基线 → 趋势） |
| --- | ---: | ---: | ---: | ---: | ---: |
| 调参 24 只，2025-02-03 至 12-05 | 1.45% | 3.15% | 1.89% | 1.94% | 668 → 229 |
| 调参 24 只，2026-02-03 至 12-04 | -0.33% | 1.04% | 3.70% | 1.53% | 651 → 209 |
| 另选 22 只，2025-02-03 至 07-02 | 1.45% | 0.46% | 1.81% | 1.75% | 301 → 94 |
| 另选 22 只，2025-08-04 至 11-26 | 0.77% | 1.21% | 1.03% | 0.82% | 210 → 63 |
| 另选 22 只，2026-03-02 至 07-09 | 1.60% | 1.00% | 0.80% | 0.88% | 253 → 71 |
| 另选 22 只，2026-08-17 至 12-04 | -0.37% | -0.07% | 1.09% | 1.40% | 194 → 65 |

原 24 只股票的两个年份都参与过选参。2026 年佣金与滑点翻倍后，基线和趋势配置分别返回 -0.44% 和 1.01%。去掉当期收益最高的 AMD 后，常规成本下两者分别为 -1.48% 和 0.13%。同期这 24 只股票全额买入持有的平均涨幅为 10.10%，资金占用与分批入场策略不同。

另选组使用 yfinance 小时线，固定参数后按标的检验。剔除 2026-06-09 缺少小时线的 CSCO、CRM，保留 AMGN、AXP、BA、DIS、GE、HON、IBM、INTC、JNJ、KO、MCD、MMM、MRK、NKE、PEP、PG、RTX、TMO、TRV、TXN、VZ 和 WFC。为避开行情缺档和半日市缺失尾根，分段预热至少 100 根后独立回放。四段中两段提高净收益，跨股票的收益优势尚不稳定。

使用本地研究行情复现 2026 年调参组。基线运行时去掉 `--settings` 并指定另一个输出目录。

```powershell
$example = 'examples/algorithm_examples/strategies_showcase/30_bill_williams_fractal'
$data = 'examples/algorithm_examples/strategies_showcase/29_apex_signal_matrix_pro/resources'
python "$example/universe_backtest.py" --side long --settings "$example/configs/hourly_trend.json" `
  --bars "$data/backtest-2026/input/hourly.parquet" "$data/frequency-round2/holdout-input/hourly.parquet" `
  --start 2026-02-03T14:30:00Z --end 2026-12-04T20:30:00Z --warmup-bars 100 `
  --capital 100000 --unit-notional 10000 --commission 0.005 --slip-ticks 1 `
  --output "$example/resources/hourly-trend-review/2026-trend"
```

选股和模拟组合预检使用同一配置，并为新参数指定独立目录。

```powershell
$trend = "$example/configs/hourly_trend.json"
$pool = "$example/resources/universe-hourly-trend"
python "$example/screener.py" --settings $trend --directory $pool
python "$example/portfolio_app.py" --mode check --settings $trend --pool-directory $pool `
  --directory "$example/resources/paper/portfolio-hourly-trend"
```

## 本地回放

从仓库根目录运行。输入为单标的 CSV 或 Parquet，包含 `Datetime,Open,High,Low,Close`，时间对应 K 线开盘。未标注时区的数据需要明确传入 `--input-timezone`。`--tick-size` 使用交易标的的最小报价单位。以下命令使用仓库自带的离线测试行情。

```powershell
$example = 'examples/algorithm_examples/strategies_showcase/30_bill_williams_fractal'
python "$example/backtest.py" --bars tests/resources/data/OHLCV_SOL-EUR_BITVAVO_1d.csv --input-timezone UTC --tick-size 0.001 --fills fills.csv --trace trace.csv
```

`--start` 和 `--end` 接受带时区的 ISO 8601 时间。起点前的行情参与指标预热，回放末尾仍持有的仓位按最后收盘价估值。`--commission` 为每股或每份每边的现金费用，`--slip-ticks` 为市价单和条件市价单的方向性滑点。`--settings` 接收 `strategy.Settings` 的 JSON 字段，例如 `{"allow_shorts": false, "max_units": 3}`。

确认行和中心行在 `trace.csv` 中分别记录。`resting_buy` 与 `resting_sell` 是当前 K 线入场前已知的分形结构位，`pending_buy` 与 `pending_sell` 是本次收盘后按过滤和持仓决定的下一根真实候选挂单。回放优先撮合开盘跳空，再按 TradingView 默认的 OHLC 路径近似盘中先后，开盘距高低点等距时采用先低后高。反手关闭时，同根两侧触发只保留先成交的方向。收盘触发市价全平时，本地取消未成交挂单并在下一根开盘执行。回放以全额名义敞口限制新仓，未模拟券商强平和分笔成交。 [TradingView 历史撮合规则](https://www.tradingview.com/pine-script-docs/concepts/strategies/#broker-emulator)

## 批量评估候选标的

`universe_backtest.py` 读取一个或多个带 `Symbol,Datetime,Open,High,Low,Close` 的 CSV 或 Parquet。可直接选择 `--symbols`，也可传入有 `symbol` 列的 `--candidates` CSV。候选文件可额外指定各标的 `tick_size`。省略候选参数时使用行情里全部标的。比较同一报价币种、周期和交易时段的数据。

```powershell
python "$example/universe_backtest.py" --bars path/to/hourly.parquet `
  --symbols AAPL.US MSFT.US NVDA.US --side long `
  --start 2025-02-03T14:30:00Z --end 2025-12-05T20:30:00Z `
  --capital 100000 --unit-notional 10000 --commission 0.005 --slip-ticks 1 `
  --output "$example/resources/universe-sample"
```

每只标的独立使用相同初始资金，收益按各自期末权益计算。默认沿用固定每单位数量。启用 `--unit-notional` 时，用研究窗口前最后一根收盘价换算每个标的的固定单位数量，允许小数股。省略日期时采用满足预热的共同覆盖区间。显式日期范围内，缺行情、预热不足和缺少共同时间轴 K 线的候选会写出排除原因。只在实际覆盖的共同交易时点估值，不向前填充缺失 OHLC。窗口末尾仍持有的仓位按末根收盘价估值，不虚构平仓单。

`summary.csv` 按净收益率排名，同收益先比较最大回撤，并列出已实现和未实现盈亏、交易次数、回撤、胜率、盈亏比和满仓买持基准。买持按窗口首根开盘买入、末根收盘估值，费用为零。`fills.csv` 和 `equity.csv` 保留逐笔成交及逐根权益。`run.json` 记录输入、参数和有效比较窗口。若有候选被排除，仍写出报告并返回退出码 `2`。

## 长桥模拟账户

安装工程的 `longbridge` 和 `yahoo` 可选依赖后，配置环境变量 `LONGBRIDGE_OAUTH_CLIENT_ID`，或放在本目录未纳入版本控制的 `.env` 中。首次运行时按 SDK 提示在浏览器授权**模拟账户**。模拟模式由 SDK 显式启用。 [长桥 Python SDK 模拟账户说明](https://github.com/longbridge/openapi/blob/main/python/README.md#paper-trading)

长桥历史 K 线返回配额错误 `301607` 时，选股和模拟运行共用 yfinance 历史备源。选股日志记录 `yfinance_history`，日线成交额以收盘价乘成交量估算，并在通过名单中标记 `turnover_source`。模拟交易使用 yfinance 补指标预热，最新信号 K 线和交易行情由长桥提供。[长桥历史 K 线配额](https://open.longbridge.com/zh-CN/docs/quote/pull/history-candlestick)

构建分形突破候选池时，如果长桥小时 K 线的开盘价或收盘价超出该根 K 线的高低价范围，选股会通过 yfinance 重取该标的的完整小时窗口，再按相同的交易日历、收盘截止时间和分形条件重新评估。若 Yahoo 小时线缺少半日市最后半小时，两根 15 分钟 K 线齐全时会合成尾根。成功读取的备源窗口会记入 `yfinance_history`。备源请求或行情校验失败时，`data_errors` 会保留长桥校验错误和 yfinance 失败原因。包含原始 OHLC 错误的当日旧快照会在下次选股时触发重建。

```powershell
python "$example/paper_app.py" --mode check --symbol SPY.US --time-frame 1h --tick-size 0.01
python "$example/paper_app.py" --mode paper --symbol SPY.US --time-frame 1h --tick-size 0.01
```

`check` 只读检查账户、现金、行情及本机订单账本。`paper` 会根据策略发出模拟委托。`--iterations 1` 运行一轮，默认持续运行。运行目录默认按标的和周期隔离，资金和参数与账本绑定。其他标的的持仓留在原账户策略中。当前标的存在账本外持仓或账户出现未知有效委托时会阻止新开仓。同一个模拟账户上其他策略的账本可用 `--peer-directory` 传入对账。预检与运行状态写到该目录中的 `preflight.json` 和 `health.json`。

模拟入口支持美股多头整股，卖出用于减仓或退出。突破入场和保护退出使用长桥 MIT 条件市价单，五维全平通过市价单执行。触发方向取决于委托时触发价与最新成交价的关系。程序核查报价后再提交，又在撤单进入终态后才换单。首次挂单或换单前已经发生的突破会跳过。当前持仓在保护价已经被穿越时走市价退出。整股以外的数量、卖空、反手和固定 R 倍数止盈可在离线回放中研究。 [长桥 MIT 触发方向](https://longbridge.com/hk/en/support/topics/us-trade/order-types-us#4-buy-if-touched)

### 每日选股与多标的模拟

`screener.py` 默认读取 iShares 发布的 IVV 和 IJH 持仓，覆盖标普大盘与中盘股票。按上一完整常规时段的长桥成交额分别排序，缺少该时段成交额的股票用对应基金的持仓市值补齐排序。默认只对 90 只拉取历史 K 线，给中盘保留约三分之一名额，可用 `--base-size` 调整。行业分组取发行人行业字段，同一组默认最多入池 1 只。扩大历史扫描范围前可核对账户的月度历史行情配额。 [IVV 持仓来源](https://www.ishares.com/us/products/239726/ishares-core-sp-500-etf#holdings) · [IJH 持仓来源](https://www.ishares.com/us/products/239763/ishares-core-s-p-mid-cap-etf#holdings) · [历史行情配额](https://open.longbridge.com/docs/quote/pull/history-candlestick#permission-description)

`--candidates` 可传入固定 CSV 复核，文件需要 `symbol` 列，可用 `group` 指定行业或风险组。`--symbols` 可以直接指定标的，与 `--candidates` 一起使用时则限制该 CSV 的扫描范围。分形和近 20 日流动性只使用目标交易日前已完成的行情。报告的 `candidate_source` 记录候选来源、过滤前后数量和成交额覆盖情况。

候选默认要求股价至少 10 美元、最近 20 个交易日日均成交额至少 2,500 万美元、分形买入触发价距收盘不超过 1.5 ATR、触发价距保护价不超过 4 ATR。通过者先按多头五维计数排序，再比较触发距离、保护距离和流动性。默认前 4 只、同组最多 1 只。缺失小时线、半日市时间轴不匹配及 OHLC 异常会记入扫描报告。既有批量回测结果可供研究候选范围，盘前排名使用当前可获得的结构和流动性数据。

在仓库根目录，先在一个 PowerShell 终端生成名单。加 `--watch` 后进程会在下一美股交易日到来时刷新。收市后留两分钟给最后一根小时线确认。

```powershell
$example = 'examples/algorithm_examples/strategies_showcase/30_bill_williams_fractal'
.\.venv\Scripts\python.exe "$example/screener.py" --watch
```

扩大范围时可运行 `screener.py --base-size 150`，让最多 150 只进入分形扫描。最终入池数量仍由 `--size` 单独控制。

另开终端做只读预检。在 `ready: true` 后，可显式运行一轮模拟，或移除 `--iterations 1` 持续运行。

```powershell
$example = 'examples/algorithm_examples/strategies_showcase/30_bill_williams_fractal'
.\.venv\Scripts\python.exe "$example/portfolio_app.py" --mode check
.\.venv\Scripts\python.exe "$example/portfolio_app.py" --mode paper --iterations 1
```

选股与运行需要相同的 `--settings` 和 `--tick-size`。名单保存在 `resources/universe/<美东目标日>.json`，另一个目录可用选股端的 `--directory` 和运行端的 `--pool-directory` 配对。组合账本使用独立的 `resources/paper/portfolio`，其中 `preflight.json` 记录预检，`health.json` 记录运行状态。账户有其他策略账本时，用 `--peer-directory` 将资金、持仓与订单纳入对账。当前名单中已有账本外持仓的标的单独禁开仓。

组合按分钟维护已挂订单和风险，分形入场仍只读取已完成的 1 小时 K 线。名单缺失、过期或标的掉池时，会停止相应新买单并申请撤掉未成交买单。有持仓或有效委托的标的继续管理，卖出保护条件单跨日保留。组合模式的突破买单仅当日有效。

组合的新买单默认自动计算整股。默认资金为 10,000 美元，持仓和待成交买单合计最多占用 4 个标的名额，组合初始止损风险预算为资金的 2%。每个标的分配 2,500 美元，每单最多动用其中的 40%（1,000 美元），给后续加仓留额度。下单取以下四个上限中的最小值并向下取整，结果不足 1 股就跳过。

- 扣除买单预留后的可用美元余额 ÷ 买入触发价
- 每单资金额度 ÷ 买入触发价
- 单标的剩余额度 ÷ 买入触发价，已有股数按这次触发价估值
- 组合剩余止损风险额度 ÷ 每股止损距离，持仓与未成交买单均计入已用额度

`--unit-fraction` 可调整每单占单标的额度的比例。`--sizing fixed` 使用 `qty_per_unit`，并继续检查实际现金与组合风险。每张已成交的买单计作一个加仓单位，分批成交只计一次。仍符合信号的有效买单保留提交时的股数。`preflight.json` 和 `health.json` 的 `entry_sizing` 记录当前计算方式。条件单以触发价估算金额和风险，跳空成交可能超出估算。
