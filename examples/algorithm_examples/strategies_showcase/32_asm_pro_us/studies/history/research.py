"""只读本地历史的阶段 08 研究入口。方案固定，时间后段不参与选参。"""

import argparse
from dataclasses import asdict
from datetime import date
from itertools import product
import json
from pathlib import Path

from ...config import STRATEGY_VERSION, load_config
from ...paths import DEFAULT_CONFIG, ROOT
from .research_data import PERIODS, QQQ, SPY, build_tape, digest, load_inputs
from .research_models import MODELS, Trial, check_original, score_tape
from .research_stats import compare, metrics, passive


PLAN = ROOT / "docs" / "RESEARCH_PLAN.md"
FEES = (3, 0, 1, 5)
NEIGHBORS = (0.0028, 0.0029)


def experiment(config, model, delay, scope, sessions, periods, tape, scores, pools):
    trial = Trial(config, model, delay, scope)
    trial.play(tape, scores, sessions, periods[0], pools)
    return dict(model=model.name, config_hash=config.config_hash(),
                risk=config.risk.risk_per_trade, **metrics(trial))


def scenario(data, tape, scores, configs, sessions, scope, periods, delay, overnight, fee):
    results = {}
    for model in MODELS:
        config = configs[model.switches.resistance_rr].model_copy(
            update=dict(fee_bps=fee, allow_overnight=overnight))
        base = scores[model.switches]
        results[model.name] = experiment(config, model, delay, scope, sessions, periods, tape,
                                         base, data.pools)
        if (periods == PERIODS[0] and model.name == "full" and fee == 3 and not delay and overnight):
            for risk in NEIGHBORS:
                limits = config.risk.model_copy(update={"risk_per_trade": risk})
                variant = config.model_copy(update={"risk": limits})
                results[f"risk_{risk}"] = experiment(variant, model, delay, scope, sessions,
                                                     periods, tape, base, data.pools)
    weight = [day["exposure"] for day in results["full"]["daily"]]
    initial = config.risk.initial_cash_usd
    controls = dict(hold_spy=passive(tape, sessions, initial, fee),
                    lagged_spy=passive(tape, sessions, initial, fee, weight))
    contrasts = {}
    for name, report in results.items():
        if name == "original":
            continue
        reference = ("combined" if name in ("split", "rank") else
                     "full" if name.startswith("risk_") else "original")
        contrasts[name + "-" + reference] = compare(report, results[reference])
    for name, baseline in {**controls, "breakout": results["breakout"],
                           "combined": results["combined"]}.items():
        contrasts["full-" + name] = compare(results["full"], baseline)
    return dict(scope=scope, periods=periods, fee_bps=fee, delay_minutes=delay, overnight=overnight,
                models=results, controls=controls, contrasts=contrasts)


def matrix(data, configs, periods, tape):
    scopes = (SPY, QQQ, "portfolio") if data.pools else (SPY, QQQ)
    windows = {name: [s for d, s in data.history.sessions.items() if start <= d <= end]
               for name, (start, end) in data.windows.items()}
    scores = {}
    for fee in FEES:
        for model in MODELS:
            flags = model.switches
            if flags in scores:
                continue
            config = configs[flags.resistance_rr].model_copy(update={"fee_bps": fee})
            scores[flags] = score_tape(tape, model, config)
            if model.name == "original" and periods == PERIODS[0]:
                yield {"spy_check": check_original(tape, scores[flags])}
        for scope, name, delay, overnight in product(scopes, windows, (0, 1), (True, False)):
            item = scenario(data, tape, scores, configs, windows[name], scope, periods,
                            delay, overnight, fee)
            yield dict(window=name, **item)
        # 每个 bp 水平都必须从第一根重建净空间和分数。其余模型仅共享无成本的指标历史。
        scores = {flags: rows for flags, rows in scores.items() if not flags.resistance_rr}


