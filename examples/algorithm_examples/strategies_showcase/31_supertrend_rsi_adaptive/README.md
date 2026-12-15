# ST-RSI Adaptive Pullback

美股长仓研究示例，组合共享一个事件驱动账簿。策略覆盖 Supertrend 基线、RSI 确认、RSI 回调、多周期 D1/D2、市场状态过滤、双 Supertrend 和每日候选复筛。支持结构、ATR、Supertrend 初始止损，以及追踪、固定 R、部分止盈、Chandelier、因果 RSI 背离退出。

[策略设计](STRATEGY_DESIGN.md) · [实施清单](IMPLEMENTATION_PLAN.md) · [回测报告](BACKTEST_REPORT.md) · [研究结论](RESEARCH_CONCLUSIONS.md)

## 运行

在仓库根目录使用已安装 IAF 的虚拟环境。PowerShell 示例：

```powershell
$s = 'examples/algorithm_examples/strategies_showcase/31_supertrend_rsi_adaptive'
$cache = "$s/resources/etf-history"
$actions = "$s/research_inputs/corporate_actions.csv"
.\.venv\Scripts\python.exe -m pip install -r "$s/requirements.txt"
.\.venv\Scripts\python.exe -B "$s/backtest.py" --config "$s/configs/baseline.yaml" --bars "$cache/minutes-through-2026-12-08.parquet" --actions $actions --output "$s/reports/baseline"
.\.venv\Scripts\python.exe -B "$s/research.py" --config "$s/configs/research.yaml" --bars "$cache/minutes-through-2026-12-08.parquet" --actions $actions --output "$s/reports/intraday-etfs"
.\.venv\Scripts\python.exe -B "$s/research.py" --config "$s/configs/research_hourly.yaml" --bars "$cache/hourly.parquet" --actions $actions --output "$s/reports/long-hourly-etfs"
.\.venv\Scripts\python.exe -B "$s/research.py" --config "$s/configs/research_hourly.yaml" --bars "$s/resources/stocks-history/hourly.parquet" --symbols SPY QQQ IWM AAPL MSFT GOOGL AMZN META NVDA AMD TSLA PLTR XLK SMH XLF XLE --actions $actions --output "$s/reports/stock-portfolio"
.\.venv\Scripts\python.exe -B -m pytest -q tests/examples/test_supertrend_adaptive_pullback.py tests/examples/test_supertrend_rsi.py
```

报表保留输入 SHA-256、配置、信号与订单时间、实际模拟成交及成本、日频净值和回撤。历史行情缓存受仓库的 `resources/` 忽略规则保护。需要重建时指定仅有行情权限的 Longbridge OAuth 客户端与已有授权缓存。下载程序使用已有可用交易日，仅向行情接口请求缺失交易日。

```powershell
.\.venv\Scripts\python.exe -B "$s/download.py" --start 2026-09-08 --end 2026-12-08 --output "$cache/minutes-through-2026-12-08.parquet"
.\.venv\Scripts\python.exe -B "$s/download.py" --start 2018-12-03 --end 2026-12-08 --source-minutes 60 --output "$cache/hourly.parquet"
.\.venv\Scripts\python.exe -B "$s/download.py" --start 2025-01-02 --end 2026-12-08 --source-minutes 60 --symbols SPY.US QQQ.US IWM.US AAPL.US MSFT.US GOOGL.US AMZN.US META.US NVDA.US AMD.US TSLA.US PLTR.US XLK.US SMH.US XLF.US XLE.US --existing "$cache/hourly.parquet" --output "$s/resources/stocks-history/hourly.parquet"
```

行情 CSV/Parquet 字段为 `Symbol,Datetime,Open,High,Low,Close,Volume`，时间戳为 UTC 开盘标记，支持 `Symbol` 和 `Datetime` 索引。文件须与 `timeframes.execution` 一致。股票池支持 `--membership` JSON，键为成分已生效且开盘前可获得的日期，值为标的列表。用 `--actions` 提供未复权行情的公司行为 CSV，字段为 `symbol,ex_date,split_ratio,cash_dividend,cash_in_lieu_price,pay_date`。输入须使用当时可得的公司行为和成分记录。

## 本地模拟账户

```powershell
.\.venv\Scripts\python.exe -B "$s/paper.py" --config "$s/configs/paper.yaml" --bars "$cache/minutes-through-2026-12-08.parquet" --actions $actions --end 2026-12-08 --output "$s/resources/paper-verified"
```

按已结束交易日更新本地账户。下一次运行用相同配置、起点和已有历史，增加新的完整交易日并沿用输出目录。SQLite 事务串行化每个账户的写入，旧行情、成分、公司行为或参数被改写时停止同步。模拟成交适配层可接收拒绝、撤销、部分成交与成交事件。

## 港股长桥模拟盘

