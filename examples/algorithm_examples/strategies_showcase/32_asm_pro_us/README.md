# ASM Pro 美股多标的策略

初次阅读可从 [9 页中文讲义](output/pdf/ASM_Pro_US_Guide.pdf) 或 [离线互动版](ASM_Pro_US_Guide.html) 开始。第 6 页可以调整买入报价，比较净盈亏比、股数上限和拒绝原因。互动版下载后用浏览器打开，不连接券商。

阶段 01–09 已提供研究配置、离线自检、本地行情审计、多周期事件流、original 逐根指标、enhanced 候选解释、盘前选股、同步扫描、共享账本回测、只读行情、离线研究、逐条回放和可恢复的本地模拟。策略版本为 `1.0.0`，见[进度](IMPLEMENTATION_STATUS.md)和[验收报告](ACCEPTANCE_REPORT.md)。阶段 09 后另行授权的长桥模拟交易使用独立入口，无实盘模式。

## 从仓库根目录运行

使用已有项目虚拟环境。自检仅依赖 Python 3.10+ 和项目锁文件中的 Pydantic 2，无需 Longbridge SDK、授权、网络或行情文件。

**PowerShell**

```powershell
$s = 'examples/algorithm_examples/strategies_showcase/32_asm_pro_us'
.\.venv\Scripts\python.exe -B "$s/doctor.py"
.\.venv\Scripts\python.exe -B "$s/doctor.py" --config "$s/configs/original.json"
.\.venv\Scripts\python.exe -B -m unittest tests.test_asm_pro_us -v
```

**Bash（Linux 或 macOS）**

```bash
s='examples/algorithm_examples/strategies_showcase/32_asm_pro_us'
./.venv/bin/python -B "$s/doctor.py"
./.venv/bin/python -B "$s/doctor.py" --config "$s/configs/original.json"
./.venv/bin/python -B -m unittest tests.test_asm_pro_us -v
```

默认读取脚本旁的 [enhanced.json](configs/enhanced.json)。指定 [original.json](configs/original.json) 可检查原版。成功时向标准输出写一行 JSON，包含策略版本、分支、配置 SHA-256、时区、日历、数据模式和交易写入状态。配置或参数有误时退出码为 2，错误信息写入标准错误。

`data_mode` 只接受 `offline`。自检不导入券商客户端，不读取授权。输出中的 `trading_writes_enabled` 固定为 `false`，配置文件和命令行均无启用开关。

## 研究参数

| 参数 | 第一版预设 |
|---|---|
| 分支 | original 的 RR 门槛为 1.2，enhanced 的净 RR 门槛为 1.8 |
| 时段 | America/New_York，XNYS 正盘，执行 1m、信号 15m、趋势 240m、选股 1d |
| 权重 | 趋势 28%、动量 28%、结构 22%、参与度 10%、RR 12% |
| 股票池 | 昨收至少 10 美元，前 20 个完整交易日平均成交额至少 1 亿美元，默认 40 只，可设 30–50 只 |
| 基准 | SPY.US 为市场环境及独立基准，QQQ.US 为附加对照 |
| 资金 | 共享 100,000 USD，单笔风险 0.30%，单股上限 15%，最多 5 只，日亏损触发值 1.50% |
| 成本与持仓 | 单边 3 bp，允许隔夜，组合只做多，不融资、不加仓 |

`config.py` 中的 `load_config(path)` 返回只读的 `Config`。风险比例用小数，费用用基点。每个字段均必填，重复键、未知字段、非有限数和隐式字符串转换均被拒绝。五项权重必须为正且和为 1。风险上限只允许收紧。哈希根据校验后按键排序的 JSON 计算，文件路径、缩进和键顺序不参与计算。请同时记录策略版本与配置哈希。

这些参数用于冻结研究口径。日亏损阈值用于后续停止新增风险，不能保证最大损失。

## 阶段 02 · 本地数据审计

行情模块另需 [requirements.txt](requirements.txt) 中的日历和 Parquet 依赖，沿用 31 号示例版本。以下在仓库根目录执行，把 `bars` 替换为已有本地文件。两套配置的实际缓存复核命令见进度文件。

**PowerShell**

```powershell
$s = 'examples/algorithm_examples/strategies_showcase/32_asm_pro_us'
$bars = '本地分钟行情.parquet'
.\.venv\Scripts\python.exe -B "$s/cli.py" data-audit --timestamp start --bars $bars
.\.venv\Scripts\python.exe -B "$s/cli.py" data-audit --timestamp start --bars $bars --config "$s/configs/original.json"
.\.venv\Scripts\python.exe -B -m unittest tests.test_asm_pro_us tests.test_asm_pro_us_market -v
```

**Bash**

```bash
s='examples/algorithm_examples/strategies_showcase/32_asm_pro_us'
bars='本地分钟行情.parquet'
./.venv/bin/python -B "$s/cli.py" data-audit --timestamp start --bars "$bars"
./.venv/bin/python -B "$s/cli.py" data-audit --timestamp start --bars "$bars" --config "$s/configs/original.json"
./.venv/bin/python -B -m unittest tests.test_asm_pro_us tests.test_asm_pro_us_market -v
```

### 文件约定与审计输出

- `--bars` 可接一个或多个本地 CSV / Parquet。每行是未复权 1 分钟行情，含 Symbol、Datetime、Open、High、Low、Close、Volume，可选 Turnover、Halted、available_at、Adjustment。列名不区分大小写，支持 Symbol 和 Datetime 索引。显式 Adjustment 只接受 `raw`。缓存键区分标的、周期、复权口径、交易所时区、交易时段和时间戳语义。
- `--timestamp start` 表示 Datetime 是开盘时点，`end` 表示收盘时点。时间戳必须有时区，统一转为 UTC。缺少整列 available_at 则假定闭合即可见。审计分别统计假定可见时间和假定未复权的行数。显式提供的可见时间不得为空或早于收盘。
- `--symbols SPY.US QQQ.US` 指定预期标的，`--start YYYY-MM-DD --end YYYY-MM-DD` 以美东日期限定闭区间。省略时使用输入中出现的标的和日期范围，无法推断文件首尾之外的缺失。建议明确指定预期区间。
- `--actions` 指向 CSV，字段为 symbol、ex_date、split_ratio、cash_dividend、cash_in_lieu_price、pay_date。每标的每除权日最多一条。日期采用美东交易日，拆并比例为新股数除以原股数，股息按拆分后每股计。依赖输入已按生效日及时可得，缺漏或未核实的记录留有风险标记。
- 命令返回 JSON。每个标的单列缺分钟数、按日期缺口、重复、冲突、乱序、盘外、偏离分钟、非法值、停牌、零量、延迟、实际与计划短尾、各周期有效根数和预热情况。完整性以有效分钟计算，因此缺口包括停牌和冲突等不可用分钟。只把显式 Halted 记为停牌。返回 0 表示审计执行成功，仍需查看缺口与风险标记。

