# ASM Pro 美股策略实施进度

更新于 2026-12-22。阶段 09 已完成。原阶段验收缺口见[中文验收报告](docs/ACCEPTANCE_REPORT.md)。

## 2026-12-22 策略目录整理

- 53 个实现模块按职责迁入 `data/`、`strategy/`、`engine/`、`broker/` 和 `studies/`。研究按历史、入场、排名、分差、仓位划分。16 份报告集中到 `docs/`，更新 [代码导航](README.md#代码目录与阅读顺序)、[研究索引](studies/README.md) 和教学页面的代码位置。下方历史记录中的旧文件名反映各阶段当时的目录。
- 根目录的 Python 文件从 60 个减少至 14 个，其中 7 个为旧命令的转发入口。保留 `cli.py`、`doctor.py`、原有券商脚本和研究命令。新的内部模块路径见导航，直接导入旧实现的外部 Python 脚本需要同步更新。港股和现有测试仅调整导入。保留既有采集进程引用的 `timing_study._run_chunk`、行情对象及配置类路径。
- 行情缓存、模拟账本、配置、股票池和运行数据位置未变。阶段 08 研究清单使用相对路径记录多层源码，避免同名文件覆盖。预登记方案移动前后的 SHA-256 一致。没有改变策略参数、买卖条件或资金规则，未启动交易或向券商提交委托。
- 项目虚拟环境运行 `-m pytest -q -p no:cacheprovider`，美股和港股 ASM 及长桥相关回归 515 项、158 个子测试通过。另运行 `tests/test_asm_pro_us_layout.py` 新增 9 项通过，合计 524 项、0 失败，2 类既有依赖弃用警告。复跑 `cli.py volatility-study`，12 月 21 日样本外 JSON 的 SHA-256 与迁移前一致。旧入口 `-m examples.algorithm_examples.strategies_showcase.32_asm_pro_us.timing_study --day 2026-12-21 --workers 4` 成功完成 25 批次重建，15 分钟候选 131 次。已检查两项后台进程心跳和 156 个本地文档链接。后续继续核对 22–23 日真实归档，未提前判定样本外结果。

## 2026-12-22 美股波动率仓位样本外复核（完成 1/3）

- 运行 `Invoke-AsmPro volatility-study` 对应的 Python CLI。12 月 21 日完整 150 只股票池、25/25 个决策批次、131 次候选均有决策后卖一。重跑生成的 `holdout_2026-12-21_2026-12-21.json` 与后台原报告 SHA-256 一致。四档滑点、两组账户的 155 笔回放买入均晚于决策发布，峰值计划风险未超过 1,500 美元。
- 不追加滑点时，基线与波动率组扣费后权益分别增加 420.25 和 371.49 美元，波动率组落后 48.76 美元。完整平仓周期净收益分别为 +101.25 和 −18.86 美元，按未舍入值计算差额为 −120.10 美元。双方各余 12 只持仓，最大回撤分别为 0.768% 和 0.755%。持仓行情分别缺失 84 和 90 个标的分钟，卖出仍采用分钟代理，隔夜退出有待后续记录。
- 20 个共同建仓的股数变化贡献 −68.00 美元。PANW 提前约 15 分钟入场，买入 3 股对比基线 15 股，少赚 93.61 美元。MRVL、ORCL 合计占正贡献 61.31%。每边追加 2、5、10 基点滑点后权益差依次为 +137.85、+60.27、−104.25 美元。四档已平仓净收益差和扣除各档前两只正贡献股票后的权益差均为负。
- 使用项目虚拟环境执行 `-m pytest -q -p no:cacheprovider tests/test_asm_pro_us_volatility.py tests/test_asm_pro_us_sizing.py tests/test_asm_pro_us_spread_cycle.py tests/test_asm_pro_us_opportunity.py tests/test_asm_pro_us_entry_quotes.py tests/test_asm_pro_us_allocation.py --tb=short`，65 项通过、0 失败、2 类既有依赖弃用警告。只读采集和复核进程仍在等待 22、23 日归档。完整窗口的 `positive_excess` 仍为空，未触发改造。本次仅更新本记录，未改正式代码或配置，未下单。

## 2026-12-21 美股波动率仓位样本外验证（等待新增交易日）

- 新增 `volatility_study.py`、`volatility_watch.py`、`tests/test_asm_pro_us_volatility.py`。更新 `cli.py`、`spread_cycle_report.py`、`sizing_study.py`、`README.md`、[仓位研究报告](docs/SIZING_STUDY.md#波动率仓位样本外复核)和本记录。复用已核验的账户、分差信号和事件流，冻结正式配置、波动率公式及 12 月 21–23 日窗口，分别计算每边 0、2、5、10 基点的逐日权益差、平仓差、回撤和正贡献集中度。
- 实际执行 `cli.py volatility-study --calibration`。17–18 日旧样本四档权益差分别为 +221.53、+100.04、−54.02 和 +234.50 美元，0 和 5 基点逐笔买入及权益、平仓净收益与上轮一致。旧样本未计入样本外。
- 实际执行 `cli.py volatility-study`，开盘前进度 0/3。已启动本机 `cli.py volatility-study --watch` 并核实状态为 `waiting_close`，交易写入关闭。依赖 ASM 正式决策和已有只读盘口采集，暂未观察到 21 日盘前快照。此次没有启动交易进程或修改正式配置。等待三个新增交易日的连续归档，完整窗口相对净收益为正后再进行正式仓位改造。尚未验证新增样本盈亏、未来归档完整性和跨日后台运行。
- 使用项目虚拟环境运行 `-m pytest -q -p no:cacheprovider`，含新增 8 项的美股 ASM 和长桥回归合计 485 项、158 个子测试通过，0 失败，2 类既有依赖弃用警告。

## 2026-12-21 美股分差质量与动态仓位归因

- 代码完成，离线验收通过。新增 `sizing_study.py`、`sizing_attribution.py`、`tests/test_asm_pro_us_sizing.py` 和[动态仓位报告](docs/SIZING_STUDY.md)。更新 `entry_execution.py`、`spread_study.py`、`spread_cycle_report.py`、`README.md`、`OPPORTUNITY.md` 及本记录。复用现有分差段、批次时钟、报价复核和账本。正式配置及交易入口不变，未连接券商或发出委托。
- 实际执行报告中的三条 `Invoke-AsmPro spread-study --sizing` 对应的 Python CLI，覆盖 12 月 15–16 日分钟代理、17–18 日分钟代理与决策后卖一。每段 7 组及每边额外 5 基点压力对照。共 42 组、1,370 次预留和 1,100 条买入。独立逐笔核对发布时间、组合预算、权益与已平仓归因。买入均晚于发布，峰值计划风险 1,499.99894 美元。两组既有对照的买入时刻、标的、报价、股数及盈亏均复现上阶段结果。
- 17–18 日卖一回放中，分差质量加权比统一缩仓少 84.53 美元。按相对波动率减仓较基线增加权益 221.53 美元，已平仓改善 48.00 美元，压力下权益反落后 54.02 美元。常规差额扣除 ROST 和 IBM 的贡献后为 −37.92 美元。保留正式动态仓位及综合排名。
- 项目虚拟环境执行 `-m pytest -q -p no:cacheprovider tests/test_asm_pro_us_sizing.py --tb=short`，新增 8 项通过。含新增项的美股 ASM、长桥相关回归 477 项和 158 个子测试通过，0 失败，2 类既有依赖弃用警告。现有行情仅验证到历史决策后卖一，卖出为分钟估算，16 日尾盘断流、持仓分钟缺失、隔夜最终退出及独立样本仍待验证。下一步冻结本轮方案，在新增完整交易日做样本外复核。

## 2026-12-21 美股机会时效性与预算恢复复核

- 新增 `opportunity.py`、`tests/test_asm_pro_us_opportunity.py` 和[研究报告](docs/OPPORTUNITY.md)。更新 `spread_study.py`、`timing_study.py`、`spread_report.py`、`spread_cycle_report.py`、`SPREAD_LIFECYCLE.md` 和 `README.md`。按同段首次技术候选冻结时间、收盘价、ATR、分差及净 RR，各组按自己的现金与在险记录逐批复核。沿用原始候选与账户撮合，未修改正式交易配置，未启动交易或向券商发送委托。
- 运行 `Invoke-AsmPro spread-study --opportunity`，12 月 15–16 日分钟代理及 17–18 日分钟代理、决策后卖一三段对照。每段 6 组排名及每边 5 基点压力组。正式组与上一阶段入场数及权益一致。36 组共 913 条买入均晚于对应发布时刻，逐批换序未增删可尝试候选，峰值计划风险不超过 1,500 美元。
- 17–18 日卖一基准组 16 次复核、11 次预留前可买、5 笔预算恢复后买入。仅预算恢复时按 ATR 正偏离从小到大排序，相比基准净值多 101.32 美元，已平仓净收益少 126.22 美元，压力组净值变化从 +1141.58 降至 +978.03 美元。33 个共同买入段中仅 5 个时点改变，2 个价格更低。去掉最有利的 AZO 后，剩余 4 个平均仅便宜 0.43 基点。正式排名保持不变。
- 项目虚拟环境执行 `-m pytest -q -p no:cacheprovider`，新增 15 项单测及美股 ASM、长桥相关回归合计 469 项、158 个子测试通过，0 失败，2 类既有依赖弃用警告。仍缺新日期独立样本、缺失分钟内的保护和隔夜平仓验证。下一步按相同股数与动态股数分别核算择时和资金配置的贡献。

## 2026-12-21 美股分差生命周期与资金约束

- 新增 `spread_cycle.py`、`spread_cycle_report.py`、`tests/test_asm_pro_us_spread_cycle.py` 与[分差生命周期报告](docs/SPREAD_LIFECYCLE.md)。调整研究入口 `spread_study.py`、`spread_report.py` 和 `rank_study.py`，更新 `README.md`、`SPREAD_DESIGN.md`。正式交易配置、资金限制和原始信号均未改变，未启动券商交易或下撤单。
- 实际运行 `Invoke-AsmPro spread-study --lifecycle`。12 月 15–16 日分钟代理、17–18 日分钟代理和决策后卖一共三段对照，各含正式排名、加速度、多头增量、空头减弱量、持续时间及单边额外 5 基点压力组。16 日尾盘中断，分段独立起算。按连续评分计算分差阶段，缺前值不标记启动，首次候选缺失结果不以后续候选替代。
- 17–18 日共 174 个候选时点、62 个分差段，39 对第二次卖一平均贵 8.11 基点。卖一基准组 36 笔入场中，29 笔发生在首次候选。余下 7 笔中有 1 笔同段重入，5 笔首次受可用现金或总在险预算约束，后来买入时的卖一平均贵 22.61 基点。新排名期末净值均提高，但已平仓净收益下降，最大回撤上升。保留原排名。
- 最终美股 ASM 和长桥回归 `-m pytest -q -p no:cacheprovider` 通过 454 项及 158 个子测试，0 失败，2 类既有依赖弃用警告。独立核对三段基准与上一轮权益和入场数一致，30 组共 766 条买入均晚于实际发布时刻，峰值计划风险未超过 1,500 美元。
- 未取得新交易日的独立验证，卖一基准组缺 87 个持仓标的分钟，不能据此断言长期收益提升。下一步验证资金释放时的同段候选是否仍具备入场优势，不放宽风险预算。

## 2026-12-21 美股多空分差归因与入场对照

- 暂停港股适配。新增 `spread_factors.py`、`spread_study.py`、`spread_report.py` 和 `tests/test_asm_pro_us_spread_study.py`，更新 `timing_study.py`、`cli.py`、`README.md` 和[分差研究记录](docs/SPREAD_DESIGN.md)。仅研究入口使用逐项 EMA 分解，正式配置仍为 `e4432f2c`，未启动交易或发送、撤销券商委托。
- 运行 `Invoke-AsmPro spread-study`，参数与表格见研究记录。12 月 15–16 日、17–18 日分段回放每日 150 只美股，98 个决策批次、14,285 条记录与已有归档逐字段核对。16 日尾盘断流，已修复原先要求末日必须收齐全部批次的问题，禁止跨越断流日续算。独立检查 505 条非压力组买入记录，均晚于对应信号。
- 两段分钟代理各对照 9 组，17–18 日另用决策后卖一对照 3 组，均含滑点压力测试。扣除动量、结构或空间后两段入场对照均弱于基准。卖一组基准 +1168.09 美元，排名剔除空间 +1225.28，未平滑排名 +1337.24。后两组已平仓净额更低，分钟代理下两组均未改善。保持现有入场、退出、排名和动态预算。
- 项目虚拟环境 `-m pytest -q -p no:cacheprovider` 运行美股 ASM 与长桥回归，440 项、158 个子测试通过，0 失败，2 类既有依赖弃用警告。未验证新增候选的历史盘口、缺失分钟内的保护与长期样本外效果。下一步按连续信号去重，用独立日期比较首次达标、扩大和衰减阶段。

## 2026-12-21 港股百股研究与 30 日配对回放

- 新增 `hk/study_data.py`、`hk/study.py`、`configs/hk_100.json` 和初轮子集 `configs/hk_35.json`，更新 `hk/cli.py`、`hk/data.py`、`hk/backtest.py` 及[研究记录](docs/HK_RESEARCH.md)。新增 `hk study-data` 和离线 `hk study`。共享按分钟推进的时钟和原始分差评分，各组独立计算净 RR、手续费、持仓、冷却、风险与排名。保留港股交易配置 `1a06a278` 和美股配置 `e4432f2c`，未启动交易进程，未下单或撤单。
- 已核对 100 只普通股与 2800.HK 的静态资料。严格模式因长桥 301607 后 yfinance 未能补齐历史而停止。显式部分覆盖模式记录了 35 只预热不可用的股票，余下 65 只参加筛选。2026-11-09 至 2026-12-18 每日取 20 只，共有 23 只入选。已冻结 504 个长桥分片和逐日名单，清单摘要前缀 `50e61f49`。不把此结果视作完整百股回测。
- 10 组均亏损。基准 5 笔，净亏 289.02 港元。净 RR 1.1 和 1.5 分别净亏 460.07 和 89.94 港元。3 倍 ATR 目标 12 笔，净亏 1,199.36 港元。趋势退出 6 笔，净亏 277.28 港元。未采用研究参数。缺 49 根执行分钟和 188 根原生 15 分钟线，12,600 个入选时段中仅 4,398 个窗口齐备，7,653 个首因是最近 20 日日线不全。
- 复跑原 24 只的 10 日 `hk backtest`，综合与分差组均为 −173.66 港元，压力组 −200.66 港元，与前次一致。独立核验 10 份回放明细的配置清单关联、30 日日结、期末权益以及 74 条买入成交，未发现同刻或提前买入、非整手买入及净值差异。
- 更新 `tests/test_asm_pro_hk.py`，新增 `tests/test_asm_pro_hk_study.py`。首次回归期间默认名单切换导致测试夹具与配置不一致。分离研究与交易默认值后重新运行 ASM 美股、港股及长桥相关回归，460 项和 158 个子测试通过，0 失败，保留 anyio 和 SQLAlchemy 两类既有弃用警告。
- 未验证完整 100 只的历史覆盖、历史手数、公司行动及实际可交易盘口。下一阶段先核查缺口及次日可见日线，再用额度恢复后的完整母池和独立日期复验。不得用事后修订改写既有决定。

## 2026-12-21 港股股票池、历史回测与双市场隔离

- [研究记录与复现命令](docs/HK_RESEARCH.md)。修改 `configs/hk.json`、`hk/market.py`、`hk/data.py` 和 `hk/cli.py`，新增 `hk/pool.py`。24 只普通股中按 20 日成交额、整手预算和 14 日真实波幅等选前 20。长桥只读 `hk prepare`、`hk verify` 已通过，12 月 21 日 14 只入选，10 只一手市值超限。港股配置哈希前缀 `1a06a278`，美股仍为 `e4432f2c`。
- 新增 `hk/history.py`、`hk/backtest.py`，调整共享 `backtest.py` 与 `execution.py` 的市场时区、初始资金和整手读取。实际执行 `hk history` 和 `hk backtest`。12 月 7 日至 18 日 10 个交易日的 25 只标的全部取自长桥。决策后分钟开盘价代理回放仅 2 笔入场，综合与分差排名均 −173.66 港元，额外 5 基点压力 −200.66 港元。没有多候选竞争批次，排名优势未验证。缺少 12 根执行分钟及 138 根预热 15 分钟线，未补造行情。
- 新增 `hk/isolation.py`。实际执行 `hk isolation`，同一 OAuth 的两条模拟连接分别订阅 SPY.US 和 2800.HK，退订港股后美股仍可读，港币和美元余额分别核验。未探测配额极限。原美股只读采集已按原 5 日计划恢复。未运行交易进程，未向券商下单或撤单。
- 回归使用项目虚拟环境的 `-m pytest -q -p no:cacheprovider`。原 430 项与港股 13 项共同通过，追加 7 项后港股两个文件共通过 20 项。去重合计 450 项、158 个子测试，0 失败，2 类既有弃用警告。下一步验证更长样本、决策后盘口、公司行动与历史手数。暂不据此调整入场阈值。

## 2026-12-21 港股独立模拟交易入口

- 新增 [港股运行说明](docs/HK_PAPER.md)、[港股示例配置](configs/hk.json) 和 `hk/` 下的市场、行情、订单与 CLI 模块。用 `hk doctor/prepare/verify/run/status` 区分两地命令。港股独立使用 XHKG、HKD、运行目录、进程锁、账本、模拟授权和委托标记。美股增强版哈希前缀仍为 `e4432f2c`。
- 共用 `events.py`、`broker_signals.py`、`original.py`、`enhanced.py`、`intraday_rank.py` 和 `universe.py` 的计算流程，补充午休、当地同期量、交易分钟累积、价位与港股基准。通过 `config.py`、`ledger.py`、`broker_orders.py`、`broker_paper.py` 共用资金、分批止盈和累计成交回补。港股实际申报由独立路由负责，不改框架美股执行器。
- `Invoke-AsmPro doctor` 与 `Invoke-AsmPro hk doctor --day 2026-12-21` 均通过。使用项目虚拟环境执行 `-m pytest -q -p no:cacheprovider tests/test_asm_pro_hk.py --tb=short` 通过 13 项。原 19 个 ASM 美股测试文件及 3 个长桥基础设施测试文件通过 430 项和 158 个子测试，0 失败，2 类原有依赖弃用提示。
- 港股用合成行情与内存替身验证完整日、半日、缺分钟、预热时序、301607 切源、模拟账户保护、整手预算、订单归属、止损撤余、响应丢失、成交回补和隔夜核对。未连接券商、未下单或撤单，未改动美股业务数据。没有据此评价港股收益。
- 下一步核定港股模拟额度与普通股名单后，在香港交易日执行只读预热和核验，确认行情权限、完整预热覆盖、可买手数、成本和两地共用授权时的资源限制。实际模拟成交、午休及跨日在线接管、公司行动和异常碎股处置仍待验证。

## 2026-12-19 综合排名与动态持仓已接入增强版

- 按用户确认更新 [enhanced.json](configs/enhanced.json)，配置哈希前缀为 `e4432f2c`。基础排名、日内价格位置、趋势持续性各占三分之一。回测、观察和模拟交易共用排序，仅使用决策时可见的已闭合数据，不增加入场条件。保留分差大于 12、净 RR 至少 1.3、关闭 SPY 趋势过滤。
- 取消固定五仓，按剩余现金和组合计划风险逐只分配整股。预算基数取策略净值和 10 万美元的较小值，组合上限 1.5%，单笔 0.3%，单股市值 15%，日亏锁仍为独立的 1.5%。持仓按成本到当前保护价的含费计划损失计入，未成交买单继续冻结额度，部分成交和撤单待确认不重复释放。
- [综合排名与动态持仓](docs/DYNAMIC_ALLOCATION.md) 记录了公式、切换方式和三组离线对照。12/17–18 连续决策后卖一回放中，固定五仓原排名、动态原排名、动态综合排名的净值变化依次为 +628.38、+1,098.76、+1,168.09 美元。综合组峰值持仓 18 只，峰值计划风险 1,499.82 美元。两日样本短，缺少 87 个持仓标的分钟，12/18 分钟代理与卖一排名效果方向不同，尚不能确认稳定优势。
- ASM 和长桥离线回归通过 430 项、158 个子测试，2 条既有依赖弃用警告。新增时序、排序、资金冻结、部分成交、组合限额与跨日接管测试。配置自检和三组动态回放通过。历史固定五仓研究仍可复现。
- 只读盘口采集已按新配置恢复等待。未启动券商交易，未下单或撤单。12/18 本地旧账本含 4 只持仓，URI.US 买单 13 股尚无已确认终态。下一交易日应按新配置准备快照，接管前须核对旧委托与账户，无法确认则停止接管。新配置下的盘中成交与跨日接管仍待验证。

## 2026-12-19 日内价格位置与持续性排名

- 完成[日内排名研究](docs/INTRADAY_RANK.md)。新增 `intraday_rank.py`、`rank_study.py` 和 `tests/test_asm_pro_us_rank.py`。在 `entry_timing.py`、`entry_execution.py` 的离线账户中增加可选的候选换序步骤。未增加入场限制，未改变正式排名、资金配置、采集或券商执行。
- 两段历史 28 日、12/15–16 分钟代理、12/17–18 连续卖一和 12/18 独立分钟与卖一均已回放。17–18 日共 174 条候选，综合组改变了 14 批可尝试顺序，其中 11 批满仓，3 批未改变第一名。5 批名额竞争均未改变资金分配，四组均入场 13 笔，净值增加 628.38 美元。18 日分钟代理的优势未在卖一和滑点压力下重现。
- 5 批竞争仅 2 批能以完整 60 分钟窗口比较至少两个标的。连续卖一回放缺少 45 个持仓标的分钟，保护触发和实际成交仍未完整验证。保留原排名，待后续采集增加有效样本。
- 新增 9 项专项测试，覆盖时序、缺失、修订、稳定排序、共享名额和成交后归因。ASM 与长桥离线回归通过 420 项、158 个子测试，2 条原有依赖弃用警告。

## 2026-12-18 趋势启动和追高风险研究

- 完成[趋势阶段对照](docs/TREND_PHASE.md)。扩展 `timing_study.py` 的只读正式评分输出，新增 `phase_data.py`、`trend_phase.py`、`phase_study.py` 和 `tests/test_asm_pro_us_phase.py`。对比价格偏离、分差收窄、空间不足和联合过滤，先记录假设，未调整正式参数、下单或撤单。
- 28 个历史交易日每日 8 只股票，另用 12 月 15–17 日每日 150 只的 73 批记录，10,567 条评分与正式重算归档逐字段核对。联合过滤在两个历史区间相对基准分别少赚 144.24 美元和持平，前两日全池少赚 65.76 美元，17 日卖一回放持平。未支持更改正式规则。
- 17 日 40 条候选均有决策后卖一。独立回放 5 笔入场，净值变化 +325.34 美元，仍有 2 笔持仓。5 笔的隔夜涨幅均超过从开盘到信号的涨幅。持仓期间均缺 8 至 9 个按时可见的分钟，不能完整验证保护触发或真实可成交性。原五日采集未变。

- 新增 10 项专项测试覆盖边界、时序、缺口、已持仓退出、归档与历史口径、报价复核和未来标签隔离。ASM 与长桥离线回归 411 项、156 个子测试通过，2 条原有依赖弃用警告。

## 2026-12-17 提前半仓与正式确认补足

- 已完成[半仓试入研究](docs/PROBE_STUDY.md)。新增 `probe_execution.py`、`probe_study.py` 和 `tests/test_asm_pro_us_probe.py`。扩展 `timing_study.py`、`entry_timing.py`、`entry_execution.py` 的离线对照，复用信号、报价复核、部分成交、保护、冷却和共享账本。未修改正式策略、配置或券商执行。
- 两段历史共 28 个交易日，每日 8 只股票，试仓组相对基准少赚 30.62、298.98 美元。12 月 15、16 日每日 150 只股票，净值变化 +156.75 对 +215.41 美元，10 笔试仓中 4 笔补足，6 笔未确认。加 5 基点滑点仍落后，未满足切换条件。
- 修复研究归档 ISO 时间与时间对象不一致造成的误拒。正式评分共 7,132 条与独立收盘重算逐字段一致。全池逐笔归因与账户净值核对通过。专项覆盖报价时序、未来数据、确认窗口、保护退出和风险上限。ASM 与长桥离线回归 401 项、153 个子测试通过，2 条原有依赖弃用警告。
- 16 日记录只到美东 15:15，未验证真实盘口成交。现有五日采集仅跟随已发布的正式决策，无法验证提前试入报价。保留正式策略与既有采集，不提交券商委托。

## 2026-12-17 正式确认后择价与前瞻盘口记录

- 增加 [入场择价研究](docs/ENTRY_QUOTES.md) 和 `entry-study` 命令。用 `timing_study.py` 的正式收盘分支重算方向，用 `entry_execution.py` 的两个本地账户比较确认后立即入场与随后第 5、10 分钟首次合格改善。保留原净 RR、仓位、费用、冷却和退出规则。没有修改生产信号或模拟账户。
- 12 月 15 日、16 日各 150 只股票，共 48 批、7,132 条可评分记录。30 次候选中 28 次具有三个时点的分钟代理。立即组 9 笔，净值 +215.41 美元，等待组 6 笔，净值 +74.25 美元。5 笔配对改善中位数 6.94 基点。16 日只到美东 15:15。两日历史缺少连续盘口，不能视作实际可成交收益。
- `entry_capture.py` 按用户选择在后台跟随 ASM 正式决策，已核实独立进程与心跳，交易写入关闭。观察日为美东 12 月 17、18、21、22、23 日。只查询候选股行情和深度，不重复订阅全池。前瞻记录及结果保存在本机 `resources/entry-quotes`，等待交易日验证实际盘口、覆盖率和最终配对结果。
- 已核对 16 日全部 23 个已发布批次的候选与正式重算一致。ASM 与长桥离线回归 393 项、148 个子测试通过。增补采集首个报价与重启防覆盖用例后重跑专项，31 项、9 个子测试通过。两次均有 2 条原有依赖弃用警告。

## 2026-12-17 模拟成交回补、断线恢复与隔夜交接

- 新增 [回补命令与运维说明](README.md#成交回补异常恢复与隔夜持仓) 和 `broker_recovery.py`。`broker recover --day YYYY-MM-DD` 只读预览，`--apply` 在同一运行锁内保存原件、核验 SHA-256 并原子写入本地账本。只认 ASM 自有提交标记，验证模拟环境、委托标识、标的、数量、方向和账户持仓。累计成交按量和金额差入账，不回改历史行情或决策。
- 12 月 16 日漏记的模拟买单已在核对后回补，备份通过校验。再次执行没有新增成交或改写账本。券商确认的四只持仓与本地一致，未完成委托为零。原 `failed` 心跳保留。此次操作未下单或撤单。
- `broker_data.py`、`broker_orders.py`、`broker_paper.py` 处理只读重试、回报时序、重连订阅和恢复前核对。恢复不自动重发已提交的买卖或撤单请求。异常退出后重新启动当日进程仍需明确授权。原异常只有通用 SDK 错误记录，不能确定具体服务端原因。
- `prepare` 和 `broker_signals.py` 覆盖池外持仓及待核对标的，不改变入选名额。`verify` 只在内存预演，授权运行时接续现金、风险基准、成本、保护、分批进度、必要的退出和冷却。旧账本配置不符、上一交易日收盘数据不全、账户不匹配或前日委托未终结均停止交接。
- 使用长桥模拟账户和四只实际持仓的 12 月 16 日正盘末根 15 分钟线，完成次日账户与风险基准的内存预演。未提前创建次日账本。没有实际启动下一交易日的全池订阅、自动交易或真实断网测试。未提供公司行动文件时具体覆盖未验证。
- 新增 `tests/test_asm_pro_us_broker_recovery.py`。全套 `tests/test_asm_pro_us*.py` 加长桥基础设施、流式行情和历史补数回归共 384 项、148 个子测试通过，2 条既有依赖弃用警告。覆盖预览和幂等写入、部分成交均价、身份冲突、未决委托、重连、保护退出、退池、隔夜跳空、半途重启及拆股派息。

## 2026-12-17 模拟盘交易日校验及只读核对

- 区分传入日期不匹配、XNYS 休市和已收盘，显示传入日期与当前美东日期或实际收盘时间。保留单日明确授权，旧日期在创建运行锁和连接账户前拒绝。修正 README 中 `prepare` 的参数示例。
- 美东 12 月 16 日盘前，本地日历、配置哈希和快照核对通过，150 只股票加 SPY 预热成功，最少 216 根 4 小时线。无法还原原 PowerShell 会话当时的变量值。
- 离线运行 `test_asm_pro_us_broker.py`、`test_asm_pro_us_market.py` 和 `test_asm_pro_us.py`，68 项、96 个子测试通过，2 条既有依赖弃用警告。
- 该日另有盘中异常，美东 15:16 心跳记录 `OpenApiException`，原始原因未确定。收盘后通过模拟账户只读核实一笔本地仍在等待回报的买单实际已全部成交。未重发、撤单或改写账本。次日持仓接管与成交回补仍待处理，不能依靠重新准备快照完成对账。

## 2026-12-16 15 分钟评分与 5 分钟检测研究

- 新增 [多日对照与 PowerShell 复现](docs/ENTRY_TIMING.md)、`entry_timing.py`、`tests/test_asm_pro_us_entry_timing.py`，抽取 `timing_study.preview_bar` 复用只读试算。隔离三套本地账户，对照正式收盘、固定上一根评分重估净 RR、滚动试算当前时段。未更改运行参数、交易周期、模拟盘入口或历史委托。
- 8 只股票与 SPY，2026-10-20 至 11-09、11-17 至 12-04 共 28 个观察日。单边 3 基点费、无额外滑点时，两段账户净变动依次为基准 +83.59 / +1,862.86、固定 −326.12 / +1,919.28、试算 −129.26 / +1,349.26 美元。已重跑单边 5 基点滑点和排除最后一个时段提前入场的对照。主结果本地留存在 `resources/entry-timing/20261216-full.json`（不纳入 Git）。
- 固定组 21 笔提前买入均未在同时段收盘再次通过，试算组 12 笔中有 6 笔可与基准配对，只有 1 笔买得更低。保留 15 分钟正式决策。5 分钟撮合、已知历史子集与开盘价代理存在局限，未验证完整 150 只、多日实时接收、1 分钟执行及实际报价。
- 已运行下方分差模式相同范围的 ASM 与长桥离线回归并加入时序测试，366 项、142 个子测试通过。补充尾盘开关用例后重跑 `test_asm_pro_us_entry_timing.py` 与 `test_asm_pro_us_spread.py`，21 项、9 个子测试通过。两次各有 2 条既有依赖弃用警告。核验了正式聚合与分钟事件流一致、试算隔离、迟到和冲突拒绝、半日市、下一根开盘复核、冷却与收盘归因。未连接券商。

## 2026-12-16 分差模式和决策时序

- [默认配置](configs/enhanced.json) 哈希前缀 `4a566ac0`。每根闭合 15 分钟线独立检查分差 > 12 且净 RR ≥ 1.3。按分差、净 RR、4 小时 Supertrend 方向、RVOL、代码排序。分差 < −4 对持仓发出退出意图，对未成交买单发出撤销意图。分差模式不再因多头绝对分 ≤ 48 退出。原有冷却、仓位、保护与报价复核保留。对照配置 [simple.json](configs/simple.json) 保留原哈希，R1 和原版逻辑独立。
- 更新信号、扫描、回测与长桥模拟盘共用退出逻辑、盘前进度、快照、诊断、测试和教学文档。已执行 doctor，未连接券商、未改写历史交易文件。新配置需要单独准备交易日快照，不复用旧账本。
- 12 月 15 日全池按实际接收时间离线回放，150 只普通股加 SPY 共 25 批。3,717 条可评估普通股记录中，205 条分差过线，13 条同时通过净 RR，涉及 3 只股票。正式决策的可见集合、数值评分及 RR 与原记录相符。未假设成交或盈利。
- 添加只读 `timing_study.py` 和[时序研究](docs/SPREAD_TIMING.md)。同一 15 分钟区间的第 5、10 分钟前缀试算均使用独立指标副本，不提前确认枢轴。三种时点共核对 11,177 条普通股记录。单日证据不足以调整交易周期，正式入场仍按 15 分钟收盘。未验证多日样本外净收益或券商执行。
- 已运行 ASM 和长桥离线 pytest 回归，范围为本文 301607 补数一节所列文件加 `tests/test_asm_pro_us_staged.py` 和 `tests/test_asm_pro_us_spread.py`。358 项、142 个子测试通过，2 条既有依赖弃用警告。增加价格观察端点测试后单独重跑分差与时序专项，13 项全部通过。覆盖严格分差边界、净 RR 临界值、分差排序、退出与撤销、保护止损、报价复核、时间可见性和预览状态隔离。

## 2026-12-16 简化入场（对照模式）

- 已运行 ASM 与长桥离线 pytest 回归，346 项、133 个子测试通过，2 条既有依赖弃用警告。新增覆盖当根入选、延后确认、观察到期、数据与账户限制、顺势排序和旧快照兼容。离线 doctor 配置校验通过。
- 对照配置 `two_stage.mode=simple`，哈希前缀 `e1343d10`。多头评分 ≥ 50 且 15 分钟 RSI > 50 即检查净 RR。当根净 RR ≥ 1.3 直接入选，否则当日最多再等 3 根，仅复核 RSI 与当前净 RR，无需重新上穿、回踩或收阳。取消额外分差、趋势、动量和震荡硬门槛。4 小时 Supertrend 看多者优先排序，两组内沿用原顺序。其他数据质量、账户及风控规则保持不变。
- 旧两阶段配置缺省模式为 `pullback`，原哈希不变。切换模式需重新生成盘前快照，已有账本不换绑。已更新 [运行说明](README.md#增强版两阶段入场)、教学导读、盘前进度与决策记录。
- 12 月 15 日离线对照沿用下节 5 只曾达 50 分的股票与 SPY，按 25 批实际截止时间回放。147 条可见记录的数值评分与原始决策一致，未提前使用行情或未闭合的 4 小时线。旧回踩版无候选。简化版空仓独立扫描仅 OKTA 入选，美东 14:15、15:30、15:45 净 RR 分别为 1.452、1.436、1.523。ORCL 仍因净空间不足未通过。
- 仅在内存记入首个候选通过资金复核后的入场意图，15:30 被冷却拦截，15:45 满 6 根后在假定仍空仓且无挂单时恢复资格。未连接券商或发单。没有模拟实际成交、持仓或收益。等待期间评分可能回落，原有退出规则不变，尚未验证多日换手和收益。

## 2026-12-16 增强版两阶段入场（回踩模式）

- 回踩版配置哈希前缀 `fc793cd3`。使用上一段已闭合的 4 小时 Supertrend（27 号 ATR 10、倍数 3）判断个股方向，15 分钟 RSI(14) > 50。个股 EMA 排列仍参与评分，取消其一票否决。保留 SPY 方向过滤关闭、净 RR 1.3、资金风险限制和成交前报价复核。
- 上穿 50 或原加速触发通过第一阶段时只观察。当日后续 3 根 15 分钟线内，以起始线低点为支撑，等待低点低于起始收盘、收阳且收盘守住支撑，重新计算止损、目标和净 RR。确认只产出一次候选，未发意图不消耗冷却。完整条件及状态字段见 [README](README.md#增强版两阶段入场)。
- 回测、扫描与长桥模拟盘共用同一候选判断。缺线、冲突、跨日及账户限制不延续旧观察。长桥重启仅允许恢复已发布且重算一致的观察。配置哈希隔离新旧快照及账本，旧版和 R1 基准不变。
- 离线验收使用本文 301607 补数一节的 pytest 回归范围加 `tests/test_asm_pro_us_staged.py`。340 项与 125 个子测试通过，2 条既有依赖弃用警告。加严高周期切换夹具后单独重跑两阶段测试 9 项通过，验证正常交易日 13:30 尚未翻多、13:45 首次引用已翻多的高周期。通用 unittest 发现会额外加载无关的 tests.resources 并缺少 httpx2，指定模块或上述 pytest 命令可运行。
- 12 月 15 日事后对照只回放当天曾达 50 分的 DDOG、EQIX、MDT、OKTA、ORCL 和 SPY。按 25 批原始截止时刻消费本地行情，147 条可见记录的有效分数与原日志一致。5 只普通股共有 6 次上穿，均未通过高周期方向检查，其中 EQIX 缺对应高周期。观察与候选均为 0。此抽样用于核对规则，未做全池收益回测或券商验证。
- 本次未连接券商、未改写历史交易文件。下一交易日使用新参数需重新 prepare 并 verify。实盘表现、成交及多日样本外效果未验证。

| 阶段 | 代码 | 离线验收 | 真实数据验证 |
|---|---|---|---|
| 01 仓库适配与最小工程 | 完成 | 通过 | 未进行，本阶段无需行情 |
| 02 数据契约和时间对齐 | 完成 | 通过 | SPY、QQQ 本地缓存已抽检，来源和时延待核实 |
| 03 原版指标复现 | 完成 | 通过 | 已核对 Pine 和本地缓存，尚缺 TradingView 导出及足量预热历史 |
| 04 改进版候选与可交易空间 | 完成 | 通过 | 已抽检 QQQ 与 SPY 本地缓存，完整预热后的真实候选待验证 |
| 05 动态股票池与多股排名 | 完成 | 通过 | 已抽检固定名单和本地缓存，逐日历史成员及完整预热后的真实排名待验证 |
| 06 共享账本、撮合与退出 | 完成 | 通过 | 已抽检本地五股及 SPY，实际有成交的完整预热历史待验证 |
| 07 IAF 和长桥只读行情 | 完成 | 通过 | SPY、QQQ、AAPL 历史已抽检，盘中 WS 待实测 |
| 08 回测对照与样本外研究 | 完成 | 通过 | 已完成本地探索性对照，ASM 无实际入场，真正未见样本和连续多股行情待补 |
| 09 本地模拟、恢复与交付 | 完成 | 通过 | 本地缓存回放与分进程恢复一致，盘中只读影子及完整成交样本待验证 |

## 阶段 01

本地分支 `main`，提交 `3d54665d`，IAF `9.0.0a22`，Python `3.13.3`，Pydantic `2.13.4`，Longbridge SDK `5.3.0`。已检查仓库、父目录和目标路径，未找到适用的 AGENTS.md。以根目录 CODEX_ASM_PRO_US.md 为准。原工作树已有 28 个已修改的受跟踪文件及多项未跟踪内容，含 28–31 号策略和 Longbridge 改动。本阶段仅新增文件，未改现有策略、框架、依赖或索引。

### 交付文件

策略目录为 `examples/algorithm_examples/strategies_showcase/32_asm_pro_us/`。

| 文件 | 内容 |
|---|---|
| `config.py` | 策略版本，分支、周期、权重、股票池和风险类型，严格校验，重复键检查，规范化哈希 |
| `configs/original.json`、`configs/enhanced.json` | 两套完整预设，分别使用 1.2 和 1.8 的 RR 门槛 |
| `doctor.py` | 默认 enhanced，本地检查，单行 JSON 结果 |
| [README.md](README.md) | PowerShell 和 Bash 命令，IAF、Longbridge、28 和 31 号的函数级复用依据，指标来源与许可证说明 |
| `IMPLEMENTATION_STATUS.md` | 分阶段进度、验收证据和遗留事项 |
| 仓库根目录下的 `tests/test_asm_pro_us.py` | 配置和独立进程离线自检测试 |

### 验收命令与结果

在仓库根目录的 Windows PowerShell 运行。沙箱内无法访问虚拟环境指向的基础解释器，已获准在沙箱外使用同一项目虚拟环境执行。未改动环境或安装依赖。

```powershell
.\.venv\Scripts\python.exe -B examples/algorithm_examples/strategies_showcase/32_asm_pro_us/doctor.py
.\.venv\Scripts\python.exe -B examples/algorithm_examples/strategies_showcase/32_asm_pro_us/doctor.py --config examples/algorithm_examples/strategies_showcase/32_asm_pro_us/configs/original.json
.\.venv\Scripts\python.exe -B -m unittest tests.test_asm_pro_us -v
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/examples/test_supertrend_adaptive_pullback.py tests/test_anchored_session_vwap.py tests/infrastructure/test_longbridge.py::test_http_client_cannot_start_streams_or_create_trade_context tests/infrastructure/test_longbridge.py::test_readonly_blocks_submit_and_cancel tests/infrastructure/test_longbridge.py::test_calendar_handles_holidays_half_days_and_dst
```

| 验收项 | 通过 | 失败 | 跳过 |
|---|---:|---:|---:|
| 新增 unittest | 12 | 0 | 0 |
| 28、31 号离线回归及 Longbridge 内存只读和日历测试 | 34 | 0 | 0 |
| 合计 | 46 | 0 | 0 |

- 两次 doctor 均退出 0，报告策略版本 `1.0.0`、时区 `America/New_York`、日历 `XNYS`、模式 `offline`、`trading_writes_enabled=false`。
- enhanced SHA-256 为 `b48f99be507862ff139d4031d9518e69f492e80a5efb6e3765a3c91e6197232e`。
- original SHA-256 为 `1e8098efb3df420aaf5d14abd77159a8bfdb849fb435fcfd7ed7809dd2ef4211`。
- 单元测试覆盖权重、缺失和重复字段、非法周期、非正风险、越界值、错误类型、未知参数、分支与 RR 一致性、只读配置及哈希稳定性。独立进程从空目录启动，清除授权变量并拦截 socket 操作与 .env 读取。非法配置和未知命令行选项退出 2。
- 未发现本阶段失败项或所选回归的既有失败。回归有两条既有弃用警告，分别来自 AnyIO 的 pytest 插件和 IAF 的 SQLAlchemy mapper。未运行全仓测试。Bash 命令已提供，未在 Linux 或 macOS 上运行。
- 未下载或验证真实行情。已有回归的合成行情和内存替身仅用于工程测试。未连接真实或模拟券商，券商委托、撤单和改单均为 0。未实现信号、评分、撮合或收益计算。尚未对照 Pine。

## 阶段 02 · 数据契约和时间对齐

### 文件与实现

- `strategies_showcase/market_data.py` 和 `31_supertrend_rsi_adaptive/market.py` 共享本地读取、Session、Bar、公司行动、交易日历与分桶。保留 31 号原有导入路径，逐段比对了原工作树中的美股及港股时段逻辑。两处文件需要一同保留。
- 32 号新增 `market.py`、`events.py`、`actions.py`、`cli.py` 和 `requirements.txt`。提供 CSV / Parquet 读取、UTC 数据契约、关闭时可见的多周期事件、两种高周期历史合并、缓存预热、公司行动转换和 data-audit。更新 `README.md`、本文件并新增 `tests/test_asm_pro_us_market.py`。两套研究配置与哈希保持不变。
- 阶段 02 采用闭合事件，迟到的信号线只更新历史。增强版 13:15–13:30 无法引用本日首个高周期，13:30–13:45 在数据到齐时可以引用。原版按历史 lookahead_off 发布时点取偏移一根的表达式，当日首段在正常日 16:00 才成为原版引用。完整短尾保留并进入后续 EMA 输入。
- 已验证批量与逐根的历史前缀相同。追加极端未来价格、延迟修订、未来拆股均未改变已发出的输入。修正同一批中先补齐、随后冲突的窗口仍可能发出的问题。补测刚好在决策时点到达、单分钟缺口、历史预热截止和公司行动幂等。
- 公司行动只转换数据及已有持仓和挂单快照。约定现金股息按拆分后每股计，支付日未知时保留应收。共享账本、撮合与实际支付入账接入归阶段 06。

### 实际运行命令

以下在仓库根目录使用项目原有的 Windows 虚拟环境执行。未安装依赖，未读取密钥，未连接券商，未发送订单、撤单或改单。

```powershell
.\.venv\Scripts\python.exe -B -m unittest tests.test_asm_pro_us -v
.\.venv\Scripts\python.exe -B -m unittest tests.test_asm_pro_us tests.test_asm_pro_us_market -v
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/examples/test_supertrend_adaptive_pullback.py tests/test_anchored_session_vwap.py tests/infrastructure/test_longbridge.py::test_http_client_cannot_start_streams_or_create_trade_context tests/infrastructure/test_longbridge.py::test_readonly_blocks_submit_and_cancel tests/infrastructure/test_longbridge.py::test_calendar_handles_holidays_half_days_and_dst tests/examples/test_supertrend_adaptive_hk.py::test_hk_regular_lunch_and_early_close tests/examples/test_supertrend_adaptive_hk.py::test_hk_only_closed_candles_and_only_continuous_session
.\.venv\Scripts\python.exe -B examples/algorithm_examples/strategies_showcase/32_asm_pro_us/cli.py data-audit --timestamp start --bars examples/algorithm_examples/strategies_showcase/31_supertrend_rsi_adaptive/resources/etf-history/minutes-through-2026-12-08.parquet --symbols SPY.US QQQ.US --start 2026-09-08 --end 2026-12-08 --actions examples/algorithm_examples/strategies_showcase/31_supertrend_rsi_adaptive/research_inputs/corporate_actions.csv
.\.venv\Scripts\python.exe -B examples/algorithm_examples/strategies_showcase/32_asm_pro_us/cli.py data-audit --timestamp start --bars examples/algorithm_examples/strategies_showcase/31_supertrend_rsi_adaptive/resources/etf-history/minutes-through-2026-12-08.parquet --symbols SPY.US QQQ.US --start 2026-09-08 --end 2026-12-08 --actions examples/algorithm_examples/strategies_showcase/31_supertrend_rsi_adaptive/research_inputs/corporate_actions.csv --config examples/algorithm_examples/strategies_showcase/32_asm_pro_us/configs/original.json
```

| 最终验收 | 通过 | 失败 | 跳过 |
|---|---:|---:|---:|
| 阶段 01 配置与 doctor | 12 | 0 | 0 |
| 阶段 02 数据与时序 | 19 | 0 | 0 |
| 28、31 号及 Longbridge 相关离线回归，含港股时段 | 36 | 0 | 0 |
| 合计 | 67 | 0 | 0 |

首轮合并单测中有 1 项测试预期错误，遗漏 2024-07-05 整日缺失的 390 根分钟线。保留 XNYS 日历结果，修正预期后复测通过。所选回归无既有失败，仍有 AnyIO 和 SQLAlchemy 的两条既有弃用警告。合成行情仅用于工程验收，未运行全仓测试或跨平台验证。

### 本地历史缓存抽检

使用本地 2026-09-08 至 2026-12-08 的未复权分钟缓存及配套公司行动文件，两个分支均退出 0。下表为每个标的各自的结果。

| 标的 | 交易日 | 1m | 15m | 240m | 其中短尾 | 缺失 / 重复 / 冲突 | 可引用高周期 enhanced / original | 预热完成时点 |
|---|---:|---:|---:|---:|---:|---|---|---:|
| SPY.US | 65 | 25,170 | 1,678 | 129 | 65 | 0 / 0 / 0 | 1,662 / 1,653 | 0 |
| QQQ.US | 65 | 25,170 | 1,678 | 129 | 65 | 0 / 0 / 0 | 1,662 / 1,653 | 0 |

- 缓存未提供实际 available_at 或复权标签，沿用下载脚本未复权、开盘打标的约定，按分钟结束可见推定。两项假设均已在审计结果中标记。未核对真实传输延迟或源端价格。
- 每个标的各有 1 条现金股息记录、0 条拆股记录，完整性未独立核实。停牌和拆并股边界仅用工程夹具核验。未做真实数据的正式收益验证。
- 高周期只有 129 根，未达到 200 根下限。已用跨夏令时及半日市的合成历史验证 199 / 200 边界。尚未对照 Pine 或 TradingView 导出结果。

## 阶段 03 · original 指标复现

### 范围与源码

已读取并核对 [Pine 源码](https://github.com/farbodghasemlu/apex-signal-matrix-pro/blob/150aa1963c554d3aecc3edea9fefe864ea6bd41a/src/asmPro.pine) 的输入、辅助函数、指标、供需区、评分、触发及图上退出规则。提交 `150aa1963c554d3aecc3edea9fefe864ea6bd41a`，源码 blob `b65c40d56ce82f7c0e672bd95d7f616a842453bf`。作者 FarbodGhasemlu，GPL-3.0-or-later。仅查阅源文件，未执行外部代码。配置、参数、版本与 01 阶段的哈希保持不变。

- 新增 `indicators.py`、`structure.py`、`signals.py`、`original.py`、`LICENCE`、`COPYING` 及仓库根目录下的 `tests/test_asm_pro_us_original.py`。
- 更新 `cli.py`、`market.py`、`events.py`、`actions.py`、`README.md` 和本文件。复用阶段 02 的原版历史对齐、公司行动和事件流，以及 IAF 的 Wilder 平滑。原版诊断支持缺量分支，默认审计仍按阶段 02 严格校验。未改已有其他策略或框架。
- 逐根输出双向原始因子和得分、时点、触发与过滤、共用冷却、候选价位、地图覆盖、同根进出、退出原因。原版保留 TP2 反算 RR 的公式与上一根跟踪线继承规则。未实现 enhanced、交易账户、下单或撮合。

### 验收命令

在根目录用 Windows PowerShell 和原项目虚拟环境执行。CSV 只写新文件，重复运行请改用新输出文件名。

```powershell
.\.venv\Scripts\python.exe -B -m unittest tests.test_asm_pro_us tests.test_asm_pro_us_market tests.test_asm_pro_us_original -v
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/examples/test_supertrend_adaptive_pullback.py tests/test_anchored_session_vwap.py tests/infrastructure/test_longbridge.py::test_http_client_cannot_start_streams_or_create_trade_context tests/infrastructure/test_longbridge.py::test_readonly_blocks_submit_and_cancel tests/infrastructure/test_longbridge.py::test_calendar_handles_holidays_half_days_and_dst tests/examples/test_supertrend_adaptive_hk.py::test_hk_regular_lunch_and_early_close tests/examples/test_supertrend_adaptive_hk.py::test_hk_only_closed_candles_and_only_continuous_session tests/test_apex_signal_matrix_pro.py::TestApexSignalMatrixPro::test_pivots_and_high_timeframe_are_prefix_invariant tests/test_apex_signal_matrix_pro.py::TestApexSignalMatrixPro::test_confirmation_cooldown_and_reversal_trail
.\.venv\Scripts\python.exe -B examples/algorithm_examples/strategies_showcase/32_asm_pro_us/cli.py signal-dump --timestamp start --bars examples/algorithm_examples/strategies_showcase/31_supertrend_rsi_adaptive/resources/etf-history/minutes-through-2026-12-08.parquet --symbols SPY.US QQQ.US --start 2026-09-08 --end 2026-12-08 --actions examples/algorithm_examples/strategies_showcase/31_supertrend_rsi_adaptive/research_inputs/corporate_actions.csv --config examples/algorithm_examples/strategies_showcase/32_asm_pro_us/configs/original.json --output examples/algorithm_examples/strategies_showcase/32_asm_pro_us/resources/stage03/original-SPY-QQQ.csv
```

| 最终测试 | 通过 | 失败 | 跳过 |
|---|---:|---:|---:|
| 阶段 01、02 | 31 | 0 | 0 |
| 阶段 03 新增 | 22 | 0 | 0 |
| 28、29、31 号及 Longbridge 只读相关回归 | 38 | 0 | 0 |
| 合计 | 91 | 0 | 0 |

- 首次真实缓存导出失败。新增可缺失的成交量字段改变了构造器参数顺序，已恢复原位置参数并缩小输入异常捕获范围，避免把程序错误吞为无效行情。导出先完成临时结果再创建 CSV，避免空文件并保护已有结果。复测通过。
- 手算与合成夹具覆盖 Wilder 首值、同向等幅移动、零方差、无量、枢轴等待四根、同高同低、24 个枢轴、聚类、BOS、前 17 根扫荡、双向 RR、67 分上穿、领先恰好 8、加速恰好 2、冷却第 5/6 根、地图覆盖和退出边界。合成行情只用于工程测试。
- 已检验同一历史前缀批量和逐根结果一致、跨标的不串状态、未来公司行动与修订不回写、迟到不追发、改变当前短尾不污染历史引用的 EMA。未发生本阶段相关回归失败。AnyIO、SQLAlchemy 各有一条既有弃用警告。未执行全仓或跨平台测试。

### 本地数据与限制

复用 2026-09-08 至 2026-12-08 的 65 个交易日。导出 `resources/stage03/original-SPY-QQQ.csv` 共 3,356 行、158 列，位于 Git 忽略目录。SHA-256 为 `347aa360dca16413907a37e3c0ec1bd6835a0fc284f52939b51ad480c3efe8b1`。

| 标的 | 15 分钟行数 | 原始多 / 空 | 同根进出 | 同向 / 反向覆盖 | 预热完成 |
|---|---:|---:|---:|---:|---:|
| SPY.US | 1,678 | 1 / 5 | 1 | 0 / 0 | 0 |
| QQQ.US | 1,678 | 1 / 5 | 1 | 1 / 0 | 0 |

逐行核对高周期结束晚于信号起点或可见时间晚于决策的记录为 0，双向 RR 偏离 2 超过 1e-9 的记录为 0。每标的只有 129 根高周期，未满足 200 根预热。图上信号不等于可入场机会或成交。未连接券商、未读取授权、未提交任何订单。

沿用阶段 02 的未复权和闭合时可见假设，实际时延及公司行动完整性待核实。最小报价单位按本地示例取 0.01。仓库未找到匹配指标的 TradingView 导出，无法定位首个外部差异。上游内置函数的初始化、相同极值、平盘和缺失值处理仍须平台样本确认。未以自身输出作为外部真值。

### 下一步

收到指令后只执行阶段 04，按规则 C 第 1 至 6 项实现可独立开关的增强版过滤、量比、动量、净 RR、候选解释及边界测试，保持 original 结果不变。

## 阶段 04 · 改进版候选与可交易空间

### 交付范围

- 新增 `enhanced.py` 和 `space.py`，落实 C 第 1–6 项。五个开关默认全开，保留原动量和原 RR 对照。结构评分仍用最强区域，空间取最近已确认的上方枢轴减 0.05 ATR。无目标时本方向 RR 分为 0。只冻结候选价位和核算数量上限，不创建账户、委托或成交。
- 修改 `events.py`、`original.py`、`signals.py`，复用可见时间批次、因子、高周期快照、结构、评分及信号边界。每批收齐按时可见的信号后再取同批 SPY。严格要求 SPY 有同刻信号和一致的已闭合高周期，缺失或迟到不沿用旧快照。SPY 自身不重复加权。
- 只有明确记录的入场意图启动该标的 6 根冷却。已有持仓或未结入场单时不建计划，记录重复信号及被拦截的上穿。未接入持仓保护或分批止盈。
- 修改 `cli.py` 和 `README.md`，增加只读 `explain`、对照开关和字段说明。历史候选不假设已发意图，持仓及待买状态为查询时点快照。保留原版和增强版配置，主实验仍为单边 3 bp。
- 新增 `tests/test_asm_pro_us_enhanced.py`，更新 `IMPLEMENTATION_STATUS.md`。原有策略、依赖及未提交修改均保留。

### 验收命令与结果

从根目录使用项目虚拟环境执行，导出文件只允许新建。阶段 03 所列的 38 项 pytest 回归已原命令重跑。

```powershell
.\.venv\Scripts\python.exe -B -m unittest tests.test_asm_pro_us tests.test_asm_pro_us_market tests.test_asm_pro_us_original tests.test_asm_pro_us_enhanced -v
.\.venv\Scripts\python.exe -B examples/algorithm_examples/strategies_showcase/32_asm_pro_us/cli.py explain --timestamp start --bars examples/algorithm_examples/strategies_showcase/31_supertrend_rsi_adaptive/resources/etf-history/minutes-through-2026-12-08.parquet --symbol QQQ.US --at 2026-11-05T15:15:00Z --start 2026-09-08 --end 2026-12-08 --actions examples/algorithm_examples/strategies_showcase/31_supertrend_rsi_adaptive/research_inputs/corporate_actions.csv
.\.venv\Scripts\python.exe -B examples/algorithm_examples/strategies_showcase/32_asm_pro_us/cli.py signal-dump --timestamp start --bars examples/algorithm_examples/strategies_showcase/31_supertrend_rsi_adaptive/resources/etf-history/minutes-through-2026-12-08.parquet --symbols SPY.US QQQ.US --start 2026-09-08 --end 2026-12-08 --actions examples/algorithm_examples/strategies_showcase/31_supertrend_rsi_adaptive/research_inputs/corporate_actions.csv --config examples/algorithm_examples/strategies_showcase/32_asm_pro_us/configs/original.json --output examples/algorithm_examples/strategies_showcase/32_asm_pro_us/resources/stage04/original-final.csv
Get-FileHash examples/algorithm_examples/strategies_showcase/32_asm_pro_us/resources/stage0*/*.csv
```

| 最终测试 | 通过 | 失败 | 跳过 |
|---|---:|---:|---:|
| 阶段 01–03 | 53 | 0 | 0 |
| 阶段 04 新增 | 24 | 0 | 0 |
| 28、29、31 号及 Longbridge 只读相关回归 | 38 | 0 | 0 |
| 合计 | 115 | 0 | 0 |

单边 1 bp 手算验收以 E=100、S=98、净值及可用现金各 100,000 美元为基准。以下仅为工程测试。

| 情形 | 净 RR | 结果 |
|---|---:|---|
| T=104 | 1.970294 | 每股 D=2.0198、U=3.9796，预算 300，市值上限 150 股，最终 148 股 |
| T=102 | 0.980196 | 拒绝 |
| T=104，首个可见报价 100.50 | 1.380856 | 拒绝，S、T 不动 |
| T=104，首个可见报价 100.10 | 1.830159 | 降至 141 股，S、T 不动 |

- 修正十进制价格在净 RR 正好 1.8 时的浮点尾差。中间复测发现 1 项整单费用边界失败，146 股每股价差 2 美元加双边共 8 美元刚好用满风险预算，按每股费用乘回股数会误降为 145 股。改为直接核算整单金额，补测现金等号与差 1 美元，复测通过。
- 检查历史前缀、同刻到达顺序、未来冲突、SPY 延迟及不追发、高周期 13:30 和 13:45 边界、枢轴右侧四根、半日市、夏令时、拆股量、计划内缺量、19 个窗口、当前零量及零基线。双标的合成分钟序列完整预热后触发候选，未观察到未来时点引用或跨标的冷却污染。合成数据只验证工程行为。
- 本地缓存复核 original 的 3,356 行、158 列导出，SHA-256 与阶段 03 相同。缓存和导出均位于忽略目录。
- 本地 QQQ.US 在 2026-11-05 15:15 UTC 的收盘为 662.22，RVOL 约 3.9313。引用当时已确认的 688.41 阻力，S 约 656.6565，T 约 688.2113，单边 3 bp 净 RR 约 4.2936。QQQ 与 SPY 均引用前一日 21:00 UTC 收完的高周期，各有 84 根，预热和多头条件均未满足，正确拒绝。

### 未验证与下一步

本地 65 个交易日不足以验证完整预热后的真实候选。未确认源数据实际时延、公司行动完整性、真实收费表或 TradingView 逐根一致性。整单费用用确定性测试函数验证。未执行全仓及跨平台测试。所选回归有 AnyIO、SQLAlchemy 各一条既有弃用警告。没有读取授权、连接券商或提交真实及模拟订单。

阶段 04 结束时的下一步为阶段 05，实际验收见下节。

## 阶段 05 · 动态股票池与多股排名

### 实际交付

- 新增 `universe.py`。支持逐日 CSV、31 号格式的日期到代码数组 JSON、包含证券类型和可见时间的成员记录、28 号分类名单及自定义研究名单。使用同一 XNYS 日历，在 D−1 收盘批次结束后冻结 D 日名单。只读取截至该时点可见的原始日线，含半日市。要求最近 20 个交易日完整，优先用成交额，缺字段时记录以收盘价乘日总量估算的天数。昨收和平均成交额分别至少为 10 和 1 亿美元，均值降序、代码升序，默认取前 40，不足不补。
- 新增 `scan.py`，修改 `cli.py`、`market.py`、`events.py` 和 `enhanced.py`。复用已闭合行情、公司行动、预热、SPY 过滤、评分、净 RR 和候选门槛。盘中名单固定，持仓、未完成订单和 SPY 持续监控。仅允许已预热且可入场的池内普通股进入排名。多头分、净 RR、RVOL 依次降序，代码升序。未修改策略配置、权重或参数。
- 每个信号收盘按同一批次评估。即使整个批次都没有分钟数据，也按日历输出缺数记录。可配置等待时间，离线默认 0 秒。等待仅用于确认到齐或超时，评分信息截止于信号收盘，迟到信号不追发。离线持仓和挂单均为调用方快照。无真实账户、分配、撮合、订单或交易写接口。
- 新增 `tests/test_asm_pro_us_universe.py`，更新 `README.md` 和本文件。补回阶段 04 验收命令中遗漏的 original 导出命令。

### 实际运行与验收

Windows PowerShell，仓库根目录，使用项目现有虚拟环境。阶段 03 所列的 38 项 pytest 相关回归已按原命令重跑。

```powershell
.\.venv\Scripts\python.exe -B -m unittest tests.test_asm_pro_us tests.test_asm_pro_us_market tests.test_asm_pro_us_original tests.test_asm_pro_us_enhanced tests.test_asm_pro_us_universe -v
.\.venv\Scripts\python.exe -B examples/algorithm_examples/strategies_showcase/32_asm_pro_us/cli.py universe --daily examples/algorithm_examples/strategies_showcase/28_anchored_session_vwap/resources/three-month-2026-12-04/history/Day --trade-date 2026-12-04 --membership examples/algorithm_examples/strategies_showcase/28_anchored_session_vwap/universe_candidates.csv
.\.venv\Scripts\python.exe -B examples/algorithm_examples/strategies_showcase/32_asm_pro_us/cli.py universe --daily examples/algorithm_examples/strategies_showcase/28_anchored_session_vwap/resources/three-month-2026-12-04/history/Day --trade-date 2026-12-04 --symbols AAPL.US MSFT.US NVDA.US TSLA.US AMZN.US
.\.venv\Scripts\python.exe -B examples/algorithm_examples/strategies_showcase/32_asm_pro_us/cli.py scan --daily examples/algorithm_examples/strategies_showcase/28_anchored_session_vwap/resources/three-month-2026-12-04/history/Day --trade-date 2026-12-04 --symbols AAPL.US MSFT.US NVDA.US TSLA.US AMZN.US --bars examples/algorithm_examples/strategies_showcase/28_anchored_session_vwap/resources/three-month-2026-12-04/minutes.parquet --timestamp start --start 2026-11-01
```

| 最终测试 | 通过 | 失败 | 跳过 |
|---|---:|---:|---:|
| 阶段 01–04 | 77 | 0 | 0 |
| 阶段 05 新增 | 19 | 0 | 0 |
| 28、29、31 号及 Longbridge 只读相关回归 | 38 | 0 | 0 |
| 合计 | 134 | 0 | 0 |

- 50 只合成标的默认选出 40 只，同时验证配置边界 30、50，价格及成交额等号、同额排序、缺日、迟到日线、日线冲突、近似成交额及盘前名单不受当日最终成交额或未来修订影响。逐日名单缺日不沿用，未到可见时间的成员不提前泄漏。
- 新成员以历史分钟缓存完成预热后产生两只同批候选，反转行情到达顺序，完整结果和名次一致。额外核验排序四个键、未预热阻断、退池持仓和挂单、半日市 14 批、正常日 26 批、全批缺失、等待期内迟到及超时后的前缀一致性。工程夹具不作为收益样本。
- 本地 28 号分类名单及日线缓存抽检 2026-12-04。截止 2026-12-03 21:00 UTC，59 只中排除 15 只 ETF，44 只股票选出 40 只，另 4 只排在上限外。入选股均使用原成交额字段。固定名单存在幸存者偏差。
- 本地五股名单加 SPY 扫描同日，14:45 至 21:00 UTC 共 26 批，0 候选。AMZN.US、TSLA.US 均缺当日完整信号线。最后一批 AAPL.US、MSFT.US、NVDA.US、SPY.US 分别可引用 13、19、23、12 根高周期，未达到 200 根。该分钟缓存由其他研究按需采集，不能用于正式动态选股结论。

### 未验证与下一步

尚缺可靠的逐日历史普通股成员、当时可见时间及完整连续的多股分钟历史。简写名单的普通股类型由提供方声明，无可见时间的逐日名单假设前收盘已知。未独立验证源端时延、复权标记、公司行动完整性或证券分类。未运行全仓或跨平台测试。所选回归仍有 AnyIO、SQLAlchemy 两条既有弃用警告。未读取授权或真实账户，未连接券商，真实及模拟券商订单均为 0。

阶段 05 结束时的下一步为阶段 06，实际验收见下节。

## 阶段 06 · 共享账本、撮合与退出

### 实际交付

- 新增 `ledger.py`、`execution.py`、`backtest.py`。修改 `scan.py`、`cli.py`、`README.md` 和本文件。新增 `tests/test_asm_pro_us_backtest.py`。将 `tests/test_asm_pro_us_universe.py` 中的既有预热夹具提取为两阶段共用函数。未修改既有策略、框架、预设参数或依赖。
- `backtest` 使用 enhanced 配置，复用前五阶段的 XNYS 时钟、未复权分钟缓存、公司行动、按日成员、预热、评分、同批排名及净 RR 复核。一个本地美元账本按同批净值分配，逐笔冻结购买力、计划风险和名额。入场成交均价只随该笔订单的实际回报更新。保留入场、退出订单和事件编号，重复回报幂等，冲突、超卖及跨策略回报被拒绝。
- 先处理已经生效的保护、上一分钟闭合估值及日亏损锁，再评估已闭合信号、更新跟踪和分配。下一分钟的开盘报价与前一收盘即使时间戳相同也分事件处理。首个报价只能减量或拒绝，额外测试了延迟一分钟、最低佣金、成交量约束及滑点超预算后在下一可交易开盘减量。
- 部分入场先按实际数量保护，开始退出时取消未买余量。两次止盈各按原始实际成交量的三分之一向下取整，余量保留。首笔止盈后从下一执行事件保本，使用已闭合的十根高点与 1.2 ATR 单向更新。保留评分、反向、跳空、跨日和日内对照退出。缺报价保留原估值并暂停新增风险，收盘过期买单，未完成退出继续保留。
- 复查中将已冻结的第一目标与动态止损分开记录，拆股叠加除息后按价格规则调整目标。另将滑点后的超额股数按实际风险和市值计算，保留已发生的成交。空方原始信号作为诊断输出，不开空仓。

### 实际运行与结果

使用仓库原有 Windows 虚拟环境。输出文件仅新建，重复运行时需替换输出文件名。

```powershell
.\.venv\Scripts\python.exe -B -m unittest tests.test_asm_pro_us tests.test_asm_pro_us_market tests.test_asm_pro_us_original tests.test_asm_pro_us_enhanced tests.test_asm_pro_us_universe tests.test_asm_pro_us_backtest -v
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/examples/test_supertrend_adaptive_pullback.py tests/test_anchored_session_vwap.py tests/infrastructure/test_longbridge.py::test_http_client_cannot_start_streams_or_create_trade_context tests/infrastructure/test_longbridge.py::test_readonly_blocks_submit_and_cancel tests/infrastructure/test_longbridge.py::test_calendar_handles_holidays_half_days_and_dst tests/examples/test_supertrend_adaptive_hk.py::test_hk_regular_lunch_and_early_close tests/examples/test_supertrend_adaptive_hk.py::test_hk_only_closed_candles_and_only_continuous_session tests/test_apex_signal_matrix_pro.py::TestApexSignalMatrixPro::test_pivots_and_high_timeframe_are_prefix_invariant tests/test_apex_signal_matrix_pro.py::TestApexSignalMatrixPro::test_confirmation_cooldown_and_reversal_trail
.\.venv\Scripts\python.exe -B examples/algorithm_examples/strategies_showcase/32_asm_pro_us/cli.py backtest --daily examples/algorithm_examples/strategies_showcase/28_anchored_session_vwap/resources/three-month-2026-12-04/history/Day --trade-date 2026-12-04 --symbols AAPL.US MSFT.US NVDA.US TSLA.US AMZN.US --bars examples/algorithm_examples/strategies_showcase/28_anchored_session_vwap/resources/three-month-2026-12-04/minutes.parquet --timestamp start --start 2026-11-01 --output examples/algorithm_examples/strategies_showcase/32_asm_pro_us/resources/stage06/five-stocks-2026-12-04.json
```

| 最终验收 | 通过 | 失败 | 跳过 |
|---|---:|---:|---:|
| 阶段 01–05 | 96 | 0 | 0 |
| 阶段 06 新增 | 33 | 0 | 0 |
| 28、29、31 号及 Longbridge 只读相关回归 | 38 | 0 | 0 |
| 合计 | 167 | 0 | 0 |

| 工程验收 | 已核对结果 |
|---|---|
| 1 bp、100,000 美元、E=100、S=98、T=104 | D=2.0198、U=3.9796、净 RR 约 1.970294，冻结 148 股、14,801.48 美元及 298.9304 美元风险 |
| T=102、报价 100.50、报价 100.10 | 前两种拒绝，第三种降至 141 股。延迟后的较低报价不能恢复上限 |
| 4 个名额已占用 | 同刻只接收排名更高的候选，调换输入顺序不改变结果。部分买入和该笔余单只占一个名额 |
| 分批兑现 | 148 股以 100 入场，102 卖 49 股、104 卖 49 股，50 股尾仓跟踪。独立逐笔核对手续费、现金、持股以及净值 |
| 同分钟低 97 高 103、开 100 | 先按已生效的 98 止损，无止盈。跨日跳空跌至 93 时按 93 再扣成本 |
| 前收 100,000，盘中 98,500 后反弹至 99,000 | 首次触线撤销待买，反弹仍锁定，保留保护，下一交易日按昨收重置 |
| 拆股、除息与支付 | 148 股拆成 296 股，除息应收 148 美元，支付前不增加现金，卖完后仍可按期收款。累计费用 2.96 美元，支付后现金及净值均为 100,145.04 美元 |
| 时序及异常 | 13:30 和 13:45 高周期边界、开盘代理隔离分钟终值、迟到及超时、同根禁补、停牌与缺报价、半日市、部分成交、重复及冲突回报、零数量、费用上升、策略隔离均有覆盖 |

完整预热的合成历史通过阶段 05 的真实选股、评分和排名函数，产生两个同批候选并触发本地买入和卖出。测试逐笔重算余额，合成行情只用作工程夹具。所选回归仍有 AnyIO、SQLAlchemy 两条既有弃用警告。

### 本地数据及未验证事项

- 28 号本地缓存五只股票加 SPY，2026-12-04 共 26 批，52 个标的时段缺少完整信号线，0 候选、0 成交，费用 0，期末净值 100,000 美元。已保存 `resources/stage06/five-stocks-2026-12-04.json`，位于 Git 忽略目录。固定名单、缺分钟与预热不足限制了验证范围。
- 开盘价为理想化可成交报价代理，按时分钟的 Open 单独投影。分钟内真实先后、传输延迟、成交队列、收费表和无报价退市清算仍未验证。尚缺足量连续多股行情及可靠逐日成员，未核实复权标签或公司行动覆盖范围，不能据此判断收益。未运行全仓或跨平台测试。
- 本轮仅离线本地撮合，未读取授权、连接券商或发送真实及模拟券商委托。阶段 07 未开始。下一轮核对 IAF 扩展点并接入长桥只读行情，沿用同一策略核心。

## 阶段 07 · IAF 和长桥只读行情

2026-12-14 完成代码与离线验收。已使用已有授权抽检历史行情。未读取账户或调用任何真实、模拟券商交易写接口。未改策略参数、阶段 06 执行规则、其他策略、IAF 或依赖。

### 文件与实际接入

- 新增 `quotes.py`、`fetch.py`、`watch.py` 和仓库根目录下的 `tests/test_asm_pro_us_quotes.py`。更新 `cli.py`、`market.py`、`README.md`、本文件。行情分片在 Git 忽略的 `resources/raw/XNYS.regular/1m-start`，不提交授权或缓存。
- 核对本地 `LongbridgeOAuthCredential(client_id=None)`、`LongbridgeClient(credential=None, *, paper=True, trading_enabled=False, quote_transport="ws", on_open_url=..., yahoo_warmup=False)`、`LongbridgeOHLCVDataProvider(client=None, include_incomplete=False, **kwargs)`。默认离线。仅显式选择长桥时按需取用 SDK 缓存。禁用交互授权、交易上下文和 Yahoo 回退。
- 核对 31 号 `available_chunks(sessions, local, source_minutes)` 与 `fill_history(client, sessions, existing, directory, source_minutes=1)`。沿用共享正盘分桶、长桥行情请求和 0.55 秒节流。ASM 需要逐条核对冲突、到达时间和停牌，历史端按日读取 HTTP 原始记录，在去重前对账。先复核本地缓存和外部输入，仅对有缺口的交易日核对长桥日历并请求未复权 1 分钟正盘数据。原子写分片，冲突不替换，未收盘日拒绝补数。
- `App.add_task` 接受 `Task` 实例，`EventLoopService` 按调度调用 `run(context)`。CLI 与 IAF 使用同一 `WatchTask`，实时端通过框架的 `get_data()` 读取 WS 已确认分钟，限制在冻结池、持仓、待处理标的及 SPY。与离线扫描共享 `MarketStream`、`Enhanced.evaluate_batch`、`freeze`、`scan_batch`。IAF 默认回测评估器不保证本任务的跳空、同分钟止损优先和部分成交顺序，继续使用阶段 06 的本地执行与共享账本。观察任务不进行撮合。
- 复查发现历史分片显式写入分钟结束时刻后，审计会丢失“假设可见”提示。已让分片保留 `assumed_at_close` 和 `assumed_raw`，补记本轮三份分片的时间来源并逐条确认行情内容未变。相同成交内容有实测时间时优先保留实测时间。观察时显式输入快照独立回放，在线不回填本日历史文件，已闭合数据按读完时刻入流。迟到线不改写原批次或追发信号。

### 命令与结果

Windows PowerShell，在仓库根目录执行。先以假客户端验证 SPY、QQQ、AAPL、MSFT 和交易保护，再抽检真实历史行情。测试中命中交易上下文、下单、撤单或改单会立即失败。

```powershell
.\.venv\Scripts\python.exe -B -m unittest tests.test_asm_pro_us_quotes -v
.\.venv\Scripts\python.exe -B -m unittest tests.test_asm_pro_us tests.test_asm_pro_us_market tests.test_asm_pro_us_original tests.test_asm_pro_us_enhanced tests.test_asm_pro_us_universe tests.test_asm_pro_us_backtest tests.test_asm_pro_us_quotes -v
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/examples/test_supertrend_adaptive_pullback.py tests/test_anchored_session_vwap.py tests/infrastructure/test_longbridge.py::test_http_client_cannot_start_streams_or_create_trade_context tests/infrastructure/test_longbridge.py::test_readonly_blocks_submit_and_cancel tests/infrastructure/test_longbridge.py::test_calendar_handles_holidays_half_days_and_dst tests/examples/test_supertrend_adaptive_hk.py::test_hk_regular_lunch_and_early_close tests/examples/test_supertrend_adaptive_hk.py::test_hk_only_closed_candles_and_only_continuous_session tests/test_apex_signal_matrix_pro.py::TestApexSignalMatrixPro::test_pivots_and_high_timeframe_are_prefix_invariant tests/test_apex_signal_matrix_pro.py::TestApexSignalMatrixPro::test_confirmation_cooldown_and_reversal_trail tests/infrastructure/test_longbridge_streaming.py
.\.venv\Scripts\python.exe -B examples/algorithm_examples/strategies_showcase/32_asm_pro_us/cli.py fetch --source longbridge --env examples/algorithm_examples/strategies_showcase/32_asm_pro_us/.env --symbols SPY.US QQQ.US AAPL.US --start 2026-12-11 --end 2026-12-11
.\.venv\Scripts\python.exe -B examples/algorithm_examples/strategies_showcase/32_asm_pro_us/cli.py fetch --symbols SPY.US QQQ.US AAPL.US --start 2026-12-11 --end 2026-12-11
.\.venv\Scripts\python.exe -B examples/algorithm_examples/strategies_showcase/32_asm_pro_us/cli.py data-audit --timestamp start --bars examples/algorithm_examples/strategies_showcase/32_asm_pro_us/resources/raw/XNYS.regular/1m-start/SPY.US/2026-12-11.parquet examples/algorithm_examples/strategies_showcase/32_asm_pro_us/resources/raw/XNYS.regular/1m-start/QQQ.US/2026-12-11.parquet examples/algorithm_examples/strategies_showcase/32_asm_pro_us/resources/raw/XNYS.regular/1m-start/AAPL.US/2026-12-11.parquet
.\.venv\Scripts\python.exe -B examples/algorithm_examples/strategies_showcase/32_asm_pro_us/cli.py watch --daily examples/algorithm_examples/strategies_showcase/28_anchored_session_vwap/resources/three-month-2026-12-04/history/Day --trade-date 2026-12-04 --symbols AAPL.US MSFT.US NVDA.US TSLA.US AMZN.US --bars examples/algorithm_examples/strategies_showcase/28_anchored_session_vwap/resources/three-month-2026-12-04/minutes.parquet --timestamp start --start 2026-11-01 --at 2026-12-04T13:45:00-05:00
```

| 验收 | 结果 |
|---|---|
| 阶段 01–07 单元测试 | 145 通过，0 失败，0 跳过。含本阶段 16 项。合成数据仅验证工程行为 |
| 相关 pytest 回归 | 102 通过，0 失败，0 跳过。AnyIO 和 SQLAlchemy 各 1 条既有弃用警告 |
| 模拟行情与时序 | 半日市 210 根、盘前禁订阅、名单范围、缺口续传、停牌与冲突、节流退避、错误脱敏、闭合与延迟、显式快照隔离、时钟回退、逐批与离线扫描前缀一致 |
| 长桥 HTTP 历史 | 2026-12-11，AAPL.US、QQQ.US、SPY.US 各 390/390 根，缺失、重复、冲突和无效均为 0。离线复查各命中 390 根，新增 0 |
| 独立 data-audit | 每只 26 根 15 分钟、2 根 240 分钟含 1 根短尾、1 根日线。各 390 根假定分钟结束可见，未提供公司行动，预热就绪 0 次 |
| 本地 watch | 28 号固定名单缓存，2026-12-04 美东 13:45 截止，17 批、0 候选。AAPL、MSFT、NVDA、SPY 各 255/255，AMZN、TSLA 各缺 255 根，未填补 |

### 尚未验证及下一步

抽检时美股休市，实际 WS 权限、确认延迟、连续订阅、断线重连及完整 IAF 进程调度尚未实测。已用模拟客户端调用真实 IAF 行情提供器和任务回调。真实轮询常晚于收盘，按准时规则可能整批无候选。HTTP 历史无法证明原始发布时刻和后续修订情况。单日抽检无法验证完整预热、历史动态成员、公司行动覆盖或策略收益。未运行全仓及跨平台测试。本次停止在阶段 07。下一步为阶段 08，先记录研究方案和数据边界，再做可复现对照与样本外研究。

## 阶段 08 · 回测对照与样本外研究

2026-12-14 完成代码和离线工程验收。已按[预登记方案](docs/RESEARCH_PLAN.md)跑完本地数据的研究矩阵，详细证据见[结果及局限](docs/RESEARCH_RESULTS.md)。没有可证实的未见留出样本。研究结果尚不足以评价策略的实际收益或优势。

### 文件与实现

- 新增 `research.py`、`research_data.py`、`research_models.py`、`research_stats.py`、`RESEARCH_PLAN.md`、`RESEARCH_RESULTS.md` 及仓库根目录下的 `tests/test_asm_pro_us_research.py`。更新 `cli.py`、`events.py`、`original.py`、`enhanced.py`、`execution.py`、`README.md` 与本文件。未改配置文件、框架、依赖或其他策略，保留原工作树改动。
- `research` 默认且仅支持本地输入。复用正盘事件流、原版与增强版因子、候选门槛、选股、排名、意图、风控、订单状态机、费用及公司行动。新增对照周期、提醒冷却与分批执行开关。原入口仍用 15/240 分钟和原有默认值。31 号研究脚本的选参流程、行业限制及按原策略定义的绩效口径不适用于本轮。
- 训练、时间验证分别建账，隔离期不产生跨边界的持仓或意图。按可见时间计算两套趋势引用，预热小时数据严格早于分钟区间。观察当前分钟开盘时只能读取 Open。只在完整平仓后计算单笔净损益和 R，分批合并记账，应收股息不重复入账。未平仓计入期末净值。策略平均仓位按正盘分钟加权，被动基准以日收盘仓位汇总。
- 每项主动模型实跑四档成本、两档入场延迟和两种持仓方式。主周期额外运行完整模型的两个单侧风险邻域点。止盈、排序各自开关与两者同时开启分列。按连续交易日块重抽样，比较已配对的日收益差。收益不用于选择参数或日期。

### 实际命令与验收

在 Windows PowerShell 仓库根目录执行。首次矩阵使用相同参数写入 `r1.jsonl`。首次新增测试中 6 项因内存夹具没有行情质量计数而出错，已兼容空计数。复跑时 1 项费用断言因浮点尾差失败，改为近似比较，未改变费用模型。复查还修正了盈利不足三笔时误删亏损交易的统计，新增测试后重跑全部矩阵，以下为最终命令。

```powershell
.\.venv\Scripts\python.exe -B -m unittest tests.test_asm_pro_us tests.test_asm_pro_us_market tests.test_asm_pro_us_original tests.test_asm_pro_us_enhanced tests.test_asm_pro_us_universe tests.test_asm_pro_us_backtest tests.test_asm_pro_us_quotes tests.test_asm_pro_us_research -v
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/examples/test_supertrend_adaptive_pullback.py tests/test_anchored_session_vwap.py tests/infrastructure/test_longbridge.py::test_http_client_cannot_start_streams_or_create_trade_context tests/infrastructure/test_longbridge.py::test_readonly_blocks_submit_and_cancel tests/infrastructure/test_longbridge.py::test_calendar_handles_holidays_half_days_and_dst tests/examples/test_supertrend_adaptive_hk.py::test_hk_regular_lunch_and_early_close tests/examples/test_supertrend_adaptive_hk.py::test_hk_only_closed_candles_and_only_continuous_session tests/test_apex_signal_matrix_pro.py::TestApexSignalMatrixPro::test_pivots_and_high_timeframe_are_prefix_invariant tests/test_apex_signal_matrix_pro.py::TestApexSignalMatrixPro::test_confirmation_cooldown_and_reversal_trail tests/infrastructure/test_longbridge_streaming.py
.\.venv\Scripts\python.exe -B examples/algorithm_examples/strategies_showcase/32_asm_pro_us/cli.py research --bars examples/algorithm_examples/strategies_showcase/31_supertrend_rsi_adaptive/resources/etf-history/minutes-through-2026-12-08.parquet --timestamp start --hourly examples/algorithm_examples/strategies_showcase/31_supertrend_rsi_adaptive/resources/stocks-history/hourly.parquet --hourly-start 2026-03-02 --start 2026-09-08 --trade-date 2026-10-20 --train-end 2026-11-09 --validation 2026-11-17 --end 2026-12-04 --actions examples/algorithm_examples/strategies_showcase/31_supertrend_rsi_adaptive/research_inputs/corporate_actions.csv --stocks examples/algorithm_examples/strategies_showcase/28_anchored_session_vwap/resources/three-month-2026-12-04/minutes.parquet --daily examples/algorithm_examples/strategies_showcase/28_anchored_session_vwap/resources/three-month-2026-12-04/history/Day --membership examples/algorithm_examples/strategies_showcase/28_anchored_session_vwap/resources/three-month-2026-12-04/universe.csv --types examples/algorithm_examples/strategies_showcase/28_anchored_session_vwap/universe_candidates.csv --symbols AAPL.US AMD.US AMZN.US GOOGL.US META.US MSFT.US NVDA.US PLTR.US TSLA.US --output examples/algorithm_examples/strategies_showcase/32_asm_pro_us/resources/stage08/r1-verified.jsonl
```

| 验收 | 结果 |
|---|---|
| 阶段 01–08 单元测试 | 161 通过，0 失败，0 跳过，含本阶段 16 项。开发前基线 145 项通过 |
| 相关策略和 Longbridge 回归 | 102 通过，0 失败，0 跳过，AnyIO 和 SQLAlchemy 仍各有一条既有弃用警告 |
| 时序和账本 | 预热边界、半日市、未来前缀、逐日名单、隔离、滞后仓位、成本复算、分批及除权、无成交、移动块配对均有测试。确定性完整预热多股用例与阶段 06 逐事件和现金持仓快照一致 |
| 真实缓存 | SPY 原指标内部一致性 1,626 根。3 个周期 × 3 种账户 × 2 段 × 4 档费用 × 2 档延迟 × 2 种持仓，共 288 个情景。11 项主动模型加 12 次额外风险邻域，共 3,180 次主动回放 |

### 未验证与下一步

本地行情和研究结果文件位于 Git 忽略目录。实际覆盖范围受分钟缺口和历史母池限制，未独立验证历史成员、行情首发时延、公司行动完整性、TradingView 外部真值或真实收费表。没有正式样本外结论。未执行全仓或跨平台测试，未访问券商或执行任何真实或模拟券商订单。阶段 09 尚未开始，下一轮再处理本地模拟、状态持久化、重启恢复及交付验收。

## 阶段 09 · 本地模拟、恢复与交付

### 实际文件与实现

- 新增 `replay.py`、`paper.py`、`shadow.py`。沿用本地 SQLite 独占写事务。按策略、账本、标的、信号时点、意图类型和分批序号去重。记录版本配置、已消费行情摘要、最后事件、账户及风险锁、持仓止损、订单与部分成交回报、冷却和等待批次。恢复时从同一历史重建并逐事件核对，核验旧边界后只追加新事件。
- 修改 `events.py`、`scan.py`、`backtest.py`、`cli.py`，新增 `replay`、`paper-local` 和只读影子入口。共用信号与回测状态机，分离收盘与开盘，并修复分钟内截断时已可见开盘代理丢失的问题。
- 修改 `ledger.py`、`execution.py`，处理同信号重复入场、旧买单与退出冲突、无报价时入场超时。修改 `quotes.py`、`watch.py`，共用只读接收逻辑，过滤异常交易状态、过期、未来和委托前的报价。未修改策略参数。
- 新增仓库根目录下的 `tests/test_asm_pro_us_paper.py` 和策略目录下的 [ACCEPTANCE_REPORT.md](docs/ACCEPTANCE_REPORT.md)，更新 [README.md](README.md) 与本文件。已确认 `resources/stage09/` 下的 JSON 和数据库受 Git 忽略。保留其他修改，未暂存或提交。

### 实际命令

从仓库根目录使用现有虚拟环境运行。下列历史命令为最终核对组，最后一条命令连续执行两次。此前也用 `pilot.json` 和账本 `pilot` 做过同样检查。复现实验请另选全新的 JSON 和账本名。

```powershell
.\.venv\Scripts\python.exe -B -m unittest tests.test_asm_pro_us tests.test_asm_pro_us_market tests.test_asm_pro_us_original tests.test_asm_pro_us_enhanced tests.test_asm_pro_us_universe tests.test_asm_pro_us_backtest tests.test_asm_pro_us_quotes tests.test_asm_pro_us_research -v
.\.venv\Scripts\python.exe -B -m unittest tests.test_asm_pro_us_paper -v
.\.venv\Scripts\python.exe -B -m unittest tests.test_asm_pro_us tests.test_asm_pro_us_market tests.test_asm_pro_us_original tests.test_asm_pro_us_enhanced tests.test_asm_pro_us_universe tests.test_asm_pro_us_backtest tests.test_asm_pro_us_quotes tests.test_asm_pro_us_research tests.test_asm_pro_us_paper -v
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/examples/test_supertrend_adaptive_pullback.py tests/test_anchored_session_vwap.py tests/infrastructure/test_longbridge.py::test_http_client_cannot_start_streams_or_create_trade_context tests/infrastructure/test_longbridge.py::test_readonly_blocks_submit_and_cancel tests/infrastructure/test_longbridge.py::test_calendar_handles_holidays_half_days_and_dst tests/examples/test_supertrend_adaptive_hk.py::test_hk_regular_lunch_and_early_close tests/examples/test_supertrend_adaptive_hk.py::test_hk_only_closed_candles_and_only_continuous_session tests/test_apex_signal_matrix_pro.py::TestApexSignalMatrixPro::test_pivots_and_high_timeframe_are_prefix_invariant tests/test_apex_signal_matrix_pro.py::TestApexSignalMatrixPro::test_confirmation_cooldown_and_reversal_trail tests/infrastructure/test_longbridge_streaming.py
.\.venv\Scripts\python.exe -B examples/algorithm_examples/strategies_showcase/32_asm_pro_us/cli.py replay --daily examples/algorithm_examples/strategies_showcase/28_anchored_session_vwap/resources/three-month-2026-12-04/history/Day --trade-date 2026-12-04 --symbols AAPL.US MSFT.US NVDA.US TSLA.US AMZN.US --bars examples/algorithm_examples/strategies_showcase/28_anchored_session_vwap/resources/three-month-2026-12-04/minutes.parquet --timestamp start --start 2026-11-01 --output examples/algorithm_examples/strategies_showcase/32_asm_pro_us/resources/stage09/verification.json
.\.venv\Scripts\python.exe -B examples/algorithm_examples/strategies_showcase/32_asm_pro_us/cli.py paper-local --daily examples/algorithm_examples/strategies_showcase/28_anchored_session_vwap/resources/three-month-2026-12-04/history/Day --trade-date 2026-12-04 --symbols AAPL.US MSFT.US NVDA.US TSLA.US AMZN.US --bars examples/algorithm_examples/strategies_showcase/28_anchored_session_vwap/resources/three-month-2026-12-04/minutes.parquet --timestamp start --start 2026-11-01 --db examples/algorithm_examples/strategies_showcase/32_asm_pro_us/resources/stage09/pilot.sqlite3 --account verification --at 2026-12-04T13:30:00-05:00
.\.venv\Scripts\python.exe -B examples/algorithm_examples/strategies_showcase/32_asm_pro_us/cli.py paper-local --daily examples/algorithm_examples/strategies_showcase/28_anchored_session_vwap/resources/three-month-2026-12-04/history/Day --trade-date 2026-12-04 --symbols AAPL.US MSFT.US NVDA.US TSLA.US AMZN.US --bars examples/algorithm_examples/strategies_showcase/28_anchored_session_vwap/resources/three-month-2026-12-04/minutes.parquet --timestamp start --start 2026-11-01 --db examples/algorithm_examples/strategies_showcase/32_asm_pro_us/resources/stage09/pilot.sqlite3 --account verification
```

### 验收与未验证事项

| 项目 | 结果 |
|---|---|
| 阶段 01–08 开发前基线 | 161 通过，0 失败，0 跳过 |
| 阶段 09 与全部 ASM 测试 | 初次单独运行 15 项，新增断线超时和停牌保护后共 17 项。最终 01–09 合计 178 通过，0 失败，0 跳过，116.966 秒 |
| 相关策略和 Longbridge 回归 | 102 通过，0 失败，0 跳过，8.20 秒。AnyIO 和 SQLAlchemy 各一条既有弃用警告 |
| 本地历史工程验收 | 2026-12-04 五股与 SPY 共 26 批，781 个逐事件摘要一致，首处差异为空。重启先提交 481 个事件，再追加 300 个，第三次新增事件及委托均为 0。完整摘要为 `a1d26c018cb7e3acc4307039e4cf0940187a697b6d31e7d7ec6b083ee6958d0f` |
| 成交及故障工程验收 | 确定性合成行情覆盖完整预热、资金排序、部分成交、重复事件、旧单冲突、拒单、超时、回滚、并发、修订、半日市与跨日风险锁。只读替身验证断线补数和报价时序。券商委托为 0 |

历史抽检中 AMZN、TSLA 共 52 个标的批次在截止时不可见，预热不足，实际候选与成交均为 0。固定名单存在幸存者偏差，缺公司行动文件。未检验盘中真实只读行情、长时多股负载、完整预热后的真实成交样本、物理断电、全仓测试和跨平台运行。未来数据、成交可见性、资金、公司行动及幂等复查详见中文验收报告。

### 下一步

文档内 01–09 的代码及离线验收均已完成。本轮停在本地模拟。后续仅在收到新指令后继续核验未完成的真实数据项目。

## 2026-12-14 · 阶段 09 后追加的长桥券商模拟运行

用户另行授权仅 ASM 在长桥模拟账户内自动下单和撤单，使用本策略目录 OAuth 配置。策略资金上限 100,000 USD，并受券商可用美元限制。沿用隔夜策略，运行范围仅当日正盘。增加模拟盘专用的收盘确认窗口，收齐或最晚 10 秒截止，按决策之后的可见报价复核，历史与影子入口仍保持原时序。

- 新增 `broker_data.py`、`broker_signals.py`、`broker_orders.py`、`broker_paper.py` 及 `tests/test_asm_pro_us_broker.py`，修改 `quotes.py`、`original.py`、`enhanced.py`、`scan.py` 和文档。复用 IAF 模拟环境、订单执行器、提交标记、推送缓存、金额与成交回报转换、运行目录锁和策略共享账本。未启用实盘。
- 使用 28 号固定母池中 44 只普通股，前 20 个完整交易日选取 40 只，另监控 SPY。盘前预检时有 2 只重叠外部持仓或未结订单，禁止接管。模拟美元可用额度覆盖预算。长桥与 XNYS 的当日正盘均为 14:30–21:00 UTC。
- 实测 41 个长桥行情订阅、41 个快照和 SPY 最新价读取成功。110 个交易日的正盘 15 分钟预热共发现 23 个异常或缺口，经分钟重聚合恢复 21 个。BA、FCX 各缺 1 根，不填补。各标的 218–219 根高周期线。预热数量不保证每批都满足滚动窗口。
- 原有 ASM 178 项、长桥模拟适配器 15 项、框架 Longbridge 100 项最终全部通过，0 失败、0 跳过。修复了首次测试发现的持仓恢复缺少代码的问题，框架测试有两条既有弃用警告。
- 仅盘前启动与行情、账户预检已核对。未验证正盘推送延迟、模拟交易实际接收及成交、隔夜后续管理和实际费用。未提供公司行动文件。盘前没有发单、撤单或修改任何券商委托。状态与停止操作见 [README](README.md)。

### 实际命令

```powershell
.\.venv\Scripts\python.exe -B examples/algorithm_examples/strategies_showcase/32_asm_pro_us/broker_data.py check
.\.venv\Scripts\python.exe -B examples/algorithm_examples/strategies_showcase/32_asm_pro_us/broker_data.py prepare --membership examples/algorithm_examples/strategies_showcase/28_anchored_session_vwap/universe_candidates.csv
.\.venv\Scripts\python.exe -B examples/algorithm_examples/strategies_showcase/32_asm_pro_us/broker_paper.py --day 2026-12-14
.\.venv\Scripts\python.exe -B -m unittest tests.test_asm_pro_us tests.test_asm_pro_us_market tests.test_asm_pro_us_original tests.test_asm_pro_us_enhanced tests.test_asm_pro_us_universe tests.test_asm_pro_us_backtest tests.test_asm_pro_us_quotes tests.test_asm_pro_us_research tests.test_asm_pro_us_paper -v
.\.venv\Scripts\python.exe -B -m unittest tests.test_asm_pro_us_broker -v
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/infrastructure/test_longbridge.py tests/infrastructure/test_longbridge_streaming.py
# 后台进程通过 Start-Process 隐藏窗口启动，以下是对应的 Python 运行参数
.\.venv\Scripts\python.exe -B -u examples/algorithm_examples/strategies_showcase/32_asm_pro_us/broker_paper.py --day 2026-12-14 --authorize-asm-paper
```

北京时间 16:05:33 启动，16:07:08 进入 `waiting`，Python PID 为 20196。当前状态以 `resources/longbridge-paper/2026-12-14/health.json` 与进程心跳为准。盘前写开关关闭。计划北京时间 22:25 开始持续订阅，22:30 至次日 05:00 仅管理 ASM 模拟委托。运行依赖本机保持开机、联网和唤醒，收盘后不自动接续下一交易日。

## 2026-12-15 · 模拟盘分钟来源与修订处理

12 月 14 日美东正盘已收盘，25 批决策，候选、委托、持仓均为 0。旧配置显式选择 Realtime，回调已筛选确认事件。旧档没有逐条来源，无法断定冲突由推送模式引起。

- `quotes.py`、`broker_data.py` 和框架 `infrastructure/longbridge/__init__.py` 将 ASM 配置传至 OAuth 的 K 线推送模式参数。离线读取本机配置为 `confirmed`，用 SDK 替身核对枚举。框架默认仍为 `realtime`。
- `market.py`、`events.py`、`broker_paper.py` 记录确认推送、缓存补数、首条来源及修订字段。仅对有来源的模拟盘分钟放行价量完全相同且成交额差满足绝对及相对上限的尾差，保留原始值和可见时间。旧档原样恢复时仍严格判重。详见 [README](README.md#核对长桥分钟行情)。
- 以 110 日预热及当日 15,968 条历史观测在内存中调用 `build` 和 `Signals.advance`。仅为比较判定规则，将旧档观测统一临时标为确认推送，未改写文件。对比 25 批原始结果，仅 GS 的 12 批结果有差异。冲突分钟从 12 降至 11，缺线标的批次从 7 降至 6，`spy_stale` 从 63 降至 54，候选仍为 0。GS 的成交额差为 0.018 美元。其余 6 股仍有真实价量差异。
- `tests/test_asm_pro_us_broker.py` 新增 7 项离线测试。全部 ASM 和相关长桥回归 300 项通过，79 个子测试通过，0 失败，2 条既有弃用警告（anyio 和 SQLAlchemy）。

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/test_asm_pro_us.py tests/test_asm_pro_us_backtest.py tests/test_asm_pro_us_broker.py tests/test_asm_pro_us_enhanced.py tests/test_asm_pro_us_original.py tests/test_asm_pro_us_paper.py tests/test_asm_pro_us_research.py tests/test_asm_pro_us_universe.py tests/test_asm_pro_us_market.py tests/test_asm_pro_us_quotes.py tests/infrastructure/test_longbridge.py tests/infrastructure/test_longbridge_streaming.py
```

未连接券商，未发单或撤单。下一交易日待核验确认模式下的实际推送延迟、缓存修订来源与冲突频率。旧日志无法验证切换推送模式后的效果。

## 2026-12-15 · 扩容至 300 只母池、每日最多 150 只

- 根据用户指定的新规模，更新根目录开发文档、`config.py`、`configs/enhanced.json`、`configs/original.json`、README 及 HTML 讲义。原有 PDF 为扩容前版本。两套配置入选上限均为 150，组合仍最多 5 个仓位。
- 新增 ASM 独立的 `universe_candidates.csv`，保留 28 号全部 44 只普通股，按 README 中的规则从 2026-12-11 的 IVV 股票持仓补入 256 只。原始文件 SHA-256 为 `27c12b1cea38c5f213dce2b303bcb82055a90ec392af2f3ef48f8d3f07ac51b4`。固定名单只用于当前筛选与探索，保留幸存者偏差提示。
- `broker_data.py prepare` 默认读取新名单，复用原有 20 日筛选。日线有记录但不足窗口时只剔除该股，完全空响应、请求异常或日线冲突仍中止。快照保存选股依据及排除明细。`broker_signals.py` 恢复排名信息，只预热入选股票和 SPY。
- 长桥只读 HTTP 静态查询返回全部 300 个代码，均为 USMain、USD。SDK 静态对象无上市日期字段，未核实实际历史窗口、账户月度额度、当日入选名单或 151 路盘中负载。未访问交易账户，未启动模拟交易。
- 修改 `tests/test_asm_pro_us.py` 与 `tests/test_asm_pro_us_universe.py`。按上一节相同 pytest 命令执行，302 项通过，79 个子测试通过，0 失败，2 条既有弃用警告。合成数据验证完整母池、前 150 排名、当日成交额隔离、缺日排除、预热名单与快照恢复。原 50 选 40 用例显式指定旧上限。
- 下一步在实际盘前准备中核对 `selection.json` 的 `ordinary`、`limit`、入选数量和排除原因，并实测预热耗时及订阅覆盖。原配置的冻结快照不能直接用于新配置。

## 2026-12-15 · 长桥历史额度错误 301607 自动补数

- `quotes.py` 复用框架的 `history_quota_exhausted` 和 `yahoo_candles`，仅在历史请求明确返回 301607 后按美东年月与代码切换。其他代码、实时订阅、行情确认和券商执行继续使用原链路。增加 `requirements.txt` 中的 yfinance 依赖，使用方式见 [README](README.md#长桥历史-k-线额度用尽时自动补数)。
- `broker_data.py`、`broker_signals.py` 给日线、15 分钟线和分钟修复记录来源。早于 15 分钟保留范围的时段，用真实小时线按 XNYS 聚合 4 小时和日线。只按已闭合时段推进，不生成虚构的分钟或 15 分钟线。部分小时缺失时缩小范围补拉一次，未补足的窗口保留缺口。Yahoo 日成交额按收盘价乘成交量估算，快照提示价格口径风险。
- `fetch.py`、`market.py` 保存并读取分钟来源，已有分钟优先，历史数据的可见时间保留假设标记。`tests/test_asm_pro_us_quotes.py` 新增 8 个离线用例。ASM 与相关长桥回归 314 项通过，79 个子测试通过，0 失败，2 条既有依赖弃用警告。

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/test_asm_pro_us.py tests/test_asm_pro_us_backtest.py tests/test_asm_pro_us_broker.py tests/test_asm_pro_us_enhanced.py tests/test_asm_pro_us_original.py tests/test_asm_pro_us_paper.py tests/test_asm_pro_us_research.py tests/test_asm_pro_us_universe.py tests/test_asm_pro_us_market.py tests/test_asm_pro_us_quotes.py tests/infrastructure/test_longbridge.py tests/infrastructure/test_longbridge_streaming.py tests/infrastructure/test_longbridge_history_fallback.py
```

实测使用长桥错误替身和真实 yfinance 请求，在临时目录抽检 SPY.US。2026-11-13 至 12-11 获得 20 根日线，12-11 获得 390 根分钟线。2026-07-09 至 12-11 共 110 个交易日，首轮缺 6 根高周期线，增加小时缺口补拉后再次运行得到 1,028 根原生 15 分钟线、219 根完整高周期线和 110 根日线。没有真实触发长桥额度错误，未核验全池 Yahoo 负载、拆股口径与长桥的一致性。未启动券商交易。下一次真实额度切换时核对来源清单、缺口与预热覆盖。

## 2026-12-15 · 整理代码结构与统一 PowerShell 入口

- [PowerShell 快速开始](README.md#powershell-快速开始)给出仓库根目录命令。统一使用 `cli.py 命令 [参数]`，先写命令再写参数，按命令显示帮助并拒绝无关选项。保留原自检、预检、预热及单日模拟脚本。
- `paths.py` 集中管理默认路径。`diagnostics.py` 负责离线审计、信号导出和解释。`cli_workflows.py` 负责组合输出、回放、行情及本地模拟流程。`broker_history.py` 提取缓存和 301607 补数，解除预热准备与信号加载的相互依赖。未修改信号、时序、股票池、风控、资金或撮合规则。
- `broker_cli.py` 提供 `check`、`prepare`、`verify`、`run` 和 `status`。预热只创建行情连接。核验不接受交易授权参数。单日模拟运行要求日期和完整授权参数。本地状态默认读取最近日期的心跳，指定日期无文件时报错，不回退到其他日期。
- 使用上一节的离线回归命令，最终 319 项通过、89 个子测试通过，0 失败。两条既有依赖弃用警告来自 anyio 和 SQLAlchemy。新增测试覆盖自检隔离、帮助范围、快照选择、授权边界、预热异常时释放行情连接。
- 已在 PowerShell 运行 `--help`、`doctor`、`broker status` 和本地五股 `universe`。最近的心跳为美东 2026-12-14 的 `closed`，仅表示落盘记录。2026-12-04 的五股样本全部入选，选股截止为 2026-12-03 21:00 UTC，保留固定名单偏差警告。
- 本次未连接券商或提交、撤销任何订单。尚未通过新入口联网检验 300 只股票预热、盘中订阅和单日模拟交易。

## 2026-12-15 · 盘前准备进度

- `Invoke-AsmPro broker prepare` 默认显示中文进度，涵盖日历核对、日线采集、盘前选股、历史预热、分钟补缺及写入结果。显示阶段完成比例、耗时、标的、分片来源、301607 切换提示和缺口统计。详见[盘前准备进度](README.md#盘前准备进度)。
- 保留原有标准输出 JSON 和快照结构。新增 `--quiet` 关闭中文进度。处理失败时保留阶段和标的上下文，继续对异常原文脱敏。未调整策略参数、选股、历史回补或交易时序。
- 已用 PowerShell 检查 `broker prepare --help`。离线回归 321 项和 89 个子测试通过，0 失败，2 条既有依赖弃用警告。使用临时缓存和行情替身核对进度、301607 切换、缓存复用、静默输出及慢速分片场景。本次没有联网预热或下单。未实测全池联网耗时，单次阻塞请求期间无独立定时刷新。

## 2026-12-15 · 增强版 SPY 趋势过滤开关

- `configs/enhanced.json` 新增顶层布尔值 `spy_trend_filter`，当前为 `true`。`config.py` 兼容缺少该字段的旧配置。开启时沿用原哈希，关闭时绑定新哈希。切换时机及操作见 [README](README.md#spy-大盘趋势过滤)。
- `enhanced.py` 在增强版共用的候选判断中只切换 SPY 多头方向门槛。关闭后仍检查同批可见性、上一完整高周期对齐和 200 根预热。保留个股多头、风控、持仓保护和挂单管理。`research.py` 固定 R1 预登记对照。`doctor.py`、`broker_data.py` 和 `broker_paper.py` 显示配置状态。
- 已运行 `Invoke-AsmPro doctor` 对应的离线 CLI 和本文件 301607 补数一节的完整 pytest 命令。327 项、103 个子测试通过，0 失败，2 条既有依赖弃用警告。覆盖布尔类型、哈希兼容、SPY 偏弱和缺失、模拟盘 10 秒边界、个股趋势、快照重建、账本绑定及 R1 隔离。
- 本次未连接券商或下单，未验证关闭方向过滤后的实际交易表现。下次切换时应在新交易日盘前核对配置，重新准备快照并只读核验。

## 2026-12-15 · 修复模拟盘启动校验及增强版净 RR 配置

- 13:29 UTC 的失败发生在读取配置时。离线 `doctor` 复现 `Config` 将增强版门槛固定为 1.8 导致的校验错误，此前错误被归类成了 `provider_error`。用户确认保留 `min_rr=1.3` 和 `spy_trend_filter=false`。
- `config.py` 允许增强版将净 RR 设为有限正数，原版保持 1.2。`research.py` 将 R1 基准固定为净 RR 1.8 并按预登记模型使用 SPY 过滤。`doctor.py`、`broker_data.py`、`broker_paper.py` 显示运行门槛，盘前快照记录两项设置。`broker_signals.py` 区分快照校验失败。配置模型校验失败和快照不匹配分别报告 `invalid_config` 和 `invalid_selection`，附修复提示，不输出输入值或 SDK 异常原文。
- 已运行本文件 301607 补数一节的完整离线 pytest 命令，330 项、107 个子测试通过，0 失败，2 条既有依赖弃用警告。新增覆盖 1.3 临界值、实际报价复核、原版限制、R1 参数隔离及启动失败脱敏。原有手算回归继续使用 1.8 和 SPY 多头条件。
- 已备份当天失败记录及原有选股快照。运行 `doctor` 和 `broker prepare`，核对长桥日历后命中本地缓存 300 个日线、604 个预热及 156 个补缺分片。按新配置重建，哈希前缀 `4723a23b`，原有 150 只选股及排序不变，另监控 SPY。15 分钟线修复 117 根，余下 39 根缺口分布于 32 只股票，最晚为 11 月 30 日，SPY 无缺口。缺失行情继续按原规则处理。
- 两次执行 `Invoke-AsmPro broker verify --day 2026-12-15` 均通过配置校验和本地预热后发生长桥连接错误。独立的 `broker check` 曾成功返回账户摘要及交易日历匹配，之后再次失败。只读诊断定位到模拟账户查询，Windows 无凭据 HTTPS 检查也出现 TLS 握手失败，未确定根本网络原因。未更改网络或证书设置，未启用交易写入或提交、撤销订单。
- `broker_data.py` 和 `broker_paper.py` 现将启动时的账户读取、日历和订阅核验错误按阶段报告。交易写开关关闭时，账户启动检查复用既有只读瞬态重试，最多三次。追加重试和写入隔离测试后，最终离线回归 331 项、107 个子测试通过，0 失败，2 条既有依赖弃用警告。最后一次预检仍为 `stage=account`、`error=network`。连接稳定后先复测 `broker check`，再按美东交易日执行 `broker verify`。尚未通过 151 只标的全量订阅核验。
