"""Negative tests for the import-linter contracts in pyproject.toml.

Each case copies the real package and the real pyproject.toml into tmp_path, injects a violating module into the
copy and runs lint-imports against the copy. The repo working tree is never modified.
"""

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "quasar_market_data"
DOMAIN_CONTRACT = "domain is pure"
INDEPENDENCE_CONTRACT = "collector and api are independent"
STORAGE_CONTRACT = "storage is a leaf below collector and api"
MIGRATE_CONTRACT = "only the collector migrates"
CCXT_CONTRACT = "ccxt is imported only by the Binance adapter"
NO_NETWORK_CONTRACT = "api reaches no network client"
ENGINE_ONLY_CONTRACT = "talib and numpy are imported only by the indicator engine"
CONFIG_CONTRACT = "config depends only on domain and the standard library"
OI_INDEPENDENCE_CONTRACT = "open interest is independent of candle limiter and time"
OI_NO_FUNDING_CONTRACT = "open interest does not use funding rate modules"
PAUSE_LEAF_CONTRACT = "extension pause does not use funding rate modules"
FUNDING_INDEPENDENCE_CONTRACT = "funding rate is independent of candle limiter, time and open interest"
CANDLE_ISOLATION_CONTRACT = "candle collection does not use extension datasets"
SUPERVISOR_CONTRACT = "the task supervisor stays generic"
CONTRACT_NAMES = (
    DOMAIN_CONTRACT,
    INDEPENDENCE_CONTRACT,
    STORAGE_CONTRACT,
    MIGRATE_CONTRACT,
    CCXT_CONTRACT,
    NO_NETWORK_CONTRACT,
    ENGINE_ONLY_CONTRACT,
    CONFIG_CONTRACT,
    OI_INDEPENDENCE_CONTRACT,
    OI_NO_FUNDING_CONTRACT,
    PAUSE_LEAF_CONTRACT,
    FUNDING_INDEPENDENCE_CONTRACT,
    CANDLE_ISOLATION_CONTRACT,
    SUPERVISOR_CONTRACT,
)


@dataclass(frozen=True)
class Case:
    probe_path: str | None  # relative to the package root; None means the unmodified copy
    probe_source: str
    broken_contract: str | None  # None means every contract must be kept


