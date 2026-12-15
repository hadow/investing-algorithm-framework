# ASM Pro 美股策略实施进度

更新于 2026-12-14。阶段 09 已完成。随后用户单独授权当日长桥模拟账户运行，最新状态见文末。原阶段验收缺口见[中文验收报告](ACCEPTANCE_REPORT.md)。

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

2026-12-14 完成代码和离线工程验收。已按[预登记方案](RESEARCH_PLAN.md)跑完本地数据的研究矩阵，详细证据见[结果及局限](RESEARCH_RESULTS.md)。没有可证实的未见留出样本。研究结果尚不足以评价策略的实际收益或优势。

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
- 新增仓库根目录下的 `tests/test_asm_pro_us_paper.py` 和策略目录下的 [ACCEPTANCE_REPORT.md](ACCEPTANCE_REPORT.md)，更新 [README.md](README.md) 与本文件。已确认 `resources/stage09/` 下的 JSON 和数据库受 Git 忽略。保留其他修改，未暂存或提交。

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