def source_hashes():
    """按策略相对路径记录源码，排除缓存、生成物和本地运行数据。"""
    files = list(ROOT.glob("*.py"))
    for package in ("analysis", "broker", "data", "engine", "strategy", "studies"):
        files.extend((ROOT / package).rglob("*.py"))
    source = {file.relative_to(ROOT).as_posix(): digest(file) for file in sorted(files)}
    source["market_data.py"] = digest(ROOT.parent / "market_data.py")
    return source


def manifest(args, configs, data):
    hashes = {key: digest(file) for key, file in vars(args).items()
              if isinstance(file, Path) and key != "output"}
    return dict(protocol="R1", strategy_version=STRATEGY_VERSION, mode="offline",
                trading_writes_enabled=False, plan=PLAN.read_text(encoding="utf-8"),
                plan_sha256=digest(PLAN), data_sha256=hashes, source_sha256=source_hashes(),
                configs={c.variant: c.model_dump() for c in configs.values()},
                options={k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items()},
                models=[dict(name=m.name, flags=m.switches.model_dump(), split=m.split, rank=m.rank,
                             intent_clock=m.intent_clock) for m in MODELS],
                windows=data.windows, warnings=data.warnings,
                pools={str(d): asdict(pool) for d, pool in data.pools.items()})


def run(args):
    # 固定 R1 预登记的净 RR 与 SPY 对照，避免本机运行参数改变历史实验。
    configs = {False: load_config(DEFAULT_CONFIG.with_name("original.json")),
               True: load_config(DEFAULT_CONFIG).fixed_baseline().model_copy(
                   update={"min_rr": 1.8, "spy_trend_filter": True, "two_stage": None,
                           "spread": None, "allow_short": False})}
    data = load_inputs(args, configs[True])
    metadata = manifest(args, configs, data)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    # 先落计划与哈希，再写逐情景结果。只有末行 complete 才代表矩阵跑完。
    with args.output.open("x", encoding="utf-8") as output:
        def emit(record):
            print(json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False,
                             default=lambda d: d.isoformat()), file=output, flush=True)

        emit(dict(manifest=metadata))
        count = models = 0
        for pair in PERIODS:
            tape = build_tape(data, configs[False], pair)
            emit(dict(periods=pair, quality=tape.quality))
            for record in matrix(data, configs, pair, tape):
                emit(record)
                if "models" in record:
                    count += 1
                    models += len(record["models"])
                else:
                    print(record, flush=True)
            print(f"{pair} 累计完成 {count} 个账户情景", flush=True)
            del tape
        result = dict(complete=True, scenarios=count, active_runs=models,
                      trading_writes_enabled=False)
        emit(result)
        print(json.dumps(result))


def main(argv=None, *, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description=__doc__, allow_abbrev=False)
    parser.add_argument("--bars", required=True, type=Path, help="SPY、QQQ 正盘分钟线")
    parser.add_argument("--timestamp", choices=("start", "end"), required=True)
    parser.add_argument("--output", required=True, type=Path)
    for key in ("stocks", "daily", "actions", "membership", "types", "hourly"):
        parser.add_argument("--" + key, type=Path)
    parser.add_argument("--symbols", nargs="+", help="rolling 母池的事前限定范围")
    parser.add_argument("--hourly-start", type=date.fromisoformat)
    for key in ("start", "trade-date", "train-end", "validation", "end"):
        parser.add_argument("--" + key, type=date.fromisoformat, required=True)
    args = parser.parse_args(argv)
    if args.output.suffix != ".jsonl" or args.output.exists():
        parser.error("研究结果必须为新的 .jsonl 文件")
    if not args.membership and (args.daily or args.stocks):
        parser.error("组合文件需要逐日 --membership，不能隐式使用固定池")
    if bool(args.types) != bool(args.symbols) or (args.types and not args.membership):
        parser.error("rolling 需要 --membership、--types 和 --symbols")
    try:
        run(args)
    except (ValueError, KeyError, OSError) as exc:
        parser.error(str(exc))
