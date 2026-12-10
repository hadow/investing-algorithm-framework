# 真实历史回测

以 Longbridge 正盘未复权行情交易。使用 XNYS 交易时段，每侧手续费 1 bp、默认滑点 5 bp，组合初始资金 100,000 USD。交易明细、费用、净值和股息记录来自实际行情驱动的模拟订单。买入持有按等初始分配，收到的股息留作现金。

| 实验 | 日期 | 标的及有效 K 线覆盖 | 原始输出 |
| --- | --- | --- | --- |
| ETF 日内 | 2026-09-08 至 2026-12-08 | SPY、QQQ 各 25,170 根 1m，100% | [数据审计](reports/intraday-etfs/data_quality_report.csv) · [消融结果](reports/intraday-etfs/ablation_results.csv) · [滚动验证](reports/intraday-etfs/walk_forward_results.csv) |
| ETF 小时长样本 | 2018-12-03 至 2026-12-08 | QQQ 14,047/14,047，SPY 14,040/14,047，99.95% | [数据审计](reports/long-hourly-etfs/data_quality_report.csv) · [消融结果](reports/long-hourly-etfs/ablation_results.csv) · [滚动验证](reports/long-hourly-etfs/walk_forward_results.csv) |
| 16 标的小时组合 | 2025-01-02 至 2026-12-08 | 各 3,383 根 60m，100% | [数据审计](reports/stock-portfolio/data_quality_report.csv) · [消融结果](reports/stock-portfolio/ablation_results.csv) · [滚动验证](reports/stock-portfolio/walk_forward_results.csv) |

长桥返回 2018-12-01 为最早可用分钟历史起点。在 2018-12-03 起跑长样本。SPY 的 2021-05-26 共缺七根小时 K 线，当天从长桥单独重查 1m、5m、60m 均返回零条。供应商在部分提前收盘日提供了超出正盘时段的小时记录，每个 ETF 各剔除 24 根。日内首轮用了其他策略筛选后的分钟缓存并发现明显缺失，补齐后重新执行，正式结论使用本表的三个数据集。

15 分钟信号的 4H 波段用 1m 聚合。13:30–16:00 短根禁用时，ETF 短样本的 F 没有成交。打开短根后成交 5 笔，净值收益 −0.21%，因此不能把两种聚合配置混用。独立的 60m 执行档提供 4H/1H 和 1D/1H 实验。

## 样本外口径

长样本使用 24 个月训练、4 个月验证、4 个月测试和 4 个月步长，输出 16 个锁定测试窗和一个最后的独立保留期。日内和 16 标的样本期较短，分别按缩小窗口运行两次滚动测试。验证用于锁定候选，随后连同它的参数独立记录。每个窗口使用当时已知的数据预热，在末日按预定的可执行开盘事件清仓。2 倍费滑用锁定配置原样重跑。

| 锁定样本 | 净收益 | Sharpe | Profit Factor | 最大回撤 | 平仓笔数 | 2 倍费滑单笔期望 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| ETF 日内拼接 | −0.53% | −5.10 | 0.14 | 0.55% | 14 | −$75.99 |
| ETF 小时长样本拼接 | −1.31% | −0.09 | 0.93 | 6.17% | 146 | −$30.29 |
| 16 标的小时拼接 | +1.23% | 0.28 | 1.06 | 11.62% | 109 | −$4.68 |

独立保留期的 ETF 日内回调模型净收益 +0.19%，仅 10 笔，2 倍费滑期望 −$1.10。ETF 小时保留期选中 C_atr，5 笔净收益 −0.91%，2 倍费滑期望 −$205.33。16 标的保留期选中 B，89 笔净收益 −13.61%，2 倍费滑期望 −$172.73。保留期结果单列，避免混入拼接时段。

## 明细与图表

- ETF 日内 C 的[订单](reports/intraday-etfs/C/orders.csv)、[成交](reports/intraday-etfs/C/fills.csv)、[交易](reports/intraday-etfs/C/trades.csv)、[净值](reports/intraday-etfs/C/equity_curve.csv)、[回撤](reports/intraday-etfs/C/drawdown_curve.csv)、[净值与回撤图](reports/intraday-etfs/C/equity_drawdown.png)和[参数热图](reports/intraday-etfs/parameter_heatmap.png)。
- ETF 长样本的[参数敏感性](reports/long-hourly-etfs/parameter_sensitivity.csv)、[成本和执行压力](reports/long-hourly-etfs/stress_results.csv)、[市场环境归因](reports/long-hourly-etfs/market_environment.csv)和[区块 Bootstrap](reports/long-hourly-etfs/block_bootstrap.json)。
- 16 标的 F 的[股票贡献](reports/stock-portfolio/F/by_symbol.csv)、[行业贡献](reports/stock-portfolio/F/by_sector.csv)、[市场状态贡献](reports/stock-portfolio/F/by_regime.csv)、[月度收益](reports/stock-portfolio/F/monthly_returns.csv)、[年度收益](reports/stock-portfolio/F/annual_returns.csv)和[交易盈亏分布图](reports/stock-portfolio/F/trade_distribution.png)。

## 公司行为与覆盖限制

已记录 SPY 和 QQQ 的分派、支付日期及 2025-12-05 生效的 XLK、XLE 2:1 拆股。其他标的的现金分派与财报时点档案未纳入。16 标的表现及基准只计入输入文件所列的公司行为。逐日重筛 H 只在预先选定的固定标的中更新，缺少覆盖历史的时点成分和退市档案。历史盘口样本缺失，价差模型使用开盘价代理。

分派资料来自 [SPY 分派历史](https://www.marilux.dev/en/data/SPY/dividends)和 [QQQ 分派历史](https://www.marilux.dev/en/data/QQQ/dividends)。拆股日期和比例按 [State Street 公告](https://investors.statestreet.com/investor-news-events/press-releases/news-details/2025/State-Street-Investment-Management-Announces-Share-Splits-for-Five-Select-Sector-SPDR-ETFs/default.aspx)。

## 验证

新策略与旧版 Supertrend 核心指标共 60 项测试通过。本地模拟账户用同一份真实行情重启，结果一致，共 53 笔平仓。更广的 Windows 回归有 189 项通过、5 项失败和 78 项出错。旧版选股及相关性测试报告缺少 `fcntl`，旧运行和 HTTP 集成测试也有失败。
