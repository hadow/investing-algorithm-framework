# ASM Pro 美股多标的策略

港股模拟交易使用独立的 `Invoke-AsmPro hk` 入口，见[港股配置、时段与 PowerShell 运行说明](docs/HK_PAPER.md)。下文仍为美股流程，原有 `broker` 命令和美股配置不变。

港股选股、历史回放与双市场只读核验见[港股研究记录](docs/HK_RESEARCH.md)。`hk study-data` 和 `hk study` 使用独立的百股研究名单，比较净 RR、费用和目标退出，交易入口沿用原配置。

初次阅读可从 [离线互动版](ASM_Pro_US_Guide.html) 或 [9 页中文讲义（扩容前版本）](output/pdf/ASM_Pro_US_Guide.pdf) 开始。第 6 页可以调整买入报价，比较净盈亏比、股数上限和拒绝原因。互动版下载后用浏览器打开，不连接券商。

阶段 01–09 已提供研究配置、离线自检、本地行情审计、多周期事件流、original 逐根指标、enhanced 候选解释、盘前选股、同步扫描、共享账本回测、只读行情、离线研究、逐条回放和可恢复的本地模拟。策略版本为 `1.0.0`，见[进度](IMPLEMENTATION_STATUS.md)和[验收报告](docs/ACCEPTANCE_REPORT.md)。阶段 09 后另行授权的长桥模拟交易使用独立入口，无实盘模式。

增强版采用 15 分钟收盘确认、分差与净 RR 等权排序、动态持仓预算和尾盘多仓限额。见[动态持仓与运行核对](docs/DYNAMIC_ALLOCATION.md)、[原五仓排名研究](docs/INTRADAY_RANK.md)、[趋势启动与追高研究](docs/TREND_PHASE.md)和[半仓试入研究](docs/PROBE_STUDY.md)。

[入场动量 A～F 对照](docs/MOMENTUM.md) 使用同一批历史决策和分钟行情，分别验证 RSI 提前饱和、RSI 及 MACD 变化速度、趋势衰竭降权。可用 `Invoke-AsmPro spread-study --momentum --start 2026-12-14 --end 2026-12-24 --workers 6` 离线复现。

[趋势评分 A～G 对照](docs/TREND_SCORE.md) 固定 RSI65 和原始退出，比较连续均线、方向性 DMI、快慢斜率、趋势效率和加速度。运行 `Invoke-AsmPro spread-study --trend-score --start 2026-12-14 --end 2026-12-24 --workers 8` 重建全池并回放。研究报告分别统计首批识别、实际成交、价格位置和组合风险。

[候选排名对照](docs/TREND_RANK.md) 仅在同批可买股票中分别加入 DMI、趋势加速度或 ER，比较强趋势捕获、资金效率和机会成本。可用 `Invoke-AsmPro spread-study --trend-rank --frozen-momentum --start 2026-12-14 --end 2026-12-24 --workers 8` 复现。没有同区间动量归档时省略 `--frozen-momentum`。正式排名保持分差与净 RR 等权。

[ER 周期与权重研究](docs/ER_RANK.md) 比较 ER4、ER6、ER8、自适应 3～8 周期、5 分钟 ER12 的三档权重。使用 `Invoke-AsmPro spread-study --er-rank --frozen-momentum --start 2026-12-14 --end 2026-12-24 --workers 8` 复现。新增交易日单独用 `--er-oos` 复核冻结方案。正式排名未切换。

## 代码目录与阅读顺序

从 [cli.py](cli.py) 找命令入口，从 [config.py](config.py) 和 [configs/enhanced.json](configs/enhanced.json) 核对参数。行情、策略、账户和长桥接入各自独立，研究代码统一放在 [studies/](studies/)。

| 目录 | 职责 | 建议先读 |
|---|---|---|
| [data/](data/) | 只读报价、历史补齐、公司行动和已闭合行情事件 | [quotes.py](data/quotes.py)、[events.py](data/events.py) |
| [analysis/](analysis/) | 港美股评分、参考价位、自选股排行榜和趋势提醒 | [score.py](analysis/score.py)、[watchlist.py](analysis/watchlist.py)、[history.py](analysis/history.py) |
| [analysis/order_flow/](analysis/order_flow/) | 美股逐笔与盘口只读采集、CVD、质量核对与离线回放 | [feed.py](analysis/order_flow/feed.py)、[metrics.py](analysis/order_flow/metrics.py) |
| [strategy/](strategy/) | 股票池、指标、双向评分、入场条件、净 RR 和同批排名 | [enhanced.py](strategy/enhanced.py)、[scan.py](strategy/scan.py)、[intraday_rank.py](strategy/intraday_rank.py) |
| [engine/](engine/) | 共享资金账本、撮合、退出、回测、回放和本地模拟 | [ledger.py](engine/ledger.py)、[execution.py](engine/execution.py) |
| [broker/](broker/) | 长桥模拟盘的盘前准备、信号发布、订单路由和恢复 | [cli.py](broker/cli.py)、[paper.py](broker/paper.py)、[recovery.py](broker/recovery.py) |
| [studies/](studies/) | 历史研究、入场择价、排名、分差和仓位实验 | [研究索引](studies/README.md) |
| [hk/](hk/) | 独立的港股入口、数据和交易规则 | [港股说明](docs/HK_PAPER.md) |
| [docs/](docs/) | 策略说明、验收与各轮研究结论 | [动态仓位](docs/DYNAMIC_ALLOCATION.md)、[样本外验证](docs/SIZING_STUDY.md) |

**追踪一次美股决策**时，先看 [broker/signals.py](broker/signals.py) 怎样冻结可见行情，再看 [strategy/signals.py](strategy/signals.py) 如何计算多空分差和 [strategy/scan.py](strategy/scan.py) 如何找出候选。股数和预算在 [engine/ledger.py](engine/ledger.py) 及 [strategy/space.py](strategy/space.py) 复核，模拟盘的委托与回报由 [broker/orders.py](broker/orders.py) 处理。

根目录保留命令入口、通用配置、[行情类型](market.py)和[路径定义](paths.py)。`configs/`、`resources/`、`output/`、`.env` 和股票母池位置不变。Python 内部引用使用新的包路径，例如 `strategy.enhanced`、`engine.ledger` 和 `broker.orders`。已有 PowerShell 命令仍从根目录的 `cli.py` 进入。

## 仓位资金分配

