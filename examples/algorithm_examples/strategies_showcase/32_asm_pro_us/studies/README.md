# ASM 美股研究索引

所有命令从仓库根目录的 [cli.py](../cli.py) 进入。正式策略只用 [strategy/](../strategy/)、[engine/](../engine/) 等运行模块。研究程序复用这些模块，结果按原有路径写入本机 `resources/`。实验参数仅用于对照。

| 研究问题 | 代码入口 | 资料 |
|---|---|---|
| 原版和增强版的历史对照 | [history/research.py](history/research.py) | [预登记方案](../docs/RESEARCH_PLAN.md)、[结果](../docs/RESEARCH_RESULTS.md) |
| 15 分钟确认与 5 分钟择价 | [entry/entry_quotes.py](entry/entry_quotes.py)、[entry/entry_execution.py](entry/entry_execution.py) | [盘口采集](../docs/ENTRY_QUOTES.md)、[择时](../docs/ENTRY_TIMING.md) |
| 半仓试入、趋势阶段和日内位置 | [entry/probe_study.py](entry/probe_study.py)、[ranking/phase_study.py](ranking/phase_study.py)、[ranking/rank_study.py](ranking/rank_study.py) | [试入](../docs/PROBE_STUDY.md)、[阶段](../docs/TREND_PHASE.md)、[排名](../docs/INTRADAY_RANK.md) |
| 多空分差和信号持续时间 | [spread/spread_study.py](spread/spread_study.py)、[spread/opportunity.py](spread/opportunity.py) | [设计](../docs/SPREAD_DESIGN.md)、[时序](../docs/SPREAD_TIMING.md)、[生命周期](../docs/SPREAD_LIFECYCLE.md)、[机会](../docs/OPPORTUNITY.md) |
| 动态仓位与样本外验证 | [sizing/sizing_study.py](sizing/sizing_study.py)、[sizing/volatility_study.py](sizing/volatility_study.py) | [归因与复核](../docs/SIZING_STUDY.md) |

## 复核最近的仓位研究

```powershell
$cli = 'examples/algorithm_examples/strategies_showcase/32_asm_pro_us/cli.py'
.\.venv\Scripts\python.exe -B -X utf8 $cli volatility-study
```

[entry/entry_capture.py](entry/entry_capture.py) 负责只读采集决策后的卖一。[sizing/volatility_watch.py](sizing/volatility_watch.py) 等待归档，使用 [spread/spread_cycle_report.py](spread/spread_cycle_report.py) 让不同仓位方案消费相同事件流。最后由 [sizing/sizing_attribution.py](sizing/sizing_attribution.py) 按分差段配对，分开核算价格、股数、费用和换股影响。

单独运行研究模块时使用完整的包名，例如 `python -m examples.algorithm_examples.strategies_showcase.32_asm_pro_us.studies.ranking.rank_study --help`。旧的 `-m` 研究入口仍保留转发，新增代码直接引用上表中的模块。
