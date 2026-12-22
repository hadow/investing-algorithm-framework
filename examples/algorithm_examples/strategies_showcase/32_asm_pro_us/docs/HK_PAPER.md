# ASM Pro 港股模拟交易

百股名单、净 RR 对照和 ATR 目标仅用于[离线研究](HK_RESEARCH.md)。交易入口仍读取 `configs/hk.json`，不接受研究专用的缺预热排除选项。

港股入口为 `Invoke-AsmPro hk`，只支持 HKD 普通股多头和 Longbridge 模拟账户。美股继续使用 `Invoke-AsmPro broker`，无需切换环境变量、配置或工作目录。两个市场各自运行一个进程，在本地各自持有运行锁、快照、分钟记录、健康状态、冷却、持仓和委托标记。

| 项目 | 美股 | 港股 |
|---|---|---|
| 配置 | `configs/enhanced.json` | [configs/hk.json](../configs/hk.json) |
| 运行目录 | `resources/longbridge-paper` | `resources/hk-paper` |
| 日历 | XNYS，纽约时间 | XHKG，香港时间 |
| 基准 | SPY.US | 2800.HK，只参与同批数据和趋势核对 |
| 资金 | USD | HKD，禁止自动换汇和借用美元额度 |
| 订单 | 原美股执行器 | 港股增强限价日单 ELO，备注以 `ASMHK-` 开头 |

本地隔离不能消除共用 OAuth、行情订阅数、月度历史额度和券商会话之间的相互影响。需要更强隔离时使用独立的港股模拟授权和账户。不要同时用两套策略管理同一标的。两套 1.5% 风险限额分别计价，没有折算为跨市场总风险。

## 策略与时序

- 与美股增强版共用 15 分钟多空分差、净 RR、日内综合排名及动态预算。默认分差严格大于 12，净 RR 至少 1.3，分差低于 −4 退出。港股基准方向过滤默认关闭，仍要求同批有效基准。内部沿用 `spy_filter` 诊断字段，实际代码可查看同批基准快照。
- [港交所交易时间](https://www.hkex.com.hk/Services/Trading-hours-and-Severe-Weather-Arrangements/Trading-Hours/Securities-Market?sc_lang=zh-HK) 中，本策略只处理普通股持续交易时段。完整日为 09:30–12:00 和 13:00–16:00，半日市按交易日历截断。启动时再与长桥交易日及半日市核对。盘前、午休和收市竞价均不发单。已送出的日单必须等券商终态，可能在后续时段成交。
- 240 分钟按当日交易分钟累计。完整日分别在 14:30 和 16:00 闭合，尾段 90 分钟。半日市只有 150 分钟尾段。此为策略聚合口径。日内 VWAP 跨午休累计，相邻趋势增量在午休后重新开始。12:00 批次只更新保护和退出，不追发上午买入。上午最后一分钟申请撤销未成买单，未确认撤销不释放冻结。
- 港股使用 24 只普通股的固定母池，每日最多选择 20 只，详见[股票池、对照回测和隔离验证](HK_RESEARCH.md)。盘前按前 112 个已收盘交易日预热，选股只用最近 20 个已收盘交易日。缺成交额时用收盘价乘成交量估算。只在长桥历史请求发生 301607 时尝试 yfinance 的同周期港股 K 线。备用源历史长度可能不足。高周期不足 200 根的股票不纳入新开仓池，基准和需接管的标的预热不足则停止。快照的 `sources` 逐段记录来源。
- 模拟盘沿用闭合后最多 10 秒确认窗口。缓存补数以收到时间为准，不追溯入场。送单使用决策后的正常交易报价与随后查询的买卖一档，按[港交所普通股价差表](https://www.hkex.com.hk/Services/Trading/Securities/Overview/Trading-Mechanism/Reduction-of-Minimum-Spreads?sc_lang=en)检查价位。买入按卖一复核，卖出按买一申报，限价不保证成交。

## 港币预算和运行边界

示例额度为 100,000 港元，运行必须显式给出与配置一致的金额。单笔风险 0.3%，单股市值上限 15%，组合计划风险和日亏锁各 1.5%。例如每手 100 股、股价 200 港元时，一手市值 20,000 港元，大于示例单股上限 15,000 港元，会跳过。核验输出 `lot_warnings` 按昨收提示此类标的。实际交易还受当前风险预算和模拟账户可用港币约束。

每手股数取自长桥静态资料。买入和分批止盈只使用整手，原有三等分算法在小于三手时不会生成分批止盈数量，保护止损和分差退出仍可用。异常碎股不自动提交。沿用 31 号港股示例的单边 18 基点综合成本假设，整单再补足印花税向上取整差额。参见[港交所证券交易费用](https://www.hkex.com.hk/services/rules-and-forms-and-fees/fees/securities-%28hong-kong%29/trading/transaction?sc_lang=zh-hk)。具体佣金、平台费和多笔成交费用需要对照模拟账户核单。

默认允许隔夜。先核对模拟通道、配置、OAuth 客户端标识摘要、整手资料、持仓数量和已知委托。未知提交只按唯一备注查询，禁止盲目重发。配置或每手股数改变、旧委托未终结、持仓数量不一致时停止接管。已有账本时不要直接替换股票池或预算。保护由进程驱动，异常退出、断网或停牌期间无法保证保护执行。港股公司行动、碎股处置、实际盘口权限、排队与成交费用尚未在线验证。

## PowerShell

在仓库根目录使用现有函数，或先定义下列函数。

```powershell
function Invoke-AsmPro {
    & .\.venv\Scripts\python.exe -B -X utf8 -u .\examples\algorithm_examples\strategies_showcase\32_asm_pro_us\cli.py @args
}
Invoke-AsmPro doctor
Invoke-AsmPro hk doctor
```

下列两条联网命令只读券商，在本地准备快照和核对账户。将路径指向已有模拟授权，使用当前香港交易日。无需沿用美股的 `$day`。

```powershell
$hkEnv = 'examples/algorithm_examples/strategies_showcase/32_asm_pro_us/.env'
Invoke-AsmPro hk prepare --env $hkEnv
Invoke-AsmPro hk verify --env $hkEnv
```

以下启动命令**会向长桥模拟账户自动下单、撤单**。仅在核对账户、股票池、港币预算和隔夜安排后单独运行。美股授权参数不能开启港股。

```powershell
Invoke-AsmPro hk run --env $hkEnv --capital-hkd 100000 --authorize-asm-hk-paper
```

另开终端读取本地状态。创建港股当日 `STOP` 文件可阻止新开仓并申请撤余买单，已有持仓继续管理。状态文件是最后一次心跳，需检查时间与进程是否仍在运行。

```powershell
Invoke-AsmPro hk status
$hkDay = [TimeZoneInfo]::ConvertTimeBySystemTimeZoneId([DateTime]::UtcNow, 'China Standard Time').ToString('yyyy-MM-dd')
New-Item -ItemType File -Path "examples/algorithm_examples/strategies_showcase/32_asm_pro_us/resources/hk-paper/$hkDay/STOP"
```

实际历史回放和双市场只读核验的命令见[研究记录](HK_RESEARCH.md)。本地单元测试只使用合成行情和内存券商替身。

```powershell
.\.venv\Scripts\python.exe -B -X utf8 -m pytest -q -p no:cacheprovider tests/test_asm_pro_hk.py tests/test_asm_pro_hk_research.py
```
