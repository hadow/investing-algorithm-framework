"""目录调整后校验离线入口、数据路径和研究归档，不调用券商。"""

import ast
from importlib import import_module
import subprocess
import sys

import pytest

from tests.test_asm_pro_us import DIRECTORY, PACKAGE


def test_runtime_paths_remain_at_strategy_root():
    paths = import_module(f"{PACKAGE}.paths")
    fetch = import_module(f"{PACKAGE}.data.fetch")
    paper = import_module(f"{PACKAGE}.engine.paper")
    watch = import_module(f"{PACKAGE}.studies.sizing.volatility_watch")
    resources = DIRECTORY / "resources"
    assert paths.ROOT == DIRECTORY
    assert paths.DEFAULT_CONFIG == DIRECTORY / "configs" / "enhanced.json"
    assert paths.DIRECTORY == resources / "longbridge-paper"
    assert fetch.DEFAULT_CACHE == resources / "raw" / "XNYS.regular" / "1m-start"
    assert paper.DEFAULT_DB == resources / "stage09" / "paper.sqlite3"
    assert watch.FOLDER == resources / "spread-study" / "volatility"


def test_research_manifest_includes_nested_sources_without_name_collisions():
    history = import_module(f"{PACKAGE}.studies.history.research")
    assert history.PLAN == DIRECTORY / "docs" / "RESEARCH_PLAN.md"
    assert history.PLAN.is_file()
    hashes = history.source_hashes()
    for name in ("cli.py", "broker/cli.py", "broker/signals.py", "strategy/signals.py",
                 "data/events.py", "engine/ledger.py", "studies/history/research.py"):
        assert hashes[name] == history.digest(DIRECTORY / name)
    assert hashes["market_data.py"] == history.digest(DIRECTORY.parent / "market_data.py")
    assert not any(name.startswith(("resources/", "output/")) for name in hashes)


def test_pre_migration_worker_can_resolve_its_original_import():
    # 已在后台运行的采集器仍用旧的全限定名给 Windows 子进程分发任务。
    legacy = import_module(f"{PACKAGE}.timing_study")
    current = import_module(f"{PACKAGE}.studies.entry.timing_study")
    assert legacy._run_chunk is current._run_chunk


@pytest.mark.parametrize("script", ["broker_data.py", "broker_paper.py"])
def test_legacy_broker_help_needs_no_authorization_or_working_directory(script, tmp_path):
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(DIRECTORY / script), "--help"],
        cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "--env" in result.stdout


@pytest.mark.parametrize("package", ["strategy", "engine", "data", "broker"])
def test_live_modules_do_not_import_experiments(package):
    for file in (DIRECTORY / package).rglob("*.py"):
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom):
                targets = (node.module or "").split(".") + [item.name for item in node.names]
                assert "studies" not in targets, file
            elif isinstance(node, ast.Import):
                assert all("studies" not in item.name.split(".") for item in node.names), file