`Invoke-AsmPro spread-study --quality-sizing --start 2026-12-14 --end 2026-12-24 --workers 6` 比较质量分级、连续加权、统一权重和 share15。见[五维候选质量与仓位](docs/DYNAMIC_ALLOCATION.md#2026-12-26-五维候选质量与仓位)，含未成交候选的短期表现、已开仓交易归因及独立日对照。

`Invoke-AsmPro spread-study --allocation --start 2026-12-14 --end 2026-12-24 --workers 6` 在本地比较六组分配方案。见[小仓归因、回放结果与可选配置](docs/DYNAMIC_ALLOCATION.md)。历史报告中的顺序预留是切换前的基准。

[最低开仓金额、同批比例分配和超时挂单对照](docs/ALLOCATION_REPLAY.md)使用模拟盘历史预算核对计划股数，并按两种限价和三档成交条件回放。美股增强版正式使用 `strict_proportional`，按同批目标股数同比缩量，最低权重 2.5%，单股上限 15%。不足最低规模就跳过，送单前复核，不为补足金额提高风险。资金紧张时的超时撤单未启用。

`Invoke-AsmPro spread-study --cash-reserve --start 2026-12-14 --end 2026-12-24 --workers 6` 离线比较原策略、share15 和五种现金储备规则。报告包含交易机会成本、分段回撤和三档滑点敏感性，详见[现金储备和分时释放](docs/DYNAMIC_ALLOCATION.md#2026-12-26-现金储备和分时释放)。

## 独立订单流分析

用美股正盘的一小组标的开始。采集独享长桥行情连接，使用本目录的 `.env` 和已缓存的 OAuth 授权，占用行情连接及订阅额度。不会创建交易上下文，正式评分、选股和订单服务均不读取这些文件。

```powershell
Invoke-AsmPro order-flow collect --symbols AAPL.US NVDA.US MSFT.US --seconds 1800

# 在仓库根目录找到最近一次采集。也可以直接使用 connecting 行给出的 events 路径。
$root = '.\examples\algorithm_examples\strategies_showcase\32_asm_pro_us\resources\order-flow'
$run = Get-ChildItem -Directory $root | Sort-Object Name -Descending | Select-Object -First 1
$events = Join-Path $run.FullName 'events.jsonl'
Invoke-AsmPro order-flow replay --input $events --ticks (Join-Path $run.FullName 'ticks.jsonl')
$report = Get-Content -Raw -Encoding utf8 (Join-Path $run.FullName 'replay.json') | ConvertFrom-Json
$report.symbols.'AAPL.US'.bars | Where-Object { $_.divergence } |
    Format-Table start, minutes, close, cvd, imbalance, book_share, divergence
```

未安装快捷命令时，将 `Invoke-AsmPro` 替换为 `.\.venv\Scripts\python.exe -B -X utf8 -u .\examples\algorithm_examples\strategies_showcase\32_asm_pro_us\cli.py`。默认采集 60 秒，可在采集中按 Ctrl+C 停止并封账。若要观察连续 4 根完整 15 分钟线的背离，应在正盘留出至少 75 分钟再加 10 秒。采集文件按 UTC 起始时间分目录，均留在本地。高频标的的原始文件可能很大。

- `events.jsonl` 按回调接收顺序保存逐笔批次、最优买卖价量、已确认的分钟量和丢包标记。可选的 `--sample-count 1000` 单独拉取每只股票最近 1,000 笔，只计入 `sample_only`。它可能跨时段，与推送重叠，不能用于拼接日初或修补断线。
- `report.json` 为结束时的采集报告。回放不需要授权，重算到 `replay.json` 并报告 `matches_capture`。若原报告缺失则为 null，若不一致或归档未封账则返回非零状态。`--ticks` 可选，只能写新文件，逐笔导出正盘有效成交的时间、价量、方向来源、正负号和两条累计曲线。
- 采集时每 15 秒输出接收间隔、累计值、盘口判向占比与异常计数。首次收到某类推送后才显示该类间隔。报告中 `no_regular_trades` 表示没有可用正盘成交，`unverified` 表示没有核量通过的分钟，`partial` 表示仅部分分钟通过，`matched` 表示所有观察分钟通过本地核对。检查 `stats`、`minute_flags` 和各区间 `flags`，尤其留意队列溢出、缺少行情、迟到、乱序、未封账、冲突和量差。

### 如何读数

1. [长桥逐笔方向](https://open.longbridge.com/zh-CN/docs/cli/market-data/trades)反映相对前笔的价格变化。`tick_cvd` 累加 Up 股数并减去 Down 股数，Neutral 贡献零。`cvd` 优先采用成交前已收到且不超过 3 秒的有效一档。成交价触及或越过卖一记买入，触及或跌破买一记卖出，价差内按中点上下判向。正好在中点、缺档、锁盘、交叉或过期时退回逐笔方向，仍中性则保留为未知。盘口缺少交易所时间，依赖本机校时。两种算法均为主动性估计。
2. `imbalance = (buy - sell) / (buy + sell)`，分母为零时返回 null。未知量保留在总量中。`book_share` 为有盘口判向依据的股数占比，`classified_share` 包含逐笔回退。高覆盖率本身不能证明方向准确。当前 SDK 无逐笔唯一编号，保留同秒同价同量成交，`unsequenced_batches` 提示无法证明推送无遗漏或重复。
3. 按 XNYS 正盘划分 1、5、15 分钟，适配半日市。两条累计线从采集到的第一笔起算，跨美东交易日清零。中途启动或缺数据时只能解释为已观测累计量。逐笔导出遵循接收顺序，区间按成交时间聚合。每分钟结束 10 秒后封账，迟到成交与修订只计异常，不回改已封账结果。高周期逐分钟核量，不允许量差相互抵消。
4. 只有连续完整、每分钟与确认 K 线等量且有盘口判向依据时才计算背离。收盘价高于 3 根前而 CVD 更低标为 `bearish`，价格更低而 CVD 更高标为 `bullish`。`deviation_21` 是 CVD 与含当根的最近 21 根均值之差，单位为股。异常区间打断窗口。请按 `available_at` 识别最早可见时间，未封账值仅用于诊断。以上参数仅用于本模块研究。

## 从仓库根目录运行

使用已有项目虚拟环境。自检仅依赖 Python 3.10+ 和项目锁文件中的 Pydantic 2，无需 Longbridge SDK、授权、网络或行情文件。

### 本地自选股监控面板

在仓库根目录运行。已有 `Invoke-AsmPro` 快捷命令时可直接使用第二组命令。

```powershell
$cli = 'examples/algorithm_examples/strategies_showcase/32_asm_pro_us/cli.py'
.\.venv\Scripts\python.exe -B -X utf8 -u $cli dashboard --source longbridge --open

# 也可指定自选股、载入自己的 UTF-8 名单或仅查看本地缓存
Invoke-AsmPro dashboard 0981.HK 0700.HK AAPL.US MSFT.US --source longbridge --open
Invoke-AsmPro dashboard --watchlist .\my-watchlist.txt --source longbridge --open
Invoke-AsmPro dashboard --open
```

默认打开本机 `http://127.0.0.1:8765`（加 `--open` 时自动启动浏览器）。端口冲突可加 `--port 0`，按终端输出访问。关闭标签页后服务仍在运行，回到 PowerShell 按 **Ctrl+C** 停止。仅提供本机只读行情和评分，不连接交易账户。

- **名单**　默认使用 [示例自选股](configs/watchlist.example.txt)。在“管理自选”里可增删代码，多个页面共享本次服务的名单和结果。更改不会写回文件，要长期保留请编辑传给 `--watchlist` 的文件。
- **时钟与数据**　港股按香港时间、美股按美东时间，各自等正盘 15 分钟线收盘后约 10 秒开始检查，跳过午休和休市。首次载入需要预热。页面每 3 秒检查一次本地结果版本，切换视图不会请求券商。默认离线，指定 `--source longbridge` 后走已有只读补数流程，详情注明实际来源。历史快照可浏览，过期数据不排名、不触发提醒。
- **排行榜与走势**　各市场按分差、分差变化或净 RR 降序排列。名次变化只比较同一配置和相同入榜集合的相邻两根线。选中标的可看近 1、3、5 个有数据的交易日，指向折线查看当根分差。图线遇午休、隔夜、缺线或无有效分数时断开。做多线与退出线来自该市场配置。
- **提醒**　分差正负反转、穿越阈值、4 小时趋势翻转和新通过单股检查均沿用 `score --watch`。同一标的同一根线的事件合并展示，最近 200 条保留在本次进程内。点击提醒可定位仍在名单中的标的。桌面提醒需在打开的页面主动授权，仅推送后续新事件。

[桌面预览](output/dashboard-desktop.png) · [窄屏预览](output/dashboard-mobile.png) · [本地服务源码](analysis/dashboard.py)

### 查询单只股票的多空评分

```powershell
# 最新已闭合的正盘 15 分钟线，使用本机长桥只读行情
Invoke-AsmPro score 0981.HK --source longbridge
Invoke-AsmPro score AAPL.US --source longbridge

# 默认仅查本地预热或研究缓存。末根过旧会显示警告
Invoke-AsmPro score 0981.HK

# 从项目根目录直接运行，输出 JSON 供后续处理
$cli = 'examples/algorithm_examples/strategies_showcase/32_asm_pro_us/cli.py'
.\.venv\Scripts\python.exe -B -X utf8 $cli score 0981.HK --source longbridge --json
```

港股前导零仅在此查询入口归一化，例如 `0981.HK` 对应 `981.HK`。单股分析无需把标的加入正式股票池。港股加载 `configs/hk.json` 和基准 2800.HK，美股加载 `configs/enhanced.json` 和配置中的基准。长桥授权默认使用策略目录下的 `.env`，可用 `--env` 指定其他路径。命令不创建交易上下文，不读取账户、下单或修改股票池。

查询在发起请求前固定时间，按当地交易日历过滤未闭合线、午休及盘外数据。仅使用信号开始前已闭合的高周期。联网模式复用本地预热并查询缺少的交易日及最后交易日，历史额度错误 301607 沿用已有后备源。JSON 的 `coverage` 分别列出股票和基准数据来源。历史原生 K 线按收盘可见重算，可能与当时收到的推送不同。离线缓存可以早于最近的交易日，不把缺失的 K 线补成零。

多空分差等于多头分减空头分。输出分项为当根原始分值，综合分还经过高周期、市场环境及平滑处理。按美股增强版配置，分差严格大于 12、净 RR 至少 1.3 且双指数未触发暂停，才可能通过做多检查。分差严格小于 −6 是多仓退出条件。4 小时 Supertrend 和 RSI 仅作辅助观察。

固定初始止损和最近确认阻力目标后，命令按配置的比例费用反推满足净 RR 的价格上限，按市场价位向下取整。这个上限不能替代分差、整手和资金检查。止损、1R 和阻力目标是策略理论触发价，按本根收盘价假设入场，实际分批止盈需要足够股数并按真实成交均价重算。缺少确认阻力或历史窗口不足时显示 `—`。即便单股技术检查通过，仍需另行核对当日选股、账户持仓、冷却、报价和可用预算。

### 持续监控单股评分

```powershell
# 启动时显示一次，随后按当地交易时段刷新。按 Ctrl+C 停止
Invoke-AsmPro score 0981.HK --source longbridge --watch

# 输出 3 轮，每轮一行 JSON，首次快照计入次数
Invoke-AsmPro score AAPL.US --source longbridge --watch --iterations 3 --json

# 未加载 PowerShell 函数时，在仓库根目录直接执行
.\.venv\Scripts\python.exe -B -X utf8 -u examples/algorithm_examples/strategies_showcase/32_asm_pro_us/cli.py score 0981.HK --source longbridge --watch
```

监控在每根正盘 15 分钟线闭合 10 秒后查询，自动跳过午休、节假日及提前收市后的时段。休市启动会先显示最近快照，再等下一交易时段首根线闭合。股票或同批基准迟到时，在收盘后第一分钟内最多再查两次，间隔 10 秒。临时网络错误会输出错误类别并等到下一轮，授权失败会退出。未指定 `--source longbridge` 时每轮仅读本地文件，缓存需要其他流程更新。

每轮展示最近 6 根可用线的分差和时间。JSON 中 `recent` 由早到晚排列，`next_check` 为交易所当地的下次检查时间，`events` 只描述最新一根相对紧邻上一根的变化。

| 事件 | 含义 |
| --- | --- |
| `spread_entry` / `spread_exit` | 分差首次超过做多线或首次低于退出线 |
| `htf_bullish` / `htf_bearish` | 新可见的 4 小时 Supertrend 转多或转空 |
| `entry_opportunity` | 本根新通过全部单股做多检查。分差已达标、净 RR 刚改善时也可出现 |

隔夜、午休、缺线、基准未对齐、预热不足或数据滞后时，不推断跨越断点的变化。同一状态持续时不重复提示。若上一根重算结果改变，可能受影响的提示会被抑制并标记 `comparison_revised`。联网监控在进程内复用此前交易日的预热数据，`coverage` 中的 `reused` 统计复用的在线历史线，当前交易日重新查询。监控不读取账户、不发单，也不在退出后常驻后台。

### 自选股排行榜与趋势反转提醒

```powershell
# 立即输出港股和美股两份排行榜
Invoke-AsmPro score 0981.HK 0700.HK AAPL.US MSFT.US --source longbridge

# 按最近一根分差变化排名，持续监控，Ctrl+C 停止
Invoke-AsmPro score 0981.HK 0700.HK AAPL.US MSFT.US --source longbridge --watch --sort change

# 从仓库根目录读取示例名单，按市场各看前 5 名。可复制文件后编辑自己的名单
$asm = 'examples/algorithm_examples/strategies_showcase/32_asm_pro_us'
$list = "$asm/configs/watchlist.example.txt"
Invoke-AsmPro score --watchlist $list --watch --source longbridge --top 5

# 不依赖 PowerShell 函数，输出一次 JSON
.\.venv\Scripts\python.exe -B -X utf8 -u "$asm/cli.py" score --watchlist $list --source longbridge --sort rr --json
```

传入多个代码，或指定 `--watchlist`、`--sort`、`--top` 中任一选项，均使用榜单视图。仅传一个代码仍显示单股详情。名单在启动时读取一次，使用 UTF-8 文本，支持空白、英文逗号和 `#` 行尾注释。文件与命令行代码合并后统一大小写、去除港股前导零并去重。省略 `--source longbridge` 仅查询本地缓存。

| 排名选项 | 优先显示 |
| --- | --- |
| `--sort spread`（默认） | 多头分减空头分最大的股票 |
| `--sort change` | 分差相对紧邻上一根 15 分钟线增加最多的股票，仍可能处于空头优势 |
| `--sort rr` | 按收盘价估算的做多净盈亏比最高的股票，缺少净 RR 时不参与该榜 |

按指定字段降序，同值时依次按其余的分差、变化、净 RR 降序和代码升序排列。升降为上轮名次减本轮名次，正值表示上升。只比较相邻时段、配置和可排名名单相同的两轮。缺线、午休或隔夜后首根不计算分差变化。基准本身、行情滞后、预热不足、同批基准缺失或未对齐的标的会标明未排名原因。排名只用于观察，不改变正式策略的候选排名、入场或仓位规则。

监控启动时输出所有市场，此后只刷新到期的市场。每轮固定同一个查询截止时刻，每个市场共用一次基准计算，缺数时仅重查未到齐的代码。`--iterations` 统计输出轮数，首次也计入。下一次检查时间用本机时区，榜单收盘时间用交易所时区。

提醒覆盖完整名单，包括被 `--top` 隐藏的股票。相邻两根分差从负数变为正数或从正数变为负数时分别标记 `spread_positive` 或 `spread_negative`，等于零时不推断反转。另行提示 4 小时 Supertrend 转向、分差越线和新通过做多检查。变化依据最后两根已闭合线，启动快照可能展示最近收盘时的事件。提醒仅输出到终端或 JSON，不发送外部消息或委托。

使用 `--json` 时每轮一行，`markets` 中每个市场的 `ranking` 包含展示范围内的评分详情、`rank` 和 `rank_change`，`excluded` 列出未排名原因，`alerts` 保留全名单提醒。

### PowerShell 快速开始

在仓库根目录打开 PowerShell，直接使用项目的 Python。无需激活虚拟环境或修改脚本执行策略。命令名放在选项前面，每个子命令都有独立的 `--help`。

```powershell
$s = 'examples/algorithm_examples/strategies_showcase/32_asm_pro_us'
$python = '.\.venv\Scripts\python.exe'
$cli = "$s/cli.py"
& $python -B -X utf8 $cli --help
& $python -B -X utf8 $cli doctor
& $python -B -X utf8 $cli doctor --config "$s/configs/original.json"
& $python -B -X utf8 $cli backtest --help
& $python -B -X utf8 $cli broker --help
```

查看[长桥模拟盘](#单日长桥模拟交易)最近的本地记录时，注意返回的美东日期 `day` 和 UTC 写入时间 `health.at`。首次运行前还没有心跳文件，命令会返回退出码 2。指定日期时只读取当天的文件。

```powershell
& $python -B -X utf8 $cli broker status
# 查看已有的历史记录
& $python -B -X utf8 $cli broker status --day 2026-12-14
```

| 任务 | CLI 命令 | 主要代码 |
|---|---|---|
| 配置和数据质量 | `doctor`、`data-audit` | `paths.py`、`doctor.py`、`diagnostics.py` |
| 信号和解释 | `signal-dump`、`explain` | `diagnostics.py`、`strategy/original.py`、`strategy/enhanced.py` |
| 选股、扫描和回测 | `universe`、`scan`、`backtest` | `strategy/universe.py`、`strategy/scan.py`、`engine/backtest.py` |
| 研究、回放和本地模拟 | `research`、`replay`、`paper-local` | `studies/history/research.py`、`engine/replay.py`、`engine/paper.py` |
| 只读行情 | `fetch`、`watch` | `data/quotes.py`、`data/fetch.py`、`data/watch.py` |
| 长桥模拟盘 | `broker check / prepare / verify / run / recover / status` | `broker/cli.py`、`broker/data.py`、`broker/history.py`、`broker/paper.py`、`broker/recovery.py` |

`cli.py` 负责选择命令和解析参数。`cli_workflows.py` 管理回测输出、行情连接及本地账本的打开和关闭。原有 `doctor.py`、`broker_data.py` 和 `broker_paper.py` 仍支持直接运行。

### Bash（Linux 或 macOS）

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
| 分支 | original 固定 RR 1.2，enhanced 运行门槛由 `min_rr` 指定，预登记研究 R1 的增强版固定为 1.8 |
| 时段 | America/New_York，XNYS 正盘，执行 1m、信号 15m、趋势 240m、选股 1d |
| 权重 | 趋势 28%、动量 28%、结构 22%、参与度 10%、RR 12% |
| 股票池 | 美股增强版从 800 只普通股中按综合质量选前 250，昨收至少 10 美元，前 20 个完整交易日平均成交额至少 1 亿美元 |
| 基准 | SPY.US 为独立基准，和 QQQ.US 一起判断是否暂停新增多仓 |
| 资金 | 增强版共享 100,000 USD，单笔风险 0.40%，单股上限 15%，合计计划风险 1.50%，日亏损触发值 1.50% |
| 成本与持仓 | 单边 3 bp，允许隔夜，默认只做多。美股增强版可选做空，不加仓 |

`config.py` 中的 `load_config(path)` 返回只读的 `Config`。风险比例用小数，费用用基点。旧文件可以省略 `dual_index_pause`、`spy_trend_filter`、`spread` 和 `two_stage`。重复键、未知字段、非有限数和隐式字符串转换均被拒绝。五项权重必须为正且和为 1。风险上限只允许收紧。哈希根据校验后按键排序的 JSON 计算，文件路径、缩进和键顺序不参与计算。请同时记录策略版本与配置哈希。

这些参数用于冻结研究口径。日亏损阈值用于后续停止新增风险，不能保证最大损失。

### 美股做空开关

在 [configs/enhanced.json](configs/enhanced.json) 最外层将 `"allow_short": false` 改为 `"allow_short": true` 即可启用双向交易。省略或设为 `false` 时禁止新开空仓。只接受 JSON 布尔值。美股 original、两阶段入场和港股不启用做空。运行 `Invoke-AsmPro doctor` 可离线检查实际配置和哈希。

| 动作 | 分差条件（多头分减空头分） | 其他要求 |
| --- | --- | --- |
| 开多 | 大于 +12 | 做多净 RR ≥ 1.3，双指数未触发暂停，目标为已确认阻力下方 |
| 平多或撤待开多单 | 小于 −6 | 不受冷却限制 |
| 开空 | 小于 −12 | 开关已启用，做空净 RR ≥ 1.3，目标为已确认支撑上方 |
| 平空或撤待开空单 | 大于 +6 | 不受冷却限制 |

空头阈值分别取 `-spread.entry_above` 和 `-spread.exit_below`，门槛等号不触发，净 RR 等号通过。分差为 −8 时可以平多，不能开空。持仓、未结订单或同批刚平仓都会阻止反手。两侧共用 6 根意图冷却、每笔 0.4% 风险、单股 15% 市值、组合 1.5% 计划风险和日亏损锁。开启 SPY 方向过滤时，做空要求基准高周期空头排列。关闭方向过滤仍核验同批基准。资金优先级按本方向分差优势与净 RR 的同批百分位等权计算，平分时沿用日内综合排名，日内排名对空头使用向下偏离和跌破开盘区间低点。

空头止损在上方，首档目标为成交均价减 1R，第二档取最近已确认支撑上方的目标价。首次止盈后保护价只向下收紧，同分钟同时触及止盈和止损时优先止损。账户快照用负股数表示空仓，卖空所得和等额自有资金冻结，浮亏额外占用可用资金。回测处理拆股、股息负债和双边交易费，未模拟历史借券可得性、借券费、强制召回或券商保证金规则。跳空亏损可能超过计划风险。

启用后 `score` 和自选股榜单在分差为负时展示空头技术检查、做空净 RR 和支撑目标，单股的 `levels.rr_floor` 为技术净 RR 对应的卖出价下限。分差榜仍按有符号数降序。`short_entry`、`short_opportunity`、`short_exit` 分别表示分差下穿开空线、新通过做空检查和上穿平空线。评分查询不验证账户或券源。

长桥仅支持现有美股模拟盘入口。开空前检查策略与券商均无该股持仓和外部委托，按 [长桥预估可交易数量接口](https://open.longbridge.com/zh-CN/docs/trade/order/estimate_available_buy_limit) 的 Sell 方向查询，使用 `margin_max_qty` 限制整股数量。查询失败、数量缺失或不足 1 股时不提交。开空使用限价卖单，回补只允许买回已核对的自有空仓。模拟账户权限及实际回报需另行验证。

**切换时点**建议选在新交易日盘前。配置变更后须重新生成该日预热快照并核验，已绑定的同日账本不能直接换配置。次日关闭开关仍可接管并保护已核对的隔夜空仓，不会强制平仓。切换本地模拟时使用独立账本。配置开关不授予券商写入权限。

### 美股多空组合对照

运行 `Invoke-AsmPro spread-study --directions --start 2026-12-15 --end 2026-12-22 --workers 7`，用本地历史归档比较只做多、只做空和共用资金的双向组合。三组均按决策后的下一分钟收盘价估算入场，另测每边 5 和 10 bp 滑点。运行时无需修改 `allow_short`，不会连接券商。详见[方向对照研究](docs/DIRECTION_STUDY.md)。

运行 `Invoke-AsmPro spread-study --short-regimes --start 2026-12-15 --end 2026-12-22 --workers 7`，在相同回放下对比 SPY、QQQ 走弱与空头独立风险上限。需要两只 ETF 同期的本地分钟分片，准备命令、17 组结果及限制见[市场环境与空头风险预算研究](docs/SHORT_REGIMES.md)。这些实验规则仅在研究账本中使用。

运行 `Invoke-AsmPro spread-study --long-risk --start 2026-12-15 --end 2026-12-22 --workers 7`，使用同一批本地行情，比较动态缩小新多仓、暂停新增多仓和主动做空。输出各段的净收益、最大回撤与平均资金利用率。详见[市场走弱时怎样控制美股多头风险](docs/LONG_RISK.md)。

运行 `Invoke-AsmPro spread-study --entry-upgrade --start 2026-12-15 --end 2026-12-22 --workers 7`，从旧门槛重建全池候选，离线比较原策略、仅提高入场门槛、提高门槛并叠加双指数暂停。报告列出开仓次数、完整平仓周期胜率、净收益、最大回撤和平均资金利用率。详见[美股入场调整对照](docs/ENTRY_UPGRADE.md)。

运行 `Invoke-AsmPro spread-study --entry-risk --start 2026-12-15 --end 2026-12-22 --workers 7`，对照单项门槛、分差和净 RR 排序、双指数暂停及隔夜限仓。详见[入场和隔夜风险研究](docs/ENTRY_RISK.md)。

[隔夜风险对照](docs/OVERNIGHT_RISK.md) 使用 `Invoke-AsmPro spread-study --overnight-risk --frozen-momentum --start 2026-12-14 --end 2026-12-24 --workers 8`，比较固定、ATR、历史跳空、趋势与浮盈、持仓相关性五组限仓。新日期无对应动量归档时省略 `--frozen-momentum`。正式策略保留单股 7.5%、组合 50% 的隔夜上限。

运行 `Invoke-AsmPro spread-study --holding --start 2026-12-14 --end 2026-12-24 --workers 6`，离线对照五种持仓方案。美股增强版通过 `spread.overnight_limits.trail` 设置多仓保护。切换需要新交易日快照。详见[持仓研究与适用边界](docs/HOLDING.md)。

| 值 | 分批止盈与剩余仓位 |
|---|---|
| `signal`（默认） | 首次止盈后使用 15 分钟移动保护 |
| `hourly` | 首次止盈、仍盈利的隔夜多仓按完整小时最低价保护 |
| `runner` | 新多仓成交后按 1R、2R 各止盈三分之一，第二批完全成交后按完整小时最低价保护剩余仓位 |

三种模式都保留入场净 RR 复核、保本、硬止损、分差退出和尾盘双限。已生效的保护价不会下调。小时线缺失时不收紧小时保护。跨日接管保留旧仓的原始目标和止盈进度。

### 增强版分差模式

[RSI65 分批入场对照](docs/SPLIT_ENTRY.md) 比较立即全额、70/30 与 50/50 回撤、顺势突破及 VWAP 自适应分批。运行 `Invoke-AsmPro spread-study --split-entry --frozen-momentum --start 2026-12-14 --end 2026-12-24 --workers 6` 复现。没有同区间动量报告时省略 `--frozen-momentum`。正式策略保持立即买入通过风险复核的全部计划股数。

[RSI65 入场执行对照](docs/ENTRY_EXECUTION.md) 比较立即入场、限价回撤、5 分钟价格确认和 VWAP 自适应等待。运行 `Invoke-AsmPro spread-study --execution --frozen-momentum --start 2026-12-14 --end 2026-12-24 --workers 6` 复核已封存的 B 组信号、执行成本及错失机会。没有同区间动量报告时省略 `--frozen-momentum`。仅离线研究，正式策略仍立即复核入场。

旧研究 `Invoke-AsmPro volatility-study` 绑定原配置哈希 `e4432f2c…`，当前正式配置会触发基线不符保护。可查阅 2026 年 12 月 21–23 日连续收盘归档的[波动率仓位样本外复核](docs/SIZING_STUDY.md#波动率仓位样本外复核)。`--calibration` 只验证 17–18 日旧样本，`--watch` 在本机等待已有的决策和盘口归档，不会启动券商进程。

使用 `Invoke-AsmPro spread-study --sizing --start 2026-12-17 --end 2026-12-18 --source depth` 复核[多空分差与动态仓位](docs/SIZING_STUDY.md)。仅离线比较仓位和排名，分别列出入场价格、股数、退出和换股的盈亏贡献。

使用 `Invoke-AsmPro spread-study --opportunity` 复核首次机会与预算恢复后的买入时机。详见[机会时效性与防追高排名](docs/OPPORTUNITY.md)，含卖一配对、动态仓位和已实现损益对照。实验不改变正式排名。

使用 `Invoke-AsmPro spread-study --lifecycle` 研究多空分差速度、加速度和信号持续时间。详见[连续信号去重、首次入选与资金约束](docs/SPREAD_LIFECYCLE.md)。该选项只影响离线研究，不改动交易配置。

查看[多空分差的构成与实际效果](docs/SPREAD_DESIGN.md)。`Invoke-AsmPro spread-study` 支持按项分解、独立入场和排名对照、决策后卖一核验与滑点压力测试。只读取本地记录。

关于第 5、10 和 15 分钟的离线比较，见[分差信号时序研究](docs/SPREAD_TIMING.md)。研究快照不接入交易。

[enhanced.json](configs/enhanced.json) 启用 `spread.entry_above=12`、`spread.exit_below=-4`、`spread.ranking="quality"` 和 `min_rr=1.3`。默认只做多时，`spread.entry_momentum="rsi65"` 让入场评分中的 RSI 提前饱和，入场筛选和候选排名使用独立平滑的 `entry_spread`。原 `score_long - score_short` 仍记为 `spread`，供趋势展示与退出使用。两者均比较未四舍五入的数值。设为 `"original"` 或省略该字段可恢复共用原分差。启用双向交易时仍使用原分差。

| 每根 15 分钟线闭合后 | 默认只做多时的处理 |
|---|---|
| 入场分差 > 12 且净 RR ≥ 1.3，双指数未触发暂停 | 通过技术筛选。当根即可入选，按决策后的首个有效报价复核。 |
| 入场分差 ≤ 12 且原分差 ≥ −6 | 不产生新入场，不触发分差退出。原有保护和止盈仍然有效。 |
| 原分差 < −6 | 对未成交买单请求撤销，对已有多仓发出全退意图。冷却不拦截退出，不开空仓。 |

例如入场分差为 13，若净 RR 为 1.3、未暂停新增多仓且数据与账户条件通过，可以入选。之后原多头 40 分、原空头 46 分时分差恰好为 −6，继续持有。若原空头升至 46.01，才触发分差退出。

保留五项综合评分、历史预热、SPY 同批可见性、有效量能、可执行时段、资金风控和六根意图冷却。无额外的绝对分、RSI、上穿、回踩或观察期要求。净空间不足只影响当根。基础顺序按分差、净 RR、4 小时 Supertrend 是否看多、RVOL 依次降序，最终按代码升序。Supertrend 使用信号开始前已闭合的高周期。综合排名将基础名次、日内价格位置和趋势持续性等权合并，作为新优先级的平分决胜规则。缺失因子按中性处理，同分沿用基础名次，详细口径见[动态持仓与运行核对](docs/DYNAMIC_ALLOCATION.md)。

查看 `results` 中的 `entry_mode`、`spread`、`entry_above`、`exit_below`、`spread_exit` 和 `rr_long`。只有 `candidate=true` 才产生计划。空仓扫描可重复列出同一只股票，实际委托另受持仓、未完成订单和可用资金限制。

### 资金优先级与隔夜多仓

`spread.ranking="quality"` 将同批可交易候选的方向分差和净 RR 分别转为百分位，再等权排序。并列沿用综合排名。排除已有持仓、挂单、同批卖出或被账户限制的股票后重新计算百分位。排序不设置额外门槛。改为 `"combined"` 可保留原综合排名。

默认 `spread.overnight_limits={"single":0.075,"portfolio":0.5}`。最后一个可执行的 15 分钟批次停止新开多仓，正常日为美东 15:45，提前收盘日按实际收盘时间倒推。先处理保护和分差退出，再以当时净值与策略本金的较小者为基数，按持仓市值将单股压至 7.5% 以内，若剩余组合高于 50%，同比缩减至目标，股数向下取整。只减不加，不替换已在处理的退出。

减仓使用 `overnight_reduce`，账本中的 `overnight_review` 记录目标减量、缺价和未结委托。长桥模拟盘等决策后的新报价才可提交。断线、缺报价、未成交、在途委托或价格变动会使实际敞口偏离目标。前日未完成的减仓不在次日转成全平。移除 `overnight_limits` 可关闭尾盘限仓并恢复原入场时段。配置变化后须重新准备快照，已有账本禁止同日换绑。

### 增强版两阶段入场

对照配置 [simple.json](configs/simple.json) 保留 `"two_stage": {"mode": "simple", "min_score": 50, "watch_bars": 3}`。离线回测可用 `--config` 指定此文件。以下规则只适用于该对照模式。

1. **达标即检查**。15 分钟线闭合后，多头评分 ≥ 50 且 RSI(14) > 50 即检查净盈亏比。若净 RR ≥ 1.3，当根直接入选。上穿、加速、分差、趋势分、动量分、震荡状态、回踩和收阳均无单独门槛。
2. **空间不足再等**。若净 RR 不足或缺有效目标，当天最多等紧接着的 3 根线。每根重新计算止损、目标与扣费后净 RR。RSI > 50 且净 RR 达标即可确认，不重复要求评分达到 50。观察期内重复达标不重置时钟。到期后必须重新满足起始条件。
3. **顺势优先**。同批候选先排上一已闭合 4 小时 Supertrend 看多的标的，再排其他标的。组内依次按多头分、净 RR、RVOL 降序及代码升序。Supertrend 不决定入选，仍严格检查高周期的完整性和可见时间。

例如 10:00 多头评分 51，RSI 为 54，若净 RR 为 1.4，当根入选。若只有 0.8，可在 10:15、10:30、10:45 重新检查。11:00 不能沿用此前的观察。

保留预热、成交量数据、SPY 时序、账户、冷却、可执行时间及首个报价复核。缺线、行情冲突或跨日不沿用旧观察。只有成功发出入场意图才开始六根冷却。无账户扫描可能重复报告同一标的。

决策记录中 `signal_long` 是当根技术提醒，`candidate` 才表示通过入场检查。用 `entry_mode`、`entry_stage`、`watch_end` 和 `watch_age` 核对模式、状态、起始线及观察根数。直接入选时没有观察起始线。重启仅恢复和已发布记录一致的观察。

旧两阶段配置省略 `mode` 或使用 `pullback` 时保持原规则和哈希，要求 Supertrend 看多、评分上穿或加速并等待回踩收阳。`spread` 和 `two_stage` 不能同时启用。两者均未设置时保留旧版单根 67 分规则。原版与 R1 研究参数不变。

### 增强版净盈亏比

[configs/enhanced.json](configs/enhanced.json) 的 `min_rr` 接受大于零的有限数值。2026-12-15 运行设置为 `1.3`，同时设置 `spy_trend_filter` 为 `false`。用 `Invoke-AsmPro doctor` 查看当前文件的实际参数和哈希。

信号时按扣除费用后的可用盈利空间与止损风险之比筛选。首个可见报价到达后，按实际报价和费用再次核算，低于门槛仍会拒绝买入。降低门槛可能增加合格候选，不改变单笔风险预算、仓位上限、止损或目标价计算。原版和 R1 对照研究继续使用各自登记的门槛。

更改 `spread`、`two_stage`、`min_rr`、`dual_index_pause` 或 `spy_trend_filter` 会改变配置哈希。若已生成当天快照但尚无当天账本，请先运行 `Invoke-AsmPro broker prepare`，然后执行 `Invoke-AsmPro broker verify --day $day`。若已有账本，沿用原设置完成当天管理，不删除或改写账本绑定。

### 双指数同步走弱暂停新增多仓

[enhanced.json](configs/enhanced.json) 已启用 `dual_index_pause`。旧配置省略该字段时关闭。它与下方的 `spy_trend_filter` 独立，关闭 SPY 的 4 小时趋势过滤不会取消双指数检查。

每批用信号开始时已闭合的上一根正盘 15 分钟线。对 SPY 和 QQQ 分别检查该线收盘价是否严格低于该线开盘价和当日正盘开盘价。两者同时满足，当批就暂停新开多仓，不要求连续两批确认。例如美东 10:15 的决策检查 09:45–10:00 的线。下一批重新判断，不补发被拒的信号，也不消耗冷却。已有仓位的退出、保护和已提交委托的管理继续执行。

批次和个股诊断中的 `dual_index` 记录 `previous_end`、两只 ETF 的价格及可见时间、`ready` 和 `paused`。暂停时个股拒绝原因含 `dual_index_pause`。当日首批或缺少有效指数数据时标记 `first_batch` 或 `missing_index`，该规则不单独拦截，不借用更早的线。原有 SPY 数据完整性检查仍有效。

配置在进程启动时读取。首次使用新配置时，按上文重新准备快照并核验订阅。两只 ETF 不占 250 个普通股名额。已有旧账本可按原哈希核对并交接隔夜持仓，同日禁止换配置续跑。

### SPY 大盘趋势过滤

编辑 [configs/enhanced.json](configs/enhanced.json) 顶层的 `spy_trend_filter`，使用 JSON 布尔值。配置在进程启动时读取。

| 设置 | 对普通股新开多的影响 |
|---|---|
| `true`（旧配置缺省值） | 要求 SPY 上一段已闭合的 4 小时线满足收盘价 > EMA55 > EMA200。否则同批所有普通股都无法通过，拒绝原因是 `spy_not_bullish`。技术信号仍可出现。 |
| `false` | 取消 SPY 多头方向要求。个股仍按所选入场模式检查。 |

两种设置都要求同批 SPY 可见、高周期对齐且至少预热 200 根。缺失、过期或预热不足仍会以 `spy_missing`、`spy_stale` 或 `spy_warmup` 拒绝入场。SPY 继续订阅。该开关不改变盘前股票池、已有持仓保护或已发委托管理。原版指标和预登记研究 R1 保留原有规则。

```powershell
# 已定义 Invoke-AsmPro 时，离线检查当前配置
Invoke-AsmPro doctor | ConvertFrom-Json | Select-Object min_rr, spread, dual_index_pause, spy_trend_filter, config_hash
```

旧配置缺少此项时按 `true` 处理，保留原哈希。建议在新交易日准备前切换。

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
- `strategy/indicators.py` 复用 IAF 的 `WilderAverage`。ATR 以首根高低差起算，RSI 与方向移动从首个差分起算。未初始化值在 CSV 中留空。ATR 缺失期间采用原版的收盘价 1% 备用值，实际零波幅不替换。MACD 柱标准差为零或窗口不足时 z 为 0。RSI 双向平盘沿用本地 29 号的零损失优先口径。成交量代理按实体方向赋号。原版导出允许 Volume 列中缺值，部分分钟缺量时整段标为缺量，参与度为 55，动量的成交量贡献为 5。实际零量仍参与均量计算。默认数据审计保持严格。
- `strategy/structure.py` 使用确认时点入队的高低枢轴，保留中心和确认时间。每侧最多 24 个。相同极值取最后一个，区域强度用截断前的值比较。BOS 用收盘穿越，扫荡排除当前根。初始止损取更远的结构或 ATR 保护价。
- `strategy/signals.py` 分别导出双向趋势、动量、结构、参与度、RR 得分、加权基础分、高周期分、环境调整后的合成分、EMA3 分数和分差。置信度只是评分。两方向共用一个标的内的冷却时钟，`bars_since_signal` 是本根触发前的距离，未发生过信号时为上游初值 100000。信号过滤、上穿、加速、强信号各自留列。
- `signal_long` 和 `signal_short` 是原始图表信号。预热期间也输出诊断，`long_after_warmup` 额外要求窗口就绪且没有同根退出，不代表委托或成交。图上方向独立于账户。覆盖信号先更新地图，随后沿用上一根的活动跟踪线参与收盘退出判定。`checked_trail` 记录检查时的线，`active_trail` 记录检查后的线。退出理由可同时包含多个条件，按 `|` 分隔。退出后仍保留上一次地图。
- `strategy/original.py` 按标的独立消费阶段 02 事件。拆股或股息生效后转换图上价位。收到迟到数据、冲突或公司行动后，下一次按时决策重建可见的价格、成交量、枢轴和高周期因子，已发布的分数、信号冷却和地图历史不追溯改写。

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

默认使用 enhanced 配置中的净 RR 和大盘方向设置。做单项对照时在命令末尾加 `--disable simple_momentum`，也可一次列出多个开关。复现结果时应同时保存基础配置哈希和 `switches`。

| 开关 | 启用时 | 关闭时 |
|---|---|---|
| `previous_htf` | 信号开始时已闭合、决策时可见的上一高周期 | original 的历史合并口径，同时用于 SPY |
| `spy_filter` | 检查 SPY 的同批可见性、时段和预热，多头方向由配置 `spy_trend_filter` 决定 | `explain --disable spy_filter` 仅用于诊断，跳过全部 SPY 检查 |
| `slot_rvol` | 过去 20 个有效美东同一时段的均量，跳过半日市未安排时段 | 原版 34 根量比参与度 |
| `simple_momentum` | RSI、柱 z 分数和实体分别占 50%、30%、20% | 原动量分 |
| `resistance_rr` | 最近已确认枢轴扣除缓冲，净 RR 至少达到 `min_rr` | 原版 TP2 与 1.2 门槛 |

输出为一行 JSON。用 `available_at`、`htf_end`、`htf_available_at`、`spy` 和 `rvol_dates` 核对数据范围。正常交易日缺同期、历史不足、基线为零或当前无量均拒绝。当前没有按时闭合的信号线时返回 `no_on_time_signal_bar`，不回退到旧信号。缺公司行动文件或覆盖范围未经核实会标记在 `action_coverage`。

结构分仍使用最强区域。`stop_source` 说明止损锚点来自已确认支撑或最近八根低点，`stop_rule` 标识最终采用的候选。`pivot_target_long` 含最近阻力的价格、中心和确认时刻，即使过近也不越过。`net_long` 的 `risk`、`room`、`rr` 分别为每股净风险、到目标的净空间和二者之比。缺目标时对应的 RR 组件得 0 分。关闭阻力规则时仍显示净空间供对照。

`signal_long` 为技术信号，`checks` 和 `rejected` 列明入场条件及未通过原因。`candidate` 通过才产生冻结价位的 `plan`。`missed_crosses` 累计被拦截的上穿。命令假设无历史入场意图，默认空仓且没有待买单，`--held` 和 `--pending-entry` 仅指定查询时点快照。逐批调用时只有显式调用 `Enhanced.record_intent` 才启动该标的六根冷却。此操作只记内存状态。

`Levels.review` 以同一净值、可用现金和冻结价位估算数量上限，首个可见报价复核只能减量或拒绝。可传入整单费用函数 `order_fee(side, price, quantity)` 替代比例成本。这里没有资金占用、持仓变化或撮合，净 RR 也不代表分批退出后的实际盈亏比。

## 阶段 05 · 盘前股票池与同批排名

美股增强版使用 [800 只普通股名单](universe_candidates.csv)。保留 2026-12-15 版本的 300 只（包括 28 号全部 44 只），按 2026-12-21 同日的 [iShares IVV 持仓](https://www.ishares.com/us/products/239726/ishares-core-sp-500-etf/latest-holdings.csv) 补入 201 只，再从 [IJH 中盘股持仓](https://www.ishares.com/us/products/239763/ishares-core-sp-midcap-etf/latest-holdings.csv) 补入 299 只。新增证券限定 NYSE 或 NASDAQ，美元计价和交易，`Type=EQUITY`、`Asset Class=Equity`，持仓市值为正，代码为 1–5 个大写英文字母。各来源按持仓市值降序、代码升序去重补足。基金权重和行业仅用于整理母池，不进入盘前评分。

**盘前综合质量排名**由 [enhanced.json](configs/enhanced.json) 的 `universe.ranking = "quality"` 和 `max_symbols = 250` 控制。以美东上一交易日收盘为截止，先筛选 20 个完整交易日、昨收至少 10 美元、20 日日均成交额至少 1 亿美元的普通股。对合格股票的下列三项分别计算从低到高的百分位，并列取平均名次。三项等权平均得到 0–1 的 `quality_score`。同分按平均成交额降序，再按代码升序。最多选 250 只，合格不足时全部入选。

| 维度 | 值 | 解释 |
|---|---|---|
| 流动性 | `average_turnover` | 20 日日均成交额，优先使用原始成交额 |
| 持续放量 | `volume_ratio_5_15` | 最近 5 日成交量中位数除以前 15 日中位数。两个区间不重叠，缺量或基线为零时该项得分为零 |
| 趋势稳定性 | `trend_consistency_10` | 最近 10 个日收益率的均值除以均方根。平盘记零，只做多时偏好持续上涨，开启双向时按绝对值比较 |

三个百分位分别记录在 `turnover_percentile`、`volume_percentile`、`trend_percentile`。盘前排序决定监控范围，盘中分差、净 RR、资金分配和持仓风控仍沿用原规则。SPY、QQQ 和池外已有持仓及待核对委托另行监控。增强版上限可设 30–300，`universe.ranking = "turnover"` 可恢复按成交额排序。旧配置省略该字段时保持旧哈希。

母池固定存放在本地，日常准备无需下载基金文件。固定名单有幸存者偏差，历史研究使用当时冻结的成员和日线，不能用新名单倒推。采用未复权数据，拆股等公司行动可能影响价格趋势与放量值。以下 12 月 4 日示例使用扩容前的缓存和名单。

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
- 指定日线时使用该来源选股。未指定时从 `--bars` 聚合完整正盘日线，缺分钟不会填补。成交额缺失时按当日收盘价乘日总量估算，`estimated_days` 给出估算天数。要求前 20 个连续交易日都完整，按未复权昨收和平均成交额筛选，再按配置排名。

### 如何核对扫描结果

`universe` 每天输出一次 `cutoff`、`selected`、`excluded` 和 `monitor`。后者包含入选股、SPY、开启双指数暂停时的 QQQ、`--held-symbols` 和 `--pending-symbols`。这两个参数是本地静态快照，不访问账户。持仓及未完成订单标的只监控，不能重复入场。

`scan` 要求带 `--timestamp` 的分钟缓存，可用 `--actions` 加载公司行动。`--daily` 只用于选股，指标预热仍需连续的分钟历史。每个 15 分钟收盘输出盘前名单、各标的 `results`、拒绝原因和排序后的 `candidates`。综合排名可核对 `base_rank`、`rank` 和 `intraday.values`。扫描不会发送意图或分配资金。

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
3. 每 15 分钟使用已闭合信号更新退出与跟踪价。先按排名筛选同批候选，以可用现金和剩余风险预算中更紧的比例缩量。整股取整后若有订单达不到最低金额，移除末位并重算，最后逐笔复核并冻结。动态模式计入已持仓的计划损失和未成交买单余量，不限制固定只数。只在发出意图时记冷却。超时等待不允许回溯开盘成交，过期批次直接拒绝。
4. 同一时间戳的下一分钟开盘排在收盘决策之后。只从按时到达的历史分钟中单独投影 Open 作为首个报价代理，属于理想化研究假设。撮合器在开盘看不到本分钟最高、最低、收盘和总量。先处理未执行退出，再对买入执行净 RR 和股数复核。迟到的历史分钟只更新后续因子。
5. 使用实际成交均价 F 和冻结保护价 S。在 F+(F−S) 和冻结目标 T 各卖原始成交量的三分之一。第一次止盈后从下一执行事件起至少保本，此后按闭合信号的最近十根最高价减 1.2 ATR 单向收紧。分差模式按 `spread.exit_below` 触发评分退出，默认严格低于 −6。旧模式仍在多头分 ≤ 48 或空方领先严格超过 4 分时全退。保留隔夜持仓，日内对照按交易所实际收盘前 15 分钟安排退出。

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
- 盘中只订阅前一交易日收盘冻结的池、`--held-symbols`、`--pending-symbols` 和环境指标所需的 ETF（默认 SPY、QQQ）。只消费已确认分钟，使用读取完成的时刻记录可见性。本日旧文件不会替代在线接收。检查 `coverage`、`errors` 和新发布的 `batches`。盘中轮询通常晚于理论分钟结束，迟到线只供后续历史使用，不能补发候选。观察命令使用阶段 05 的默认零等待，实际发布时间与评分截止时间分列。
- `watch.WatchTask` 继承 IAF 的 `Task`，可用 `app.add_task(task)` 注册。每分钟调度 `run(context)`，由 `sink` 接收报告，不读取账户。沿用 `MarketStream`、`Enhanced.evaluate_batch`、`freeze` 和 `scan_batch`。回测沿用阶段 06 本地执行适配器，确保下一分钟开盘、止损优先、跳空、部分成交与共享账本顺序一致。观察任务不撮合。

### 长桥历史 K 线额度用尽时自动补数

`cli.py broker prepare` 和 `cli.py fetch --source longbridge` 先读取已有缓存。长桥历史 K 线请求明确返回业务码 `301607` 时，自动调用框架的 `yahoo_candles`。无需额外参数。以券商返回的业务码为准，不按本地 1,000 个代码计数，因为其他进程也会使用同一账户的额度。同一行情客户端按美东年月及标的记住此次拒绝，其他股票仍优先查询长桥。跨月或重启后，缺少的分片重新尝试长桥。

| 使用场景 | 补数和核对方法 |
|---|---|
| 盘前筛选 | 用 Yahoo 日线的收盘价乘成交量估算成交额，记入 `estimated_days`。仍要求连续 20 个完整交易日。 |
| 盘前预热 | 近 60 个自然日使用真实 15 分钟线。更早日期用 1 小时线按 XNYS 正盘聚合 4 小时和日线，缺小时按缺失日期范围再补拉一次。仅使用完整时段，保留收盘短段。小时线不进入 15 分钟评分、RVOL 或分钟撮合。 |
| 分钟修复与历史下载 | 只使用真实 1 分钟线。已缓存的分钟优先，15 分钟修复须集齐 15 根。Yahoo 的分钟历史受保留期限限制，超出范围可能无法修复。 |
| 盘中交易 | 订阅、实时推送、成交报价和订单仍使用长桥。鉴权失败、限流、网络故障和普通空响应不会触发 Yahoo 切换。 |

查看盘前 `selection.json` 的 `yfinance_history`（标的与周期）、`missing_hourly`（仍缺的 UTC 小时起点）和 `warnings`。盘前统计的 `unresolved` 是缺少真实 15 分钟线的数量，包括仅有小时线的早期日期。须结合高周期覆盖数判断。Yahoo 分片记录来源和触发码，旧长桥数组缓存仍可读取。分钟下载结果的 `sources` 给出各数据源行数，Parquet 内保存逐行来源。主请求无法补齐时报告 `yfinance_unavailable`，可选分钟修复失败时保留缺口。

Yahoo 请求使用 `auto_adjust=False` 和 `prepost=False`。历史拆股口径可能与长桥未复权数据不同，快照标注 `yfinance_history_price_basis_unverified`，分钟记录标注 `assumed_raw`。历史收盘可见时间是研究假设。涉及公司行动时须核对数据口径，不能把混合数据等同于完整长桥历史。

## 阶段 08 · 离线对照研究

先阅读[预登记方案](docs/RESEARCH_PLAN.md)和[本轮结果](docs/RESEARCH_RESULTS.md)。按以下命令在仓库根目录复跑，依赖本机已有的行情文件。每次为 `--output` 选择未占用的文件名。程序禁止覆盖，不会发起网络请求。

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
- 联网命令默认注释。历史补齐的分片与离线示例的输入快照分别保存，使用前按阶段 07 核对缺口。盘中命令需设置 `firstDay` 为首次影子运行的美东交易日（YYYY-MM-DD），替换预热、成员和日线路径，使用本机已有行情授权。恢复时保持原首日。只在当前 XNYS 交易日开盘后运行，按本机接收时间保存首日起的只读行情。监控集合包括退池持仓、未完成订单和环境指标所需的 ETF（默认 SPY、QQQ）。每轮后等待 60 秒，收盘后结束。查看 `errors`、`received_minutes` 和 `quote_batches` 确认覆盖。
- 影子模式每分钟至多使用一批当分钟正常交易报价，拒用未来、过期或早于委托创建的报价。补回的迟到分钟仅用于后续历史。严格的信号截止时间可能使轮询无法产生候选。所有委托与成交仅存在于本地，见[中文验收报告](docs/ACCEPTANCE_REPORT.md)。

## 只读观察 15 分钟确认后的入场价格

[全池入场择价研究](docs/ENTRY_QUOTES.md) 说明 `Invoke-AsmPro entry-study watch` 和 `report` 的使用方法。采集进程读取已发布的 ASM 决策，按需查询候选股盘口。它不启动模拟交易，研究输出与停止标记均放在独立的 `resources/entry-quotes`。缺失盘口不会用分钟收盘价补齐。

## 单日长桥模拟交易

`broker_paper.py` 只使用 Longbridge 模拟环境。单日进程从盘前等到正盘，按 XNYS 日历和券商日历核对开收盘。在正盘内显式授权后可向模拟账户发单、撤单。旧版 `paper-local`、`watch` 和所有离线研究命令仍禁止券商写入。2026-12-14 的授权只覆盖该交易日。示例命令从仓库根目录运行。

```powershell
$s = 'examples/algorithm_examples/strategies_showcase/32_asm_pro_us'
$day = [TimeZoneInfo]::ConvertTimeBySystemTimeZoneId([DateTime]::UtcNow, 'Eastern Standard Time').ToString('yyyy-MM-dd')
$cli = "$s/cli.py"
$python = '.\.venv\Scripts\python.exe'

# 以下三步仅在没有正式运行进程时执行，使用本策略目录已有的 .env 授权
& $python -B -X utf8 $cli broker check
if ($LASTEXITCODE -ne 0) { throw '长桥模拟账户预检失败' }
& $python -B -X utf8 $cli broker prepare
if ($LASTEXITCODE -ne 0) { throw '盘前选股或行情预热失败' }
& $python -B -X utf8 $cli broker verify --day $day
if ($LASTEXITCODE -ne 0) { throw '模拟盘订阅核验失败' }

# 仅在当天已授权并确认上述结果后，单独执行。已有运行进程时不得重复启动
# & $python -B -X utf8 -u $cli broker run --day $day --authorize-asm-paper
```

`check` 查询模拟账户和日历，`prepare` 联网获取行情并写入本地选股与预热缓存，`verify` 在内存中预演成交核对和隔夜交接，核验账户、历史预热和订阅后退出。三者均要求当前美东 XNYS 交易日尚未收盘，均不向券商下单或撤单。`verify` 拒绝交易授权参数。`run` 必须同时传入当日日期和完整的 `--authorize-asm-paper`。

### 成交回补、异常恢复与隔夜持仓

进程中断时先检查心跳和 PID。以下命令只读长桥模拟账户，使用相同的进程锁。给 `recover` 的日期是最新已有账本的美东交易日，收盘后也能核对。例中的日期请按实际账本修改。

```powershell
Invoke-AsmPro broker status
$bookDay = '2026-12-16'
Invoke-AsmPro broker recover --day $bookDay
# 核对 changes 中的成交差额、positions 和 working 后写回本地
Invoke-AsmPro broker recover --day $bookDay --apply
```

- 默认只预览。仅当 `--apply` 且存在变化时才将原件按 SHA-256 留在同日 `recovery/` 目录，校验备份后原子替换 `asm-account.json`。再次执行应显示空的 `changes` 和 `applied=false`。恢复不会清除历史失败心跳或改写历史决策。没有交易写入路径。
- 先核对 ASM 提交标记、模拟环境、订单号、标的、方向和股数，再从累计成交量与累计成交均价计算本次差额。费用沿用策略的本地费率模型。入账时间为收到回报的时点，券商更新时间另存。缺少标记、成交倒退、前日委托未终结、持股不一致或自有标的存在其他挂单时，停止交接，先核对模拟账户和原账本。不要删除提交标记、重发旧单或手工按持仓差额推算成交价。
- 当日重启按原日期和配置恢复。盘中暂时的读取故障会有限重试，必要时关闭交易写入并重建连接，重新订阅、核对成交和账户。提交与撤单不会因连接重试而自动重发。心跳 `reconciling` 表示启动对账，`reconnecting` 表示恢复中。若进程已经退出，仍需重新启动当日获授权的 `run`。
- 次日按正常顺序运行 `prepare`、`verify` 和当日授权的 `run`。有旧账本时会先核对旧单，接续现金、费用、剩余持股、成本、保护价、目标、分批进度和未完成保护退出。已失效的买入不跨日发送。退池持仓只参与监控与退出，不扩大可开仓名单。
- 美股分差策略跨日切换时，旧订单按原配置核对，新交易日的开仓预算和后续分差退出按当天配置计算。新账本记录 `allocation`、`risk_per_trade` 和 `exit_below`，支持与动量模式一起跨日切换。没有这两项记录的旧账本也会尝试原发布值 0.003 和 −4。只有完整配置哈希、日期、策略和版本均匹配才允许读取。当天已有账本时仍须沿用当天原配置。
- 使用上一交易日最后一根已闭合正盘 15 分钟线的收盘价计算次日风险基准，缺失时拒绝以过期价格代替。新日重置日损锁，首次有效报价到达前暂停新增风险。提供 `--actions` 时按文件处理公司行动，缺少文件时覆盖未验证。核验输出的 `carried_from`、`restored_positions`、`reference` 分别表示来源日期、恢复仓位数和日损基准。进程停止、断网或隔夜时没有本机保护。

### 启动失败排查

- `prepare` 自动取当前美东日期，不更新 PowerShell 变量。复用终端时每天重新运行上面的 `$day = ...`，用 `Write-Output $day` 核对后再执行 `verify`。若仅传入日期有误且已为当天准备了相同配置的快照，无需重复准备。遇到休市或已收盘提示，请勿改用其他日期绕过检查。

- `invalid_config` 表示策略配置模型校验失败。先用 `Invoke-AsmPro doctor` 查看参数，结合 `issues` 中的字段和原因修正配置。
- `invalid_selection` 表示当天的快照缺失、不可读或与配置不匹配。先检查当日账本，再准备同一天、同一配置的快照。
- `recovery_blocked` 若提示旧策略参数不一致，请核对来源日期的原配置，保留原账本和提交标记。当天尚无账本且选股快照已匹配新配置时，可用 `Invoke-AsmPro broker verify --day $day` 只读预演交接。不要覆盖配置哈希或用 `recover --apply` 强行切换参数。
- `warming` 表示本地逐根计算预热指标，250 只股票加 SPY 和 QQQ 可能需要数分钟。`checking` 表示已开始只读核对模拟账户和日历。`verify` 进入 `subscribing` 后尝试订阅，完成并输出 `checked` 后退出。
- 启动时的外部请求失败可按 `stage` 定位，`account` 为模拟账户读取，`calendar` 为日历核对，`subscription` 为核验行情订阅。启动账户检查只在交易写入关闭时对网络或服务暂时不可用最多尝试三次。若出现 `network`，先运行 `Invoke-AsmPro broker check` 检查连接。连接恢复后再运行 `Invoke-AsmPro broker verify --day $day`，无需因短暂网络故障反复准备相同快照。

### 盘前准备进度

`broker prepare` 默认在 PowerShell 显示中文进度。每个阶段独立计算已完成标的数和百分比。快速读缓存时每 25 只及阶段结束时更新，慢速下载时在标的完成或发起下一次请求时检查是否已过 5 秒。单次网络请求阻塞时，进度会等到请求返回后再更新。

- **日线采集**显示母池大小、数据日期范围和当前标的。选股完成后显示合格数、末位质量分、排名前五的代码、入选数、排除数和包含基准的预热总数。
- **历史预热**显示本阶段从缓存、长桥和 yfinance 获得的分片数。首次因额度错误 `301607` 切换到 yfinance 时给出提示。曾由 yfinance 下载的缓存再次使用时计入缓存。单只普通候选缺少历史时，进度会列出代码、周期、日期区间和错误类别，然后继续处理后面的标的。
- **校验与分钟补缺**显示已校验的标的数。此阶段的分片统计仅包含补缺所用的分钟分片。保存 `selection.json` 后显示修复数、未解决缺口和使用过 yfinance 数据的标的总数（含缓存）。

中文进度写入标准错误流，标准输出仍为原有的逐行 JSON。以下两种方式任选其一。

```powershell
# 在仓库根目录定义当前 PowerShell 会话的快捷命令
function Invoke-AsmPro {
    & .\.venv\Scripts\python.exe -B -X utf8 -u .\examples\algorithm_examples\strategies_showcase\32_asm_pro_us\cli.py @args
}

Invoke-AsmPro broker prepare
# 需要隐藏中文进度、仅输出原有 JSON 时改用下一行
# Invoke-AsmPro broker prepare --quiet
```

**另开 PowerShell 查看状态及停止新增风险**

```powershell
$day = [TimeZoneInfo]::ConvertTimeBySystemTimeZoneId([DateTime]::UtcNow, 'Eastern Standard Time').ToString('yyyy-MM-dd')
$run = "examples/algorithm_examples/strategies_showcase/32_asm_pro_us/resources/longbridge-paper/$day"
$health = Get-Content -Raw -Encoding UTF8 "$run/health.json" | ConvertFrom-Json
$health
Get-Process -Id $health.pid
# 需要停止时才执行下一行
# New-Item -ItemType File -Path "$run/STOP"
```

- `warming` 表示指标预热，`waiting` 盘前待命并每 30 秒更新，`subscribed` 已启动正盘订阅，`running` 在正盘执行，`closed` 当天结束。核对 UTC 心跳时间与 PID。出现 `failed`、`uncertain` 非零、长时间未更新或账户不符，须核对券商模拟委托及本地账本。不要删除账本、提交标记或盲目重发。
- `STOP` 停止新增风险并请求撤销 ASM 自有未成交买单。已有持仓继续在本次正盘管理，清空持仓和挂单后进程结束。它不会强制平仓。收盘后停止自动管理，隔夜持仓和未终结委托需要在模拟账户另行核对。保护和跟踪由本机程序触发，进程退出、休眠或断网时无法保证退出。
- `prepare` 默认使用 ASM 的 800 只母池，可用 `--membership` 指定其他名单。日线不足 20 个完整交易日的股票不参与排名。普通候选出现 `empty_history`、`historical_unavailable` 或 `yfinance_unavailable` 时单独跳过。15 分钟分片缺失时标记 `warmup_unavailable`，按 D−1 已冻结的完整排名递补，逐只预热和校验，不重算其他股票的分数。候补不足时保留通过的股票。单个补洞请求无分钟线时保留真实缺口，不填造价格，指标未就绪时仍禁止新入场。
- `selection.json` 中 `daily_qualified` 表示日线合格数，`qualified` 再扣除已发现预热不可用的股票。`history_failures` 记录逐股错误和缺失区间，`replacements` 记录最终递补代码。以 `selected`、`excluded` 和末条进度 JSON 的 `final_selected` 为准。基准、原持仓或待核对委托等必需标的缺少必要历史，或出现鉴权、网络、限流、日线冲突、无可用候选等情况时仍停止，保留原快照。重新执行 `Invoke-AsmPro broker prepare` 会复用已下载的分片。同日已有账本时禁止更换配置或已冻结的标的。
- 预留足够时间处理 800 只日线、最多 250 只入选股票、SPY、QQQ 及池外待管理标的的 110 日预热和行情订阅。长桥的[历史 K 线月度额度](https://open.longbridge.com/docs/quote/pull/history-candlestick)与[订阅数量限制](https://open.longbridge.com/docs/quote/subscribe/subscribe)分开计算。模拟资金以 100,000 USD 为上限，买单还受可用美元、组合与单股风险限制。外部持仓或挂单重叠时禁用该标的，发单前重新检查。只管理专用目录中可核对的 ASM 委托。
- 预热优先读取前 110 个交易日的长桥未复权正盘 15 分钟线。额度用尽时遵循上面的自动补数规则。支持 `--actions` 公司行动文件，本次未提供。日内 1 分钟已确认推送记录实际到达时刻。仅此模拟入口允许在 15 分钟收盘后 10 秒内收齐或到期决策。后续报价时间必须严格晚于委托意图。迟到行情只补历史。
- 买入按有效最新价向下取整到美分下当日限价单，分批止盈按目标向上取整到美分下限价单，保护及信号退出用正盘市价单。成交量和均价按券商累计回报核对，策略账本按单边 3 bp 估费。未成交买单保留至撤销或日单到期。模拟账户内其他进程仍可能同时改变可用资金，跨进程不具备原子资金预留。
- `selection.json` 为当日选股，`feed/` 保存接收记录，`decisions/` 保存逐批决策，`asm-account.json` 与 `orders/` 保存模拟账本和提交标记。目录受 Git 忽略。重启须使用同一日期、目录、授权和行情输入，不要将本地模拟账本导入券商。

### 核对长桥分钟行情

ASM 按指定的 `.env`、进程环境、默认值 `realtime` 的顺序读取 `LONGBRIDGE_PUSH_CANDLESTICK_MODE`。填入 `LONGBRIDGE_PUSH_CANDLESTICK_MODE=confirmed` 可仅请求确认推送。模式在创建客户端时读取，错误值会中止初始化。可查看预检输出和运行心跳的 `push_candlestick_mode`。两种模式都只消费已闭合的确认分钟，推送仍须满足 `is_confirmed`。

每份 `feed/*.json` 保存当时的推送模式、原始 `rows` 和按相同下标对应的 `audit`。每行含代码、分钟起点、实际可见时刻及原始载荷。审计字段如下。

| 字段 | 含义 |
|---|---|
| `source` | `confirmed_push` 为确认推送，`cache_backfill` 为从框架已确认缓存读出的补数。缓存可能包含推送或历史补拉，来源只描述 ASM 的读取路径。 |
| `change` | `first` 首次观测，`duplicate` 完全重复，`turnover_noise` 仅成交额尾差，`revision` 实质差异。修订可以来自任一路径，不代表该版本更准确。 |
| `first_source`、`first_at`、`changed_fields` | 重复或修订时给出同一分钟首条观测的来源、可见时刻。两条均有效时列出变化字段。 |

仅当两条记录均有上述来源、开高低收和成交量完全相同、成交额均存在，且成交额差同时不超过 0.02 美元和较大值的千万分之一，才按尾差处理。保留首条的数值和时间，不累积容差。价格、成交量或其他实质冲突会使该分钟及相应聚合窗口失效，不回写已发布的决策。同批冲突分钟不触发持仓保护，独立有效报价仍参与保护。收盘状态的 `conflicting_minutes` 统计冲突的标的与分钟组合。旧档无来源时按 `unknown` 严格比较。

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
