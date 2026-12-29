"""ASM Pro 阶段 01。仅使用本地配置，不依赖行情、授权或网络。"""

from hashlib import sha256
from importlib import import_module
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


PACKAGE = "examples.algorithm_examples.strategies_showcase.32_asm_pro_us"
config = import_module(f"{PACKAGE}.config")
DIRECTORY = Path(config.__file__).resolve().parent
# 固定历史股数、费用和哈希的回归用例使用当时的配置。正式参数另行验证。
ENHANCED = Path(__file__).parent / "fixtures" / "asm_pro_us" / "enhanced_rsi65_legacy.json"
FORMAL = DIRECTORY / "configs" / "enhanced.json"
ORIGINAL = DIRECTORY / "configs" / "original.json"


class TestConfig(unittest.TestCase):
    def test_formal_allocation(self):
        formal = config.load_config(FORMAL)
        values = config.load_config(ENHANCED).model_dump()
        values["risk"].update(risk_per_trade=.004, allocation=dict(
            method="strict_proportional", target_weight=.15, min_weight=.025))
        values["spread"]["exit_below"] = -6
        self.assertEqual(formal.model_dump(), values)
        self.assertIsNone(formal.risk.allocation.review_minutes)

    def setUp(self):
        self.values = json.loads(ENHANCED.read_text(encoding="utf-8"))

    def reject(self, path, *values):
        for value in values:
            with self.subTest(path=path, value=value):
                candidate = self.values.copy()
                key, _, field = path.partition(".")
                if field:
                    candidate[key] = {**candidate[key], field: value}
                else:
                    candidate[key] = value
                with self.assertRaises(ValueError):
                    config.Config.model_validate(candidate)

    def test_presets(self):
        original = config.load_config(ORIGINAL)
        enhanced = config.load_config(ENHANCED)
        self.assertTrue(enhanced.config_hash().startswith("9eb020e4"))
        self.assertEqual((original.variant, original.min_rr), ("original", 1.2))
        self.assertEqual((enhanced.variant, enhanced.min_rr), ("enhanced", self.values["min_rr"]))
        common = {"variant", "min_rr", "spy_trend_filter", "dual_index_pause", "two_stage", "spread", "risk",
                  "universe"}
        self.assertEqual(enhanced.legacy_universe().universe, original.universe)
        self.assertEqual(enhanced.min_rr, 1.3)
        self.assertTrue(enhanced.dual_index_pause)
        self.assertEqual(enhanced.fixed_baseline().risk, original.risk)
        self.assertEqual(original.model_dump(exclude=common), enhanced.model_dump(exclude=common))
        self.assertEqual(enhanced.risk.model_dump(), {
            "initial_cash_usd": 100000, "risk_per_trade": 0.003,
            "max_position_weight": 0.15, "max_open_positions": None, "max_portfolio_risk": 0.015,
            "max_daily_loss": 0.015,
        })
        self.assertEqual(enhanced.weights.model_dump(), {
            "trend": 0.28, "momentum": 0.28, "structure": 0.22,
            "participation": 0.10, "rr": 0.12,
        })
        self.assertEqual(enhanced.universe.max_symbols, 250)
        self.assertEqual(enhanced.universe.ranking, "quality")
        self.assertEqual(enhanced.fee_bps, 3)
        self.assertTrue(enhanced.allow_overnight)

    def test_invalid_weights(self):
        self.reject("weights.trend", -0.1, 0, 0.29, 1.1, float("nan"))
        # 总和仍为 1 也不能掩盖负值。
        self.reject("weights", {**self.values["weights"], "rr": -0.1,
                                "structure": 0.44})

    def test_required_fields(self):
        for key in self.values.keys() - {"spy_trend_filter", "dual_index_pause", "allow_short", "two_stage", "spread"}:
            with self.subTest(missing=key), self.assertRaises(ValueError):
                config.Config.model_validate(
                    {k: v for k, v in self.values.items() if k != key}
                )
        del self.values["risk"]["risk_per_trade"]
        with self.assertRaisesRegex(ValueError, "risk_per_trade"):
            config.Config.model_validate(self.values)

    def test_spy_trend_filter_is_strict_and_preserves_old_bindings_only_when_on(self):
        self.reject("spy_trend_filter", 0, 1, "false", "true", None)
        legacy = self.values.copy()
        legacy.pop("spy_trend_filter")
        old = config.Config.model_validate(legacy)
        self.assertTrue(old.spy_trend_filter)
        values = old.model_dump(exclude={"spy_trend_filter", "allow_short"}, exclude_none=True)
        canonical = json.dumps(values, sort_keys=True, separators=(",", ":"))
        self.assertEqual(old.config_hash(), sha256(canonical.encode()).hexdigest())
        enabled = config.Config.model_validate(dict(legacy, spy_trend_filter=True))
        disabled = config.Config.model_validate(dict(legacy, spy_trend_filter=False))
        self.assertEqual(enabled.config_hash(), old.config_hash())
        self.assertNotEqual(disabled.config_hash(), old.config_hash())
        with self.assertRaises(ValueError):
            config.Config.model_validate(dict(legacy, variant="original", min_rr=1.2,
                                              spy_trend_filter=False))

    def test_timeframes_and_market(self):
        self.reject("timeframes.execution", 1, "0m", "5m")
        self.reject("timeframes.signal", "15", "-15m", "1m")
        self.reject("timeframes.trend", "15m", "4d", "241m")
        self.reject("timeframes.selection", "24h")
        self.reject("timezone", "UTC", "EST")
        self.reject("calendar", "XHKG")

    def test_risk_limits(self):
        self.reject("risk.initial_cash_usd", 0, -1, float("inf"))
        self.reject("risk.max_open_positions", 0, 6, 1.5, True)
        self.reject("risk.risk_per_trade", 0, -0.1, 0.0041, "0.003")
        self.reject("risk.max_daily_loss", 0, -1, 0.016)
        self.reject("risk.max_position_weight", 0, -1, 0.16)

    def test_universe_and_cost_bounds(self):
        self.reject("universe.max_symbols", 29, 301, 150.0)
        self.reject("universe.ranking", "volume", "", None)
        self.reject("universe.lookback_days", 19, 21)
        self.reject("universe.min_price", 9.99)
        self.reject("universe.min_average_dollar_volume", 99_999_999)
        self.reject("fee_bps", -1, 10000, True)
        for size in (30, 40, 50, 150, 200, 250, 300):
            self.values["universe"]["max_symbols"] = size
            self.values["fee_bps"] = 0
            self.assertEqual(config.Config.model_validate(self.values)
                             .universe.max_symbols, size)

    def test_unknown_fields_and_unsafe_modes(self):
        self.reject("trading_writes_enabled", True)
        self.reject("risk.allow_leverage", True)
        self.reject("data_mode", "longbridge", "paper", "live")
        self.reject("allow_overnight", "true", 1)
        self.reject("variant", "unknown", "original")
        self.reject("min_rr", -1, 0, "1.3", True, None, float("nan"), float("inf"))

    def test_enhanced_rr_configurable_and_original_fixed(self):
        low = config.Config.model_validate(dict(self.values, min_rr=1.3))
        high = config.Config.model_validate(dict(self.values, min_rr=1.8))
        self.assertEqual((low.min_rr, high.min_rr), (1.3, 1.8))
        self.assertNotEqual(low.config_hash(), high.config_hash())
        values = json.loads(ORIGINAL.read_text(encoding="utf-8"))
        with self.assertRaisesRegex(ValueError, "original 的 min_rr"):
            config.Config.model_validate(dict(values, min_rr=1.3))

    def test_duplicate_field(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "duplicate.json"
            source = json.dumps(self.values).replace(
                '"fee_bps": 3', '"fee_bps": 0, "fee_bps": 3'
            )
            path.write_text(source, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "重复字段"):
                config.load_config(path)

    def test_reproducible_hash_and_immutable_settings(self):
        settings = config.load_config(ENHANCED)
        digest = settings.config_hash()
        self.assertRegex(digest, r"^[a-f0-9]{64}$")
        self.assertNotEqual(digest, config.load_config(ORIGINAL).config_hash())
        self.values["fee_bps"] = 3.0
        with TemporaryDirectory() as directory:
            path = Path(directory) / "copy.json"
            path.write_text(json.dumps(self.values, sort_keys=True),
                            encoding="utf-8-sig")
            self.assertEqual(digest, config.load_config(path).config_hash())
        self.values["fee_bps"] = 5
        self.assertNotEqual(digest, config.Config.model_validate(self.values).config_hash())
        with self.assertRaises(ValueError):
            settings.risk.max_open_positions = 2


# 仅在独立解释器安装审计钩子，避免影响同进程中的其他策略测试。
OFFLINE_CHECK = """
import runpy
import sys

def guard(event, args):
    if event.startswith("socket.") or (
        event == "open" and str(args[0]).endswith(".env")
    ):
        raise AssertionError(event)

sys.addaudithook(guard)
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
assert not {"longbridge", "dotenv", "investing_algorithm_framework"} & sys.modules.keys()
"""


class TestDoctor(unittest.TestCase):
    def run_doctor(self, *args, script="doctor.py"):
        # 不继承本机授权变量，从空工作目录启动，验证默认路径与当前目录无关。
        env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR")
               if key in os.environ}
        with TemporaryDirectory() as directory:
            return subprocess.run(
                [sys.executable, "-I", "-B", "-c", OFFLINE_CHECK,
                 str(DIRECTORY / script), *args],
                env=env, cwd=directory, capture_output=True, timeout=30,
            )

    def test_cli_doctor_keeps_offline_boundary(self):
        result = self.run_doctor("doctor", script="cli.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), json.loads(self.run_doctor().stdout))

    def test_command_specific_help(self):
        for command, present, absent in (
            ("backtest", "--slippage-bps", "--source"),
            ("watch", "--iterations", "--output"),
            ("fetch", "--cache", "--day"),
            ("broker", "verify", "--authorize-asm-paper"),
        ):
            with self.subTest(command=command):
                result = self.run_doctor(command, "--help", script="cli.py")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(present.encode(), result.stdout)
                self.assertNotIn(absent.encode(), result.stdout)

    def test_default_offline_start(self):
        result = self.run_doctor()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "strategy": "asm_pro_us", "strategy_version": "1.0.0",
            "config_hash": config.load_config(FORMAL).config_hash(),
            "min_rr": config.load_config(FORMAL).min_rr,
            "allow_short": config.load_config(FORMAL).allow_short,
            "universe": config.load_config(FORMAL).universe.model_dump(),
            "spread": {"entry_above": 12, "exit_below": -6, "ranking": "quality",
                       "entry_momentum": "rsi65",
                       "overnight_limits": {"single": 0.075, "portfolio": 0.5}},
            "dual_index_pause": True,
            "risk": config.load_config(FORMAL).risk.model_dump(),
            "spy_trend_filter": config.load_config(FORMAL).spy_trend_filter,
            "variant": "enhanced", "timezone": "America/New_York",
            "calendar": "XNYS", "data_mode": "offline",
            "trading_writes_enabled": False,
        })

    def test_doctor_reports_disabled_spy_trend_filter(self):
        values = json.loads(ENHANCED.read_text(encoding="utf-8"))
        with TemporaryDirectory() as directory:
            path = Path(directory) / "off.json"
            path.write_text(json.dumps(dict(values, spy_trend_filter=False)), encoding="utf-8")
            result = self.run_doctor("doctor", "--config", str(path), script="cli.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIs(json.loads(result.stdout)["spy_trend_filter"], False)

    def test_explicit_original(self):
        result = self.run_doctor("--config", str(ORIGINAL))
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["variant"], "original")
        self.assertEqual(report["config_hash"], config.load_config(ORIGINAL).config_hash())
        self.assertFalse(report["trading_writes_enabled"])

    def test_reject_invalid_config_and_unknown_options(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.json"
            path.write_text('{"variant": "invalid_input_marker"}', encoding="utf-8")
            for args in (("--config", str(path)), ("--live",)):
                with self.subTest(args=args):
                    result = self.run_doctor(*args)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual(result.stdout, b"")
                    self.assertNotIn(b"invalid_input_marker", result.stderr)
                    self.assertNotIn(b"Traceback", result.stderr)
