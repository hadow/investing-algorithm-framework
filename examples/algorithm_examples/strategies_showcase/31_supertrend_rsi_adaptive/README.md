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

按已结束交易日更新本地账户。下一次运行用相同配置、起点和已有历史，增加新的完整交易日并沿用输出目录。SQLite 事务串行化每个账户的写入，旧行情、成分、公司行为或参数被改写时停止同步。入口没有券商委托连接。模拟成交适配层可接收拒绝、撤销、部分成交与成交事件，当前只交付本地模拟及回放验证。