港股入口为 `hk_paper.py`，配置为 `configs/hk_paper.yaml`。默认从每日筛出的 watch 池取开仓标的。30 分钟定趋势，5 分钟确认回调，使用新鲜盘口下单。每手股数和币种从长桥静态资料读取。正盘执行分早市 09:30–12:00 和午市 13:00–16:00，半日市以 12:00 连续交易结束计算。午休、盘前及收市竞价均不生成开仓单。收市前 30 分钟停开新仓，前 15 分钟开始平仓。交易时段参考 [港交所连续交易时段](https://www.hkex.com.hk/Global/Exchange/FAQ/Securities-Market/Trading/Securities-Market-Operations?sc_lang=en)。

初始试运行使用 100,000 HKD 的组合预算，单笔计划风险 0.25%，组合总计划风险 0.5%，最多同时持有两只。行情反转和涨跌触及保护均走账户对账和委托生命周期。程序保存提交意图、券商单号、累计成交与止损状态，重启按券商状态恢复。无标记的外部仓位不会被当成策略仓位。

使用一个本机已授权的长桥模拟盘 OAuth 客户端。命令读取本地 `.env` 中的 `LONGBRIDGE_OAUTH_CLIENT_ID`。预检和每次下单、撤单均以券商持仓接口返回的 `lb_papertrading` 为写入条件，开发者文档说明 OAuth 下的模拟盘开关本身无法完成账户隔离。[长桥模拟账户说明](https://open.longbridge.com/docs/qa/general) · [长桥账户渠道和客户端说明](https://open.longbridge.com/docs/cli/release-notes)

```powershell
$s = 'examples/algorithm_examples/strategies_showcase/31_supertrend_rsi_adaptive'
$oauth = '本地模拟盘 OAuth 配置文件路径'
.\.venv\Scripts\python.exe -B "$s/hk_paper.py" --mode check --env $oauth
.\.venv\Scripts\python.exe -B "$s/hk_paper.py" --mode paper --env $oauth --iterations 0
```

`resources/hk-paper/health.json` 记录运行时状态，`journal.json` 记录本策略委托。创建同目录的 `pause_entries` 可以暂停新开仓，已有仓位继续管理。账户和挂单归零后，创建 `stop_runner` 可停止循环。用相同的目录与 OAuth 客户端继续运行可保留委托记录。运行目录、历史下载及本机授权文件均使用仓库忽略的 `resources/`。

`hk_history.py` 可下载港股正盘历史和每手股数的 JSON。将结果交给 `backtest.py` 的 `--bars` 和 `--lots`，5 分钟数据加 `--source-minutes 5`。历史回放和实际券商委托使用不同入口。

### 每日 watch 股票池

`configs/watch/hk.yaml` 默认从长桥港股证券全名单获取候选。按券商证券板块、交易所、币种及每手股数保留港币股票和 ETF，配置中的名单用于补充行业标签。模拟进程在每个港股交易日香港时间 08:45 后尝试生成一次当日快照。盘中启动时若缺少有效的当日快照，会先异步补筛。价格和一手资金按前一交易日收盘价预筛。技术指标及流动性取自长桥近期日线，并截至前一 HKEX 交易日。[长桥港股证券名单接口](https://open.longbridge.com/docs/cli/market-data/security-list) · [长桥近期 K 线接口](https://open.longbridge.com/docs/quote/pull/candlestick)

默认要求最近 60 个交易日数据齐备、收盘高于 EMA50、20 日平均成交额至少 4,000 万港元、14 日 ATR 占收盘价 1.2%–8%，以及 20 日收益不低于 2800.HK。以相对强弱、ER、五日动量和成交额的百分位分排序，权重分别为 40%、30%、20% 和 10%。相对强弱进前半，合计最多 100 只。已分类标的在同一行业最多三只，未分类标的沿用组合风控中的统一限额。实际开仓继续按实时盘口、信号止损和组合余额重新计算可买手数。

快照保存为 `resources/hk-paper/watch/YYYY-MM-DD.json`，含市场名单、日线覆盖和排名。遇到长桥历史 K 线配额错误 `301607` 时，受影响的标的和基准可从 yfinance 补日线。Yahoo 备源用收盘价乘成交量估算港币成交额，快照用 `history_source` 和 `turnover_source` 标记来源。日线请求失败时快照记为 `partial`，错误按标的记录。在 `progress.json` 可查看筛选进度。[长桥历史 K 线配额](https://open.longbridge.com/zh-CN/docs/quote/pull/history-candlestick)

交易预热遇到同一配额错误时，用 yfinance 补最多 500 根已完成的港股正盘 5 分钟 K 线，再接续长桥 K 线订阅。最新信号 K 线、盘口及执行均由长桥提供。使用 yfinance 预热的标的列在 `health.json` 的 `yfinance_warmup_symbols` 中。安装本示例的 `requirements.txt` 可获得 yfinance。[yfinance 历史行情说明](https://ranaroussi.github.io/yfinance/reference/yfinance.price_history.html)

资金及持仓管理使用当日 watch 与账本中的受管仓位或订单。批量行情加载在后台进行，持仓优先。标的出池后撤掉剩余买单，原有仓位继续接受止损和平仓管理。等候刷新或快照过期时，新开仓池为空。传入 `--symbols` 可以手动切换至指定名单。

```powershell
.\.venv\Scripts\python.exe -B "$s/hk_screener.py" --env $oauth
```

手动命令可预先生成或查看当日策略快照。同一日期与规则的有效快照可重复读取。该股票池供本地策略读取。