### 事件和因果边界

`read_history` 保留观测的到达时间。`MarketStream.feed` 按可见时点分组，`advance` 接受同一 UTC 时刻的完整批次。逐时推进，不得回写。只发闭合数据，同刻先发执行分钟，再发日线、240 分钟线、15 分钟线。缺任一源分钟则相应聚合不完整。迟到数据只能从到达时起用于历史窗口，错过信号收盘的 15 分钟线不补发决策。冲突使相关窗口退出后续引用，已发布对象保持不变。

| 美东信号区间 | enhanced 可见高周期 | original 可见高周期 |
|---|---|---|
| 13:15–13:30 | 前一交易日收盘段 | 前一交易日收盘段 |
| 13:30–13:45 | 当日 09:30–13:30 | 前一交易日收盘段 |
| 15:45–16:00 | 当日 09:30–13:30 | 当日 09:30–13:30 |

表格假设正常交易日、历史齐全且准时到达。enhanced 取信号开始时已闭合、在决策时可见的上一段。original 依据 [TradingView 历史合并时点说明](https://www.tradingview.com/pine-script-docs/concepts/other-timeframes-and-data/#lookahead)，在高周期结束时发布偏移一根的表达式。后续计算须使用 `DecisionInput.higher` 的截止点，缺失时不递补更早数据。

**收盘短尾进入后续高周期 EMA**。正常日 150 分钟尾段、半日市 210 分钟段均按一根完整的交易所时段计数，标记 `shortened=True`，不跨日拼接。阶段 02 只提供输入，不计算 EMA。

`MarketStream.warm_from_cache` 只消费给定时刻及以前可见的历史。`windows_ready` 检查至少 200 根已引用范围内的高周期、200 根信号线、前 20 个完整日线及 20 个此前同美东时段样本。半日市缺少的时段继续向前找。未就绪仍发出行情事件，后续仅阻止入场。实际指标有效性、RVOL 数值和交易条件由后续阶段检查。

`CloseEvent.raw` 始终保留未复权价格。`signal_history` 按当前已生效的拆并股和现金股息换算历史价格及数量。除权日开盘发生 `ActionEvent`，历史已发出的对象不回写。无行情时可用 `advance` 推进交易日时钟。`ActionState` 对持股、止损、待成交数量与价格执行单位换算，保留股息应收并通过 `settle` 返回到期现金增量。支付日未知则不提前支付，碎股缺补偿价格时拒绝处理。这里只测试公司行动的转换和幂等性，共享账本接入留在阶段 06。

## 阶段 03 · 原版指标与信号导出

使用仓库虚拟环境，从根目录执行。将 `bars` 替换为已有本地未复权分钟文件。可加 `--actions`、`--symbols`、`--start`、`--end`，语义同 data-audit。起始日也限定预热数据范围。两套配置的默认参数均未变更。

**PowerShell**

```powershell
$s = 'examples/algorithm_examples/strategies_showcase/32_asm_pro_us'
$bars = '本地分钟行情.parquet'
.\.venv\Scripts\python.exe -B "$s/cli.py" signal-dump --bars $bars --timestamp start --output "$s/resources/original.csv"
.\.venv\Scripts\python.exe -B -m unittest tests.test_asm_pro_us tests.test_asm_pro_us_market tests.test_asm_pro_us_original -v
```

**Bash**

```bash
s='examples/algorithm_examples/strategies_showcase/32_asm_pro_us'
bars='本地分钟行情.parquet'
./.venv/bin/python -B "$s/cli.py" signal-dump --bars "$bars" --timestamp start --output "$s/resources/original.csv"
./.venv/bin/python -B -m unittest tests.test_asm_pro_us tests.test_asm_pro_us_market tests.test_asm_pro_us_original -v
```

`signal-dump` 默认选择 `original.json`，拒绝 enhanced。省略输出路径时向标准输出写 CSV。指定 `--output` 时只创建新文件，标准输出为行数和配置摘要。按美股示例约定，最小报价单位默认 0.01，若源标的不同可分别执行并传 `--tick-size`。报价单位单独写入每行。该值用于实体百分比的分母保护。

### 如何核对每一行

- 每行对应一个按时可见的 15 分钟收盘。用 `symbol`、`start` 对齐以开盘打标的外部数据，`end` 和 `available_at` 给出闭合及可用时刻。`htf_start`、`htf_end`、`htf_available_at` 标明实际引用段，`htf_shortened` 标明短尾。只推进到引用段，避免提前使用当前高周期终值。
- `indicators.py` 复用 IAF 的 `WilderAverage`。ATR 以首根高低差起算，RSI 与方向移动从首个差分起算。未初始化值在 CSV 中留空。ATR 缺失期间采用原版的收盘价 1% 备用值，实际零波幅不替换。MACD 柱标准差为零或窗口不足时 z 为 0。RSI 双向平盘沿用本地 29 号的零损失优先口径。成交量代理按实体方向赋号。原版导出允许 Volume 列中缺值，部分分钟缺量时整段标为缺量，参与度为 55，动量的成交量贡献为 5。实际零量仍参与均量计算。默认数据审计保持严格。
- `structure.py` 使用确认时点入队的高低枢轴，保留中心和确认时间。每侧最多 24 个。相同极值取最后一个，区域强度用截断前的值比较。BOS 用收盘穿越，扫荡排除当前根。初始止损取更远的结构或 ATR 保护价。
- `signals.py` 分别导出双向趋势、动量、结构、参与度、RR 得分、加权基础分、高周期分、环境调整后的合成分、EMA3 分数和分差。置信度只是评分。两方向共用一个标的内的冷却时钟，`bars_since_signal` 是本根触发前的距离，未发生过信号时为上游初值 100000。信号过滤、上穿、加速、强信号各自留列。
- `signal_long` 和 `signal_short` 是原始图表信号。预热期间也输出诊断，`long_after_warmup` 额外要求窗口就绪且没有同根退出，不代表委托或成交。图上方向独立于账户。覆盖信号先更新地图，随后沿用上一根的活动跟踪线参与收盘退出判定。`checked_trail` 记录检查时的线，`active_trail` 记录检查后的线。退出理由可同时包含多个条件，按 `|` 分隔。退出后仍保留上一次地图。
- `original.py` 按标的独立消费阶段 02 事件。拆股或股息生效后转换图上价位。收到迟到数据、冲突或公司行动后，下一次按时决策重建可见的价格、成交量、枢轴和高周期因子，已发布的分数、信号冷却和地图历史不追溯改写。

### 为什么原版 RR 接近 2

设保护距离为 D、ATR 为 a。原版止损至少距收盘 1.4a，所以正风险时 TP2 距离 `max(2D, 0.4a)` 通常等于 2D。用该目标反算 RR 得到约 2，浮点运算可能产生尾差。附近阻力只限制 TP1 候选价，图上 TP1、TP2、TP3 仍按 1R、2R、3R 展示，不触发自动成交。阶段 03 保留该行为。

## 阶段 04 · 增强版候选解释

从仓库根目录运行，沿用上节的 `s` 和 `bars`。分钟文件应包含所查标的和 SPY.US。用 `--at` 指定带时区的 15 分钟收盘时刻，另可传 `--start`、`--end`、`--actions` 和 `--tick-size`。

```powershell
.\.venv\Scripts\python.exe -B "$s/cli.py" explain --bars $bars --timestamp start --symbol QQQ.US --at 2026-11-05T15:15:00Z
.\.venv\Scripts\python.exe -B -m unittest tests.test_asm_pro_us_enhanced -v
```

```bash
./.venv/bin/python -B "$s/cli.py" explain --bars "$bars" --timestamp start --symbol QQQ.US --at 2026-11-05T15:15:00Z
./.venv/bin/python -B -m unittest tests.test_asm_pro_us_enhanced -v
```

默认以 enhanced 配置启用全部规则。做单项对照时在命令末尾加 `--disable simple_momentum`，也可一次列出多个开关。复现结果时应同时保存基础配置哈希和 `switches`。

| 开关 | 启用时 | 关闭时 |
|---|---|---|
| `previous_htf` | 信号开始时已闭合、决策时可见的上一高周期 | original 的历史合并口径，同时用于 SPY |
| `spy_filter` | 要求同批 SPY 可见且同段 4 小时趋势多头，SPY 自身只检查一次 | 仅检查自身趋势 |
| `slot_rvol` | 过去 20 个有效美东同一时段的均量，跳过半日市未安排时段 | 原版 34 根量比参与度 |
| `simple_momentum` | RSI、柱 z 分数和实体分别占 50%、30%、20% | 原动量分 |
| `resistance_rr` | 最近已确认枢轴扣除缓冲，净 RR 至少 1.8 | 原版 TP2 与 1.2 门槛 |

输出为一行 JSON。用 `available_at`、`htf_end`、`htf_available_at`、`spy` 和 `rvol_dates` 核对数据范围。正常交易日缺同期、历史不足、基线为零或当前无量均拒绝。当前没有按时闭合的信号线时返回 `no_on_time_signal_bar`，不回退到旧信号。缺公司行动文件或覆盖范围未经核实会标记在 `action_coverage`。

结构分仍使用最强区域。`stop_source` 说明止损锚点来自已确认支撑或最近八根低点，`stop_rule` 标识最终采用的候选。`pivot_target_long` 含最近阻力的价格、中心和确认时刻，即使过近也不越过。`net_long` 的 `risk`、`room`、`rr` 分别为每股净风险、到目标的净空间和二者之比。缺目标时对应的 RR 组件得 0 分。关闭阻力规则时仍显示净空间供对照。

`signal_long` 为技术信号，`checks` 和 `rejected` 列明入场条件及未通过原因。`candidate` 通过才产生冻结价位的 `plan`。`missed_crosses` 累计被拦截的上穿。命令假设无历史入场意图，默认空仓且没有待买单，`--held` 和 `--pending-entry` 仅指定查询时点快照。逐批调用时只有显式调用 `Enhanced.record_intent` 才启动该标的六根冷却。此操作只记内存状态。

`Levels.review` 以同一净值、可用现金和冻结价位估算数量上限，首个可见报价复核只能减量或拒绝。可传入整单费用函数 `order_fee(side, price, quantity)` 替代比例成本。这里没有资金占用、持仓变化或撮合，净 RR 也不代表分批退出后的实际盈亏比。

## 阶段 05 · 盘前股票池与同批排名

从仓库根目录运行。下面的示例使用已有的本地缓存和固定分类名单，只能用于探索，有幸存者偏差。两个命令均只写标准输出，每行是一条 JSON 记录。

**PowerShell**

```powershell
$base = 'examples/algorithm_examples/strategies_showcase'
$s = "$base/32_asm_pro_us"
$cache = "$base/28_anchored_session_vwap/resources/three-month-2026-12-04"
.\.venv\Scripts\python.exe -B "$s/cli.py" universe --trade-date 2026-12-04 --daily "$cache/history/Day" --membership "$base/28_anchored_session_vwap/universe_candidates.csv"
.\.venv\Scripts\python.exe -B "$s/cli.py" scan --trade-date 2026-12-04 --daily "$cache/history/Day" --bars "$cache/minutes.parquet" --timestamp start --start 2026-11-01 --symbols AAPL.US MSFT.US NVDA.US TSLA.US AMZN.US
.\.venv\Scripts\python.exe -B -m unittest tests.test_asm_pro_us_universe -v
```

**Bash**

```bash
base='examples/algorithm_examples/strategies_showcase'
s="$base/32_asm_pro_us"
cache="$base/28_anchored_session_vwap/resources/three-month-2026-12-04"
./.venv/bin/python -B "$s/cli.py" universe --trade-date 2026-12-04 --daily "$cache/history/Day" --membership "$base/28_anchored_session_vwap/universe_candidates.csv"
./.venv/bin/python -B "$s/cli.py" scan --trade-date 2026-12-04 --daily "$cache/history/Day" --bars "$cache/minutes.parquet" --timestamp start --start 2026-11-01 --symbols AAPL.US MSFT.US NVDA.US TSLA.US AMZN.US
./.venv/bin/python -B -m unittest tests.test_asm_pro_us_universe -v
```

### 输入与可见时间

`--trade-date` 指定首个美东交易日，`--end` 可指定最后一个交易日，默认只处理一天。`--start` 仅限制分钟缓存预热起日。用 `--membership` 传入按生效日记录的**每日完整名单**。例如，以下 CSV 中的两条记录只适用于 12 月 4 日。

```csv
Date,Symbol,Security_Type,Available_at
2026-12-04,AAPL.US,common_stock,2026-12-03T21:00:00Z
2026-12-04,MSFT.US,common_stock,2026-12-03T20:00:00Z
```

- 成员文件可用 CSV 或日期到数组的 JSON。JSON 数组内可填写含 `symbol`、`security_type`、`available_at` 的对象，或沿用 31 号的代码数组。简写代码视为数据提供方声明的普通股。只接受美股普通股，排除 SPY 和 QQQ。缺生效日不沿用旧名单。晚于前一交易日收盘可见的成员不参与当日决策。缺可见时间按上个收盘时已知处理并提示风险。
- 无历史成员时可用 `--symbols` 提供自定义普通股名单，或将 28 号 `symbol,asset,group` 分类 CSV 传给 `--membership`。仅将 `asset=stock` 作为股票，两种固定名单都标注 `fixed_list_survivorship_bias`。本地工具不查询证券主数据，须独立核实代码分类和名单来源。
- `--daily` 接受未复权 CSV、Parquet 或单股 Parquet 缓存目录。列为 Symbol、Date 或带时区的 Datetime、Close、Volume，可附 Turnover、available_at、adjustment。单股文件名 `代码.US-YYYY-MM-DD-YYYY-MM-DD.parquet` 可提供代码。日线时间标签只用于确定美东日期，缺可见时间按交易所收盘时可见处理。缺复权标记假设为未复权。
- 指定日线时使用该来源选股。未指定时从 `--bars` 聚合完整正盘日线，缺分钟不会填补。成交额缺失时按当日收盘价乘日总量估算，`estimated_days` 给出估算天数。要求前 20 个连续交易日都完整，按未复权昨收和平均成交额筛选，均值降序、代码升序取前 40。

### 如何核对扫描结果

`universe` 每天输出一次 `cutoff`、`selected`、`excluded` 和 `monitor`。后者包含入选股、SPY、`--held-symbols` 和 `--pending-symbols`。这两个参数是本地静态快照，不访问账户。持仓及未完成订单标的只监控，不能重复入场。

`scan` 要求带 `--timestamp` 的分钟缓存，可用 `--actions` 加载公司行动。`--daily` 只用于选股，指标预热仍需连续的分钟历史。每个 15 分钟收盘输出盘前名单、各标的 `results`、拒绝原因和排序后的 `candidates`。多头分、净 RR、RVOL 依次降序，最后按代码升序。只有候选有 `rank`，扫描不会发送意图或分配资金。

`--wait-seconds` 为缺行情时的最长发布等待秒数，离线默认 0。`end` 固定评分截止时间，`published_at` 为发布时钟。`delayed` 是收盘时缺少完整信号线的标的，`late_arrivals` 记录等待期内补齐的时刻，`timed_out` 为超时仍缺失的标的。迟到数据只用于后续预热，不能改变已冻结的分数、排名或补发候选。

## 阶段 06 · 本地共享账本回测

`backtest` 沿用 `scan` 的行情、成员、日线、预热、公司行动、等待时间和日期参数，使用 enhanced 配置。每次从配置中的初始美元现金开始，拒绝注入外部持仓及挂单。以下示例沿用上节的路径变量和固定名单，缓存较稀疏，只适合检查流程。省略 `--output` 时返回完整 JSON，指定时只新建文件，拒绝覆盖。

**PowerShell**

```powershell
.\.venv\Scripts\python.exe -B "$s/cli.py" backtest --trade-date 2026-12-04 --daily "$cache/history/Day" --bars "$cache/minutes.parquet" --timestamp start --start 2026-11-01 --symbols AAPL.US MSFT.US NVDA.US TSLA.US AMZN.US --output "$s/resources/stage06/check.json"
.\.venv\Scripts\python.exe -B -m unittest tests.test_asm_pro_us_backtest -v
```

**Bash**

```bash
./.venv/bin/python -B "$s/cli.py" backtest --trade-date 2026-12-04 --daily "$cache/history/Day" --bars "$cache/minutes.parquet" --timestamp start --start 2026-11-01 --symbols AAPL.US MSFT.US NVDA.US TSLA.US AMZN.US --output "$s/resources/stage06/check.json"
./.venv/bin/python -B -m unittest tests.test_asm_pro_us_backtest -v
```

| 可选撮合参数 | 研究口径 |
|---|---|
| `--delay-minutes 0` 或 `1` | 默认在下一可交易分钟开盘复核并成交。设为 1 时首次报价只复核，至少再等一分钟，复核后的上限不能增加 |
| `--slippage-bps` | 默认 0。买入价向上、卖出价向下偏移。实际成交超出冻结风险或市值时记录超额量，下一可交易开盘优先减量 |
| `--minimum-fee` | 每笔订单按比例费用和指定美元下限取较高者。部分成交只计累计费用差额。Python 接口可传入整单费用函数替代比例收费 |
| `--lot` | 默认 1 股。买入及两份止盈按交易单位向下取整，余量归尾仓 |
| `--participation` | 默认不限。指定 (0,1] 的比例后，开盘使用上一根闭合分钟的量，区间结束时按此时可见的实际量扣除已使用数量。每日首个开盘没有前置分钟量 |
| `--timeout-minutes` | 未指定时入场单当日有效。指定后按意图发出后的分钟数撤销未成交余量 |

### 事件顺序与审计

1. 交易所开盘按上一收盘净值重置日亏损锁，处理生效的拆股、除息和已到期股息。应收计入净值，支付前不计入购买力。跨日退出订单同步换算。
2. 每根分钟闭合先处理已经生效的保护和估值。区间内止损与止盈先后不明时优先止损。开盘已穿过止损时使用可见开盘价并计滑点。缺报价时保留上次估值、报警、撤销待买并暂停新增风险，待退出持仓继续监控。
3. 每 15 分钟使用已闭合信号更新退出与跟踪价。共同使用冻结净值，依照阶段 05 排名冻结现金、计划风险和名额。已持仓和部分成交余单合计占该标的一个名额。只在发出意图时记冷却。超时等待不允许回溯开盘成交，过期批次直接拒绝。
4. 同一时间戳的下一分钟开盘排在收盘决策之后。只从按时到达的历史分钟中单独投影 Open 作为首个报价代理，属于理想化研究假设。撮合器在开盘看不到本分钟最高、最低、收盘和总量。先处理未执行退出，再对买入执行净 RR 和股数复核。迟到的历史分钟只更新后续因子。
5. 使用实际成交均价 F 和冻结保护价 S。在 F+(F−S) 和冻结目标 T 各卖原始成交量的三分之一。第一次止盈后从下一执行事件起至少保本，此后按闭合信号的最近十根最高价减 1.2 ATR 单向收紧。分数降至 48 或以下、空方领先严格超过 4 分触发全退。保留隔夜持仓，日内对照按交易所实际收盘前 15 分钟安排退出。

日亏损锁在开盘报价、闭合估值和成交费用事件上检查。触及昨收净值的 −1.5% 即锁至下一交易日，反弹不重开。分钟内无法观察的净值路径、真实排队及经纪商收费仍待核实。回测结束时保留未平仓及未完成退出，缺行情不会按零估值或虚构退市清算。

结果包含每日名单 `universe`、信号及候选 `signals`、事件流水 `events`、每日账目 `days`、最终快照 `final`、持仓 `holdings`、未完成订单 `outstanding` 和风险提示 `warnings`。可按 `signal_at`、`entry_id`、`order_id`、`event_id` 追踪同一次入场及后续退出。净值等于现金、应收和持股市值之和，也可用初始现金加已实现毛损益、浮动损益和股息，再减累计费用交叉检查。

## 阶段 07 · 行情补齐和只读观察

默认离线。`fetch`、`watch` 和阶段 09 的 `paper-local` 仅在显式带上 `--source longbridge` 时允许行情联网。`--env` 可指定本地 OAuth 客户端配置，不传时由框架使用进程环境。仅复用 SDK 已有授权缓存，不打开浏览器。行情客户端禁止创建交易上下文。`watch` 使用命令行持仓与挂单快照，影子运行使用本地账本。命令行默认使用上文的 `$s` 策略目录。

**PowerShell**

```powershell
.\.venv\Scripts\python.exe -B -m unittest tests.test_asm_pro_us_quotes -v
.\.venv\Scripts\python.exe -B "$s/cli.py" fetch --source longbridge --env "$s/.env" --start 2026-12-11 --end 2026-12-11 --symbols SPY.US QQQ.US AAPL.US
.\.venv\Scripts\python.exe -B "$s/cli.py" watch --symbols AAPL.US --at 2026-12-11T13:45:00-05:00
.\.venv\Scripts\python.exe -B "$s/cli.py" watch --source longbridge --env "$s/.env" --membership members.csv --daily daily.parquet --iterations 2
```

**Bash**

```bash
./.venv/bin/python -B -m unittest tests.test_asm_pro_us_quotes -v
./.venv/bin/python -B "$s/cli.py" fetch --source longbridge --env "$s/.env" --start 2026-12-11 --end 2026-12-11 --symbols SPY.US QQQ.US AAPL.US
./.venv/bin/python -B "$s/cli.py" watch --symbols AAPL.US --at 2026-12-11T13:45:00-05:00
./.venv/bin/python -B "$s/cli.py" watch --source longbridge --env "$s/.env" --membership members.csv --daily daily.parquet --iterations 2
```

- `fetch` 只处理已收盘交易日。省略行情源时仅核对本地分片，可用 `--bars ... --timestamp start|end` 导入已有未复权分钟文件。重复运行会复核每根应有的分钟线，只请求有缺口的标的交易日。默认目录为 `resources/raw/XNYS.regular/1m-start/<代码>/<交易日>.parquet`，可用 `--cache` 指定同口径独立目录。时间为 UTC 分钟起点，交易日按纽约时间划分。长桥历史没有首发到达时间，按分钟结束可见的假设记录为 `assumed_at_close`。外部文件缺少复权标签的假设记为 `assumed_raw`。
- 直接抽检用 `--symbols`，省略时为 SPY、QQQ。提供 `--daily` 时，按阶段 05 的 `--membership` 或固定 `--symbols` 逐日选股，只补当日监控集合。新入选股票需另备此前的预热历史。以上 `members.csv`、`daily.parquet` 需替换为实际输入。单日数据不足以完成选股和指标预热。
- 每个标的交易日输出一行 JSON。核对 `status`、`expected`、`cached`、`added`、`valid`、`halted`、`missing`、`conflicts`。冲突时保留原分片，先核实来源再使用。区分 `dns`、`network`、`credentials`、`quote_permission`、`rate_limit`、`quota`、`calendar_mismatch` 及实际缺行 `missing_data`。本地分片完整时不连接长桥。按标的检查状态，命令退出成功不代表数据完整。
- `watch` 默认只观察一轮。离线用 `--at` 指定带时区的历史截止点，或用 `--trade-date` 回放指定交易日。显式提供 `--bars` 时只读取该快照，否则读取本地分片。可用 `--start` 限定预热起日，`--actions` 指定公司行动。连续盘中观察用 `--iterations N`，轮间等待 60 秒，Ctrl+C 停止。每个任务只覆盖一个交易日。
- 盘中只订阅前一交易日收盘冻结的池、`--held-symbols`、`--pending-symbols` 和 SPY。只消费已确认分钟，使用读取完成的时刻记录可见性。本日旧文件不会替代在线接收。检查 `coverage`、`errors` 和新发布的 `batches`。盘中轮询通常晚于理论分钟结束，迟到线只供后续历史使用，不能补发候选。观察命令使用阶段 05 的默认零等待，实际发布时间与评分截止时间分列。
- `watch.WatchTask` 继承 IAF 的 `Task`，可用 `app.add_task(task)` 注册。每分钟调度 `run(context)`，由 `sink` 接收报告，不读取账户。沿用 `MarketStream`、`Enhanced.evaluate_batch`、`freeze` 和 `scan_batch`。回测沿用阶段 06 本地执行适配器，确保下一分钟开盘、止损优先、跳空、部分成交与共享账本顺序一致。观察任务不撮合。

## 阶段 08 · 离线对照研究

先阅读[预登记方案](RESEARCH_PLAN.md)和[本轮结果](RESEARCH_RESULTS.md)。按以下命令在仓库根目录复跑，依赖本机已有的行情文件。每次为 `--output` 选择未占用的文件名。程序禁止覆盖，不会发起网络请求。

**PowerShell**

```powershell
$root = 'examples/algorithm_examples/strategies_showcase'
$s = "$root/32_asm_pro_us"
$a = "$root/31_supertrend_rsi_adaptive"
$b = "$root/28_anchored_session_vwap/resources/three-month-2026-12-04"
.\.venv\Scripts\python.exe -B -m unittest tests.test_asm_pro_us_research -v
.\.venv\Scripts\python.exe -B "$s/cli.py" research --bars "$a/resources/etf-history/minutes-through-2026-12-08.parquet" --timestamp start --hourly "$a/resources/stocks-history/hourly.parquet" --hourly-start 2026-03-02 --start 2026-09-08 --trade-date 2026-10-20 --train-end 2026-11-09 --validation 2026-11-17 --end 2026-12-04 --actions "$a/research_inputs/corporate_actions.csv" --stocks "$b/minutes.parquet" --daily "$b/history/Day" --membership "$b/universe.csv" --types "$root/28_anchored_session_vwap/universe_candidates.csv" --symbols AAPL.US AMD.US AMZN.US GOOGL.US META.US MSFT.US NVDA.US PLTR.US TSLA.US --output "$s/resources/stage08/replay-r1.jsonl"
```

**Bash**

```bash
root='examples/algorithm_examples/strategies_showcase'
s="$root/32_asm_pro_us"
a="$root/31_supertrend_rsi_adaptive"
b="$root/28_anchored_session_vwap/resources/three-month-2026-12-04"
./.venv/bin/python -B -m unittest tests.test_asm_pro_us_research -v
./.venv/bin/python -B "$s/cli.py" research --bars "$a/resources/etf-history/minutes-through-2026-12-08.parquet" --timestamp start --hourly "$a/resources/stocks-history/hourly.parquet" --hourly-start 2026-03-02 --start 2026-09-08 --trade-date 2026-10-20 --train-end 2026-11-09 --validation 2026-11-17 --end 2026-12-04 --actions "$a/research_inputs/corporate_actions.csv" --stocks "$b/minutes.parquet" --daily "$b/history/Day" --membership "$b/universe.csv" --types "$root/28_anchored_session_vwap/universe_candidates.csv" --symbols AAPL.US AMD.US AMZN.US GOOGL.US META.US MSFT.US NVDA.US PLTR.US TSLA.US --output "$s/resources/stage08/replay-r1.jsonl"
```

- 仅研究两只 ETF 时省略 `--stocks`、`--daily`、`--membership`、`--types` 和 `--symbols`。普通逐日成员文件沿用阶段 05 格式，省略 `--types` 和 `--symbols`。使用 28 号滚动记录时，这两个参数指定上游分类和预先限定范围。若无早期小时线，可同时省略 `--hourly` 和 `--hourly-start`，指标仍须满足相同预热要求。
- `--start` 为分钟预热起日，`--trade-date` 至 `--train-end` 是观察段，`--validation` 至 `--end` 是后段。两段中间留出隔离交易日。各段独立建账，已闭合历史仍用于指标。小时输入只允许未复权开盘标签，分钟时间戳口径由 `--timestamp` 指定。复用这些文件的后续实验均属于已见样本。
- JSONL 第一行含协议、日期、文件哈希、配置及逐日选股。按 `periods`、`scope`、`window`、`fee_bps`、`delay_minutes`、`overnight` 定位情景。`quality` 给出分周期数据质量，`spy_check` 核对原版提醒，`models` 含各模型逐日净值与完整交易，`controls` 是被动对照，`contrasts` 是配对差异。确认末行 `complete=true` 后再汇总。
- 主动模型的 `signals`、`candidates`、`intents`、`entries`、`fills`、`trades` 分别表示提醒统计、候选、冻结成功意图、实际入场笔数、逐次成交和完整开平仓周期。拒单和取消分别计数。净期望以每笔完整交易的美元净损益表示，无完整交易为 `null`。过滤器淘汰率以池内按时收到的信号线为分母，各条件可以重叠。未收到的时点单独计入 `missing`。无预热窗口或无成交时不能用零回撤证明风险可控。

## 阶段 09 · 回放、本地模拟和恢复

以下从仓库根目录运行，示例使用 Python 3.13。项目依赖与策略附加依赖只需安装一次。离线示例沿用本机 28 号策略的行情目录，缓存不随 Git 分发。请按实际文件调整路径和日期。固定名单仅作工程核对，存在幸存者偏差。若有历史成员，用 `--membership members.csv` 替换整段 `--symbols ...`，有公司行动时加 `--actions 文件路径`。回测和回放的输出文件名必须全新。

**PowerShell**

```powershell
$root = 'examples/algorithm_examples/strategies_showcase'
$s = "$root/32_asm_pro_us"
$python = '.\.venv\Scripts\python.exe'
$cache = "$root/28_anchored_session_vwap/resources/three-month-2026-12-04"
$sample = @('--bars', "$cache/minutes.parquet", '--timestamp', 'start', '--start', '2026-11-01', '--daily', "$cache/history/Day", '--trade-date', '2026-12-04', '--symbols', 'AAPL.US', 'MSFT.US', 'NVDA.US', 'TSLA.US', 'AMZN.US')

# 仅新建环境时执行下面两行，已有可用项目环境时跳过
py -3.13 -m venv .venv
& $python -m pip install -e ".[longbridge]" -r "$s/requirements.txt"

& $python -B "$s/doctor.py"
& $python -B -m unittest discover -s tests -t . -p "test_asm_pro_us*.py" -v
& $python -B "$s/cli.py" data-audit --bars "$cache/minutes.parquet" --timestamp start --start 2026-11-01 --end 2026-12-04 --symbols AAPL.US MSFT.US NVDA.US TSLA.US AMZN.US SPY.US
& $python -B "$s/cli.py" backtest @sample --output "$s/resources/stage09/backtest.json"
& $python -B "$s/cli.py" replay @sample --output "$s/resources/stage09/review.json"
(Get-Content -Raw -Encoding UTF8 "$s/resources/stage09/review.json" | ConvertFrom-Json).decisions[0].results | Select-Object symbol,rejected

# 先运行到指定时刻并停止。运行中也可按 Ctrl+C 中断
& $python -B "$s/cli.py" paper-local @sample --db "$s/resources/stage09/demo.sqlite3" --account tutorial --at 2026-12-04T13:30:00-05:00
# 恢复并运行到收盘。再次执行这一行验证零新增
& $python -B "$s/cli.py" paper-local @sample --db "$s/resources/stage09/demo.sqlite3" --account tutorial

# 以下两条需明确选择联网，分别用于历史补齐和盘中只读影子运行
# & $python -B "$s/cli.py" fetch --source longbridge --env "$s/.env" --start 2026-12-11 --end 2026-12-11 --symbols SPY.US QQQ.US AAPL.US
# & $python -B "$s/cli.py" paper-local --source longbridge --env "$s/.env" --trade-date "$firstDay" --bars warmup.parquet --timestamp start --membership members.csv --daily daily.parquet --db "$s/resources/stage09/shadow.sqlite3" --account shadow --iterations 2
```

**Bash**

```bash
root='examples/algorithm_examples/strategies_showcase'
s="$root/32_asm_pro_us"
python='./.venv/bin/python'
cache="$root/28_anchored_session_vwap/resources/three-month-2026-12-04"
sample=(--bars "$cache/minutes.parquet" --timestamp start --start 2026-11-01 --daily "$cache/history/Day" --trade-date 2026-12-04 --symbols AAPL.US MSFT.US NVDA.US TSLA.US AMZN.US)

# 仅新建环境时执行下面两行，已有可用项目环境时跳过
python3.13 -m venv .venv
"$python" -m pip install -e ".[longbridge]" -r "$s/requirements.txt"

"$python" -B "$s/doctor.py"
"$python" -B -m unittest discover -s tests -t . -p "test_asm_pro_us*.py" -v
"$python" -B "$s/cli.py" data-audit --bars "$cache/minutes.parquet" --timestamp start --start 2026-11-01 --end 2026-12-04 --symbols AAPL.US MSFT.US NVDA.US TSLA.US AMZN.US SPY.US
"$python" -B "$s/cli.py" backtest "${sample[@]}" --output "$s/resources/stage09/backtest.json"
"$python" -B "$s/cli.py" replay "${sample[@]}" --output "$s/resources/stage09/review.json"
"$python" -c 'import json,sys
for r in json.load(open(sys.argv[1],encoding="utf-8"))["decisions"][0]["results"]:
    print(r["symbol"],r["rejected"])' "$s/resources/stage09/review.json"

# 先运行到指定时刻并停止。运行中也可按 Ctrl+C 中断
"$python" -B "$s/cli.py" paper-local "${sample[@]}" --db "$s/resources/stage09/demo.sqlite3" --account tutorial --at 2026-12-04T13:30:00-05:00
# 恢复并运行到收盘。再次执行这一行验证零新增
"$python" -B "$s/cli.py" paper-local "${sample[@]}" --db "$s/resources/stage09/demo.sqlite3" --account tutorial

# 以下两条需明确选择联网，分别用于历史补齐和盘中只读影子运行
# "$python" -B "$s/cli.py" fetch --source longbridge --env "$s/.env" --start 2026-12-11 --end 2026-12-11 --symbols SPY.US QQQ.US AAPL.US
# "$python" -B "$s/cli.py" paper-local --source longbridge --env "$s/.env" --trade-date "$firstDay" --bars warmup.parquet --timestamp start --membership members.csv --daily daily.parquet --db "$s/resources/stage09/shadow.sqlite3" --account shadow --iterations 2
```

### 如何判读与恢复

- `replay` 依次执行批量和逐条行情输入，共用选股、信号、风控和撮合逻辑。对照相同 UTC 时点的收盘与开盘两个阶段，检查 `matched`、`first_difference`（从 0 编号）、`digest` 和 `batch_digest`。不一致时返回非零。完整 JSON 的 `trace` 是逐事件摘要，`decisions[].results[].rejected` 记录信号拒绝，`events` 中的 `risk_rejected` 和 `quote` 记录分配与报价复核。整分钟的 `--at` 停在该分钟边界的收盘决策后，尚未消费下一分钟开盘代理。下一分钟最终高低、收盘和总量到闭合事件才可用。
- `paper-local` 默认离线，从首个交易日开始，用独立 SQLite 账本记录策略、持仓、订单及恢复状态。默认路径为 `resources/stage09/paper.sqlite3`，默认账本名为 `local`。跨日追加用 `--end`，起点和其余参数保持不变。历史模式在 UTC 整点的收盘阶段和正常结束时提交，影子模式每轮提交。Ctrl+C 停止时未提交的事务会回滚。重新执行同一命令即可恢复，保留相同的数据库、账本、起点、历史输入和参数。不能用较早的截止时点回退。
- 每次启动从历史重建状态并核对已提交前缀，长历史会增加耗时和内存。重复同一范围应看到 `new_events=0`、`new_orders=0`。旧历史修订、策略参数变化、账本状态不一致时停止。保留原库，先复核差异位置和数据来源，确需更正时用新账本独立回放。不要提交本地数据库、行情、授权或报告原始数据。
- 联网命令默认注释。历史补齐的分片与离线示例的输入快照分别保存，使用前按阶段 07 核对缺口。盘中命令需设置 `firstDay` 为首次影子运行的美东交易日（YYYY-MM-DD），替换预热、成员和日线路径，使用本机已有行情授权。恢复时保持原首日。只在当前 XNYS 交易日开盘后运行，按本机接收时间保存首日起的只读行情。监控集合包括退池持仓、未完成订单和 SPY。每轮后等待 60 秒，收盘后结束。查看 `errors`、`received_minutes` 和 `quote_batches` 确认覆盖。
- 影子模式每分钟至多使用一批当分钟正常交易报价，拒用未来、过期或早于委托创建的报价。补回的迟到分钟仅用于后续历史。严格的信号截止时间可能使轮询无法产生候选。所有委托与成交仅存在于本地，见[中文验收报告](ACCEPTANCE_REPORT.md)。

## 单日长桥模拟交易 · 2026-12-14 追加授权

`broker_paper.py` 只使用 Longbridge 模拟环境。单日进程从盘前等到正盘，按 XNYS 日历和券商日历核对开收盘。在正盘内显式授权后可向模拟账户发单、撤单。旧版 `paper-local`、`watch` 和所有离线研究命令仍禁止券商写入。授权只覆盖本次交易日，示例命令从仓库根目录运行。

```powershell
$s = 'examples/algorithm_examples/strategies_showcase/32_asm_pro_us'
$pool = 'examples/algorithm_examples/strategies_showcase/28_anchored_session_vwap/universe_candidates.csv'
$day = '2026-12-14'
$run = "$s/resources/longbridge-paper/$day"
$python = '.\.venv\Scripts\python.exe'

# 以下三步仅在没有正式运行进程时执行，使用本策略目录已有的 .env 授权
& $python -B "$s/broker_data.py" check
& $python -B "$s/broker_data.py" prepare --membership $pool
& $python -B "$s/broker_paper.py" --day $day

# 显式启动模拟交易。已有运行进程时不得重复启动
& $python -B -u "$s/broker_paper.py" --day $day --authorize-asm-paper
```

**另开 PowerShell 查看状态及停止新增风险**

```powershell
$run = 'examples/algorithm_examples/strategies_showcase/32_asm_pro_us/resources/longbridge-paper/2026-12-14'
$health = Get-Content -Raw -Encoding UTF8 "$run/health.json" | ConvertFrom-Json
$health
Get-Process -Id $health.pid
# 需要停止时才执行下一行
# New-Item -ItemType File -Path "$run/STOP"
```

- `warming` 表示指标预热，`waiting` 盘前待命并每 30 秒更新，`subscribed` 已启动正盘订阅，`running` 在正盘执行，`closed` 当天结束。核对 UTC 心跳时间与 PID。出现 `failed`、`uncertain` 非零、长时间未更新或账户不符，须核对券商模拟委托及本地账本。不要删除账本、提交标记或盲目重发。
- `STOP` 停止新增风险并请求撤销 ASM 自有未成交买单。已有持仓继续在本次正盘管理，清空持仓和挂单后进程结束。它不会强制平仓。收盘后停止自动管理，隔夜持仓和未终结委托需要在模拟账户另行核对。保护和跟踪由本机程序触发，进程退出、休眠或断网时无法保证退出。
- 使用 28 号固定普通股母池，经上一交易日可见的 20 日均成交额等规则排序选取最多 40 只，SPY 仅作基准。固定名单存在幸存者偏差。模拟资金以 100,000 USD 为上限，买单还受可用美元、组合与单股风险限制。外部持仓或挂单重叠时禁用该标的，发单前重新检查。只管理专用目录中可核对的 ASM 委托。
- 预热读取前 110 个交易日的未复权正盘 15 分钟线，异常和缺失仅用完整真实分钟重聚合，保留缺口。支持 `--actions` 公司行动文件，本次未提供。日内 1 分钟已确认推送记录实际到达时刻。仅此模拟入口允许在 15 分钟收盘后 10 秒内收齐或到期决策。后续报价时间必须严格晚于委托意图。迟到行情只补历史。
- 买入按有效最新价向下取整到美分下当日限价单，分批止盈按目标向上取整到美分下限价单，保护及信号退出用正盘市价单。成交量和均价按券商累计回报核对，策略账本按单边 3 bp 估费。未成交买单保留至撤销或日单到期。模拟账户内其他进程仍可能同时改变可用资金，跨进程不具备原子资金预留。
- `selection.json` 为当日选股，`feed/` 保存接收记录，`decisions/` 保存逐批决策，`asm-account.json` 与 `orders/` 保存模拟账本和提交标记。目录受 Git 忽略。重启须使用同一日期、目录、授权和行情输入，不要将本地模拟账本导入券商。

## 现有接口核对

以下依据来自本地工作树。阶段 02 将 31 号的文件读取、交易日历、分桶和公司行动解析提取到 [market_data.py](../market_data.py)，保留原有导入路径。阶段 07 接入长桥只读行情。

| 位置 | 可复用能力及适用边界 |
|---|---|
| IAF · `infrastructure/longbridge` | `LongbridgeOAuthCredential.initialize` 接入已有授权，`LongbridgeClient` 延迟创建上下文。复用 `get_candlesticks`、`retain_subscriptions`、`us_calendar` 和 `us_session_close`。保持 `trading_enabled=False`，不接入 `trade` 或 `LongbridgeOrderExecutor`。 |
| IAF · `infrastructure/data_providers/longbridge.py` | `LongbridgeOHLCVDataProvider.get_data` 支持已闭合 K 线及历史区间，`candle_frame` 输出 UTC 并去重。冲突审计须在去重前进行。 |
| IAF · 回测与调度 | `EventBacktestService.run` 生成调度并注入交易评估器，`EventLoopService` 分别调用 `evaluate` 和 `strategy.run_strategy`。`VectorBacktestService.run` 使用 `PositionSize.get_size` 的固定金额或比例，缺少 ASM 同批按净风险排序的约束。 |
| IAF · 资金与订单 | `BacktestPortfolioService.create_portfolio_from_configuration` 初始化未分配资金。`OrderService._validate_buy_cash`、`_sync_portfolio_with_created_buy_order` 和 `_restore_buy_order_balance` 处理购买力、占款和释放。`OrderBacktestService` 使用回测时钟。 |
| IAF · 成交时点 | `BacktestTradeOrderEvaluator.evaluate` 先处理挂单再检查止盈、止损。Python 路径的 `TradeOrderEvaluator._check_has_executed` 对市价单使用首根符合时间条件的开盘价，对 STOP 使用触发价。后续须独立验证跳空成交、同分钟止损优先和部分成交。 |
| 31 · `market.py` | `xnys_sessions`、`buckets`、`aggregate` 可用于日历、开盘对齐和保留短尾。`read_history` 用 `utc=True` 解析时间，须预先拒绝时区不明的输入。`Bar` 和 `feed` 尚未区分 `available_at`。 |
| 31 · `download.py` | `available_chunks` 按应有时间戳判定完整性，`fill_history` 做分段缓存和重试。缓存键还需区分复权、时区和时段。 |
| 31 · `universe.py` | `Universe.begin` 使用上一交易日因子与生效成员，`DailyFactors.passes` 和 `rank_signals` 依赖 EMA、ATR、相对强度等原策略条件。 |
| 31 · `engine.py` | `Engine.replay` 可参考逐日批处理顺序。`_process` 先更新同时闭合的高周期，再运行 `SignalMachine`，不能直接用于 enhanced 的信号开始时点对齐。 |
| 31 · `portfolio.py` | `Portfolio.size` 考虑挂单占款和名额，`update` 按事件 ID 去重，`update_halt` 锁定日亏损。定仓还依赖 ATR、行业和组合风险约束，退出依赖原策略的 `ExitMode`。 |
| 31 · `paper.py` | `locked_account` 提供 SQLite 写事务，`history_digest` 可参考历史校验。`synchronize` 会重建 31 号的 `Engine`，不能直接用作 ASM 恢复入口。 |
| 28 · `universe_history.py`、`universe.py` | `History.read` 缓存未复权 Parquet，`historical_sessions` 使用长桥日历，`historical_members` 只查此前交易日。`liquidity_stats` 使用中位数，`rank_liquidity` 另有行业上限。ASM 要求算术均值。已确认本地存在分钟缓存和交易日表，尚未审计内容。 |

## 指标来源

原作 [Apex Signal Matrix Pro · asmPro.pine](https://github.com/farbodghasemlu/apex-signal-matrix-pro/blob/150aa1963c554d3aecc3edea9fefe864ea6bd41a/src/asmPro.pine)，Copyright (C) 2026 FarbodGhasemlu，提交 `150aa1963c554d3aecc3edea9fefe864ea6bd41a`。已核对源码及[上游许可](https://github.com/farbodghasemlu/apex-signal-matrix-pro/blob/150aa1963c554d3aecc3edea9fefe864ea6bd41a/LICENCE)。2026-12-13 将指标计算和图上状态改写为离线 Python 事件处理与诊断输出，移植部分采用 GPL-3.0-or-later。见 [上游声明](LICENCE) 与 [GPL 正文](COPYING)。未执行外部脚本。尚缺 TradingView 同口径导出，不能认定平台逐根一致。