CASES = {
    "positive_control_unmodified_copy_passes": Case(None, "", None),
    "domain_importing_sqlite3_fails_domain_is_pure": Case("domain/_probe.py", "import sqlite3\n", DOMAIN_CONTRACT),
    "collector_importing_api_fails_independence": Case(
        "collector/_probe.py", f"import {PACKAGE}.api\n", INDEPENDENCE_CONTRACT
    ),
    "domain_importing_collector_fails_domain_is_pure": Case(
        "domain/_probe.py", f"import {PACKAGE}.collector\n", DOMAIN_CONTRACT
    ),
    "domain_importing_storage_fails_domain_is_pure": Case(
        "domain/_probe.py", f"import {PACKAGE}.storage\n", DOMAIN_CONTRACT
    ),
    "storage_importing_collector_fails_storage_leaf": Case(
        "storage/_probe.py", f"import {PACKAGE}.collector\n", STORAGE_CONTRACT
    ),
    "storage_importing_api_fails_storage_leaf": Case("storage/_probe.py", f"import {PACKAGE}.api\n", STORAGE_CONTRACT),
    "api_importing_storage_migrate_fails_only_the_collector_migrates": Case(
        "api/_probe.py", f"import {PACKAGE}.storage.migrate\n", MIGRATE_CONTRACT
    ),
    "api_importing_ccxt_fails_the_adapter_only_contract": Case("api/_probe.py", "import ccxt\n", CCXT_CONTRACT),
    "api_importing_ccxt_async_support_fails_the_adapter_only_contract": Case(
        "api/_probe.py", "import ccxt.async_support\n", CCXT_CONTRACT
    ),
    "collector_module_importing_ccxt_fails_the_adapter_only_contract": Case(
        "collector/_probe.py", "import ccxt\n", CCXT_CONTRACT
    ),
    "collector_module_importing_ccxt_async_support_fails_the_adapter_only_contract": Case(
        "collector/_probe.py", "import ccxt.async_support\n", CCXT_CONTRACT
    ),
    "collector_importing_the_adapter_module_is_allowed": Case(
        "collector/_probe.py", f"import {PACKAGE}.collector.binance_usdm\n", None
    ),
    "api_importing_httpx_fails_the_no_network_client_contract": Case(
        "api/_probe.py", "import httpx\n", NO_NETWORK_CONTRACT
    ),
    "api_importing_socket_fails_the_no_network_client_contract": Case(
        "api/_probe.py", "import socket\n", NO_NETWORK_CONTRACT
    ),
    "api_importing_fastapi_is_allowed": Case("api/_probe.py", "import fastapi\n", None),
    "api_importing_storage_connection_is_allowed": Case(
        "api/_probe.py", f"import {PACKAGE}.storage.connection\n", None
    ),
    "api_importing_storage_schema_is_allowed": Case("api/_probe.py", f"import {PACKAGE}.storage.schema\n", None),
    "api_importing_talib_fails_the_engine_only_contract": Case("api/_probe.py", "import talib\n", ENGINE_ONLY_CONTRACT),
    "api_importing_numpy_fails_the_engine_only_contract": Case("api/_probe.py", "import numpy\n", ENGINE_ONLY_CONTRACT),
    "collector_importing_talib_fails_the_engine_only_contract": Case(
        "collector/_probe.py", "import talib\n", ENGINE_ONLY_CONTRACT
    ),
    "domain_importing_talib_fails_domain_is_pure": Case("domain/_probe.py", "import talib\n", DOMAIN_CONTRACT),
    "api_importing_the_engine_is_allowed": Case("api/_probe.py", f"import {PACKAGE}.api.indicator_engine\n", None),
    "config_importing_collector_fails_config_contract": Case(
        "config/_probe.py", f"import {PACKAGE}.collector\n", CONFIG_CONTRACT
    ),
    "config_importing_api_fails_config_contract": Case("config/_probe.py", f"import {PACKAGE}.api\n", CONFIG_CONTRACT),
    "config_importing_storage_fails_config_contract": Case(
        "config/_probe.py", f"import {PACKAGE}.storage\n", CONFIG_CONTRACT
    ),
    "config_importing_sqlite3_fails_config_contract": Case("config/_probe.py", "import sqlite3\n", CONFIG_CONTRACT),
    "config_importing_fastapi_fails_config_contract": Case("config/_probe.py", "import fastapi\n", CONFIG_CONTRACT),
    "domain_importing_config_fails_domain_is_pure": Case(
        "domain/_probe.py", f"import {PACKAGE}.config\n", DOMAIN_CONTRACT
    ),
    "config_importing_domain_is_allowed": Case("config/_probe.py", f"import {PACKAGE}.domain\n", None),
    "api_importing_config_is_allowed": Case("api/_probe.py", f"import {PACKAGE}.config\n", None),
    "collector_importing_config_is_allowed": Case("collector/_probe.py", f"import {PACKAGE}.config\n", None),
    "storage_importing_sqlite3_is_allowed": Case("storage/_probe.py", "import sqlite3\n", None),
    "open_interest_task_importing_the_funding_limiter_fails_oi_no_funding": Case(
        "collector/open_interest_task.py",
        f"import {PACKAGE}.collector.funding_rate_limiter\n",
        OI_NO_FUNDING_CONTRACT,
    ),
    "open_interest_source_importing_the_funding_source_fails_oi_no_funding": Case(
        "collector/binance_usdm_open_interest.py",
        f"import ccxt\nimport {PACKAGE}.collector.binance_usdm_funding_rate\n",  # keeps the ignored ccxt import matched
        OI_NO_FUNDING_CONTRACT,
    ),
    "open_interest_task_importing_the_funding_writer_fails_oi_no_funding": Case(
        "collector/open_interest_task.py", f"import {PACKAGE}.collector.funding_rate_writer\n", OI_NO_FUNDING_CONTRACT
    ),
    "open_interest_writer_importing_the_funding_reader_fails_oi_no_funding": Case(
        "collector/open_interest_writer.py", f"import {PACKAGE}.collector.funding_rate_reader\n", OI_NO_FUNDING_CONTRACT
    ),
    "extension_pause_importing_the_funding_task_fails_pause_leaf": Case(
        "collector/extension_pause.py", f"import {PACKAGE}.collector.funding_rate_task\n", PAUSE_LEAF_CONTRACT
    ),
    "open_interest_source_importing_extension_pause_is_allowed": Case(
        "collector/binance_usdm_open_interest.py",
        f"import ccxt\nimport {PACKAGE}.collector.extension_pause\n",
        None,
    ),
    "open_interest_budget_importing_shared_server_time_fails_oi_independence": Case(
        "collector/open_interest_budget.py",
        f"import {PACKAGE}.collector.shared_server_time\n",
        OI_INDEPENDENCE_CONTRACT,
    ),
    "open_interest_source_importing_the_candle_rate_limiter_fails_oi_independence": Case(
        "collector/binance_usdm_open_interest.py",
        f"import ccxt\nimport {PACKAGE}.collector.rate_limiter\n",  # keeps the adapter's ignored ccxt import matched
        OI_INDEPENDENCE_CONTRACT,
    ),
    "fetch_open_interest_once_importing_shared_server_time_fails_oi_independence": Case(
        "collector/fetch_open_interest_once.py",
        f"import {PACKAGE}.collector.shared_server_time\n",
        OI_INDEPENDENCE_CONTRACT,
    ),
    "open_interest_reader_importing_the_candle_rate_limiter_fails_oi_independence": Case(
        "collector/open_interest_reader.py", f"import {PACKAGE}.collector.rate_limiter\n", OI_INDEPENDENCE_CONTRACT
    ),
    "open_interest_measurements_importing_shared_server_time_fails_oi_independence": Case(
        "collector/open_interest_measurements.py",
        f"import {PACKAGE}.collector.shared_server_time\n",
        OI_INDEPENDENCE_CONTRACT,
    ),
    "open_interest_task_importing_the_collection_loop_fails_oi_independence": Case(
        "collector/open_interest_task.py", f"import {PACKAGE}.collector.collection_loop\n", OI_INDEPENDENCE_CONTRACT
    ),
    "open_interest_task_importing_the_candle_rate_limiter_fails_oi_independence": Case(
        "collector/open_interest_task.py", f"import {PACKAGE}.collector.rate_limiter\n", OI_INDEPENDENCE_CONTRACT
    ),
    "open_interest_budget_importing_the_clock_is_allowed": Case(
        "collector/open_interest_budget.py", f"import {PACKAGE}.collector.clock\n", None
    ),
    "candle_modules_importing_the_rate_limiter_stay_allowed": Case(
        "collector/_probe.py", f"import {PACKAGE}.collector.rate_limiter\n", None
    ),
    "funding_limiter_importing_shared_server_time_fails_funding_independence": Case(
        "collector/funding_rate_limiter.py",
        f"import {PACKAGE}.collector.shared_server_time\n",
        FUNDING_INDEPENDENCE_CONTRACT,
    ),
    "extension_pause_importing_the_open_interest_task_fails_funding_independence": Case(
        "collector/extension_pause.py",
        f"import {PACKAGE}.collector.open_interest_task\n",
        FUNDING_INDEPENDENCE_CONTRACT,
    ),
    "funding_source_importing_the_candle_rate_limiter_fails_funding_independence": Case(
        "collector/binance_usdm_funding_rate.py",
        f"import ccxt\nimport {PACKAGE}.collector.rate_limiter\n",  # keeps the adapter's ignored ccxt import matched
        FUNDING_INDEPENDENCE_CONTRACT,
    ),
    "fetch_funding_rate_once_importing_the_open_interest_budget_fails_funding_independence": Case(
        "collector/fetch_funding_rate_once.py",
        f"import {PACKAGE}.collector.open_interest_budget\n",
        FUNDING_INDEPENDENCE_CONTRACT,
    ),
    "collection_loop_importing_extension_pause_fails_candle_isolation": Case(
        "collector/collection_loop.py", f"import {PACKAGE}.collector.extension_pause\n", CANDLE_ISOLATION_CONTRACT
    ),
    "fetch_once_importing_the_funding_source_fails_candle_isolation": Case(
        "collector/fetch_once.py", f"import {PACKAGE}.collector.binance_usdm_funding_rate\n", CANDLE_ISOLATION_CONTRACT
    ),
    "candle_adapter_importing_the_funding_limiter_fails_candle_isolation": Case(
        "collector/binance_usdm.py",
        f"import ccxt\nimport {PACKAGE}.collector.funding_rate_limiter\n",  # keeps the adapter's ignored ccxt import matched
        CANDLE_ISOLATION_CONTRACT,
    ),
    "candle_write_activity_importing_the_funding_writer_fails_candle_isolation": Case(
        "collector/candle_write_activity.py",
        f"import {PACKAGE}.collector.async_funding_rate_writer\n",
        CANDLE_ISOLATION_CONTRACT,
    ),
    "funding_reader_importing_the_collection_loop_fails_funding_independence": Case(
        "collector/funding_rate_reader.py",
        f"import {PACKAGE}.collector.collection_loop\n",
        FUNDING_INDEPENDENCE_CONTRACT,
    ),
    "funding_reader_importing_an_open_interest_module_fails_funding_independence": Case(
        "collector/funding_rate_reader.py",
        f"import {PACKAGE}.collector.open_interest_reader\n",
        FUNDING_INDEPENDENCE_CONTRACT,
    ),
    "collection_loop_importing_the_funding_reader_fails_candle_isolation": Case(
        "collector/collection_loop.py", f"import {PACKAGE}.collector.funding_rate_reader\n", CANDLE_ISOLATION_CONTRACT
    ),
    "funding_execution_importing_shared_server_time_fails_funding_independence": Case(
        "collector/funding_rate_execution.py",
        f"import {PACKAGE}.collector.shared_server_time\n",
        FUNDING_INDEPENDENCE_CONTRACT,
    ),
    "funding_measurements_importing_an_open_interest_module_fails_funding_independence": Case(
        "collector/funding_rate_measurements.py",
        f"import {PACKAGE}.collector.open_interest_measurements\n",
        FUNDING_INDEPENDENCE_CONTRACT,
    ),
    "fetch_once_importing_funding_execution_fails_candle_isolation": Case(
        "collector/fetch_once.py", f"import {PACKAGE}.collector.funding_rate_execution\n", CANDLE_ISOLATION_CONTRACT
    ),
    "funding_task_importing_the_collection_loop_fails_funding_independence": Case(
        "collector/funding_rate_task.py", f"import {PACKAGE}.collector.collection_loop\n", FUNDING_INDEPENDENCE_CONTRACT
    ),
    "funding_task_importing_an_open_interest_module_fails_funding_independence": Case(
        "collector/funding_rate_task.py",
        f"import {PACKAGE}.collector.open_interest_task\n",
        FUNDING_INDEPENDENCE_CONTRACT,
    ),
    "funding_task_importing_the_candle_rate_limiter_fails_funding_independence": Case(
        "collector/funding_rate_task.py", f"import {PACKAGE}.collector.rate_limiter\n", FUNDING_INDEPENDENCE_CONTRACT
    ),
    "collection_loop_importing_the_funding_task_fails_candle_isolation": Case(
        "collector/collection_loop.py", f"import {PACKAGE}.collector.funding_rate_task\n", CANDLE_ISOLATION_CONTRACT
    ),
    "supervisor_importing_the_extension_pause_fails_the_supervisor_contract": Case(
        "collector/task_supervisor.py", f"import {PACKAGE}.collector.extension_pause\n", SUPERVISOR_CONTRACT
    ),
    "supervisor_importing_the_candle_rate_limiter_fails_the_supervisor_contract": Case(
        "collector/task_supervisor.py", f"import {PACKAGE}.collector.rate_limiter\n", SUPERVISOR_CONTRACT
    ),
    "funding_writer_importing_candle_write_activity_is_allowed": Case(
        "collector/async_funding_rate_writer.py", f"import {PACKAGE}.collector.candle_write_activity\n", None
    ),
}


def find_lint_imports() -> str:
    """Locate lint-imports next to the running interpreter, falling back to PATH."""
    candidate = Path(sys.executable).parent / "lint-imports"
    if candidate.is_file():
        return str(candidate)
    found = shutil.which("lint-imports")
    if found is None:
        pytest.fail("lint-imports executable not found next to sys.executable or on PATH")
    return found


def run_lint_imports(workdir: Path, *, config: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": str(workdir / "src")}
    return subprocess.run(
        [find_lint_imports(), "--config", str(config or workdir / "pyproject.toml")],
        cwd=workdir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def make_copy(tmp_path: Path) -> Path:
    """Copy the real package and pyproject.toml; bytecode caches are skipped."""
    shutil.copytree(
        REPO_ROOT / "src" / PACKAGE,
        tmp_path / "src" / PACKAGE,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copy(REPO_ROOT / "pyproject.toml", tmp_path / "pyproject.toml")
    return tmp_path


@pytest.mark.parametrize("case", CASES.values(), ids=CASES.keys())
def test_import_contracts_on_copied_package(tmp_path: Path, case: Case) -> None:
    workdir = make_copy(tmp_path)
    if case.probe_path is not None:
        (workdir / "src" / PACKAGE / case.probe_path).write_text(case.probe_source)

    result = run_lint_imports(workdir)
    output = result.stdout + result.stderr

    if case.broken_contract is None:
        assert result.returncode == 0, output
        assert f"{len(CONTRACT_NAMES)} kept, 0 broken" in output
        return

    assert result.returncode != 0, output
    assert "1 broken" in output, output
    assert f"{case.broken_contract} BROKEN" in output, output
    for kept in CONTRACT_NAMES:
        if kept != case.broken_contract:
            assert f"{kept} KEPT" in output, output
    assert case.probe_path is not None
    assert Path(case.probe_path).stem in output  # the injected module appears in the reported chain


def test_removing_forbidden_module_from_copied_config_makes_domain_probe_pass(tmp_path: Path) -> None:
    """Proves the sqlite3 case is real: the same probe passes once sqlite3 is dropped from the copied contract."""
    workdir = make_copy(tmp_path)
    (workdir / "src" / PACKAGE / "domain" / "_probe.py").write_text("import sqlite3\n")
    config = workdir / "pyproject.toml"
    original = config.read_text()
    weakened = original.replace('    "sqlite3",\n', "")
    assert weakened != original

    assert run_lint_imports(workdir).returncode != 0
    config.write_text(weakened)
    result = run_lint_imports(workdir)
    assert result.returncode == 0, result.stdout + result.stderr
