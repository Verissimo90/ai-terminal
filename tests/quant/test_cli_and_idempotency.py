"""Testes de contrato CLI (quant.cli.v1), precedência de exit codes, idempotência e conflito exit 8."""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from terminal.quant.cli_quant import run_quant_command
from terminal.quant.contracts import CLI_SCHEMA, ExitCode, resolve_exit_code
from tests.quant.conftest import FakeYF

pytestmark = getattr(pytest.mark, "4A")

REQUIRED_ENVELOPE_KEYS = {
    "schema",
    "command",
    "asof",
    "run_id",
    "exit_code",
    "status",
    "calc_version",
    "regime_version",
    "preregistration_sha256",
    "rows_written",
    "rows_skipped_idempotent",
    "warnings",
    "errors",
    "result",
    "elapsed_ms",
}


def _ns(**kwargs: object) -> argparse.Namespace:
    defaults = {
        "db": None,
        "asof": None,
        "dry_run": False,
        "run_id": None,
        "start": "2021-12-01",
        "end": None,
        "tickers": "all",
        "max_calls": 12,
        "rebase": False,
        "scope": "validated",
        "basket": None,
        "anchor": "2026-12-19",
        "golden_dir": None,
        "migrations_dir": None,
    }
    defaults.update(kwargs)
    return argparse.Namespace(**defaults)


def test_exit_code_precedence() -> None:
    """R25: precedência exata 4 > 5 > 10 > 9 > 8 > 7 > 6 > 3 > 0."""
    chain = [4, 5, 10, 9, 8, 7, 6, 3, 0]
    for i in range(len(chain)):
        for j in range(i + 1, len(chain)):
            assert resolve_exit_code([chain[j], chain[i]]) == chain[i]
    assert resolve_exit_code([0, 3, 6, 8, 9, 10, 5, 4]) == 4
    assert resolve_exit_code([0, 3]) == 3
    assert resolve_exit_code([]) == 0


def test_cli_envelope_schema_and_asof_validation(synthetic_quant_env: dict) -> None:
    """R25: envelope quant.cli.v1 completo; --asof ausente ou sábado (2026-12-19) => exit 2."""
    db_path: Path = synthetic_quant_env["db_path"]

    # --asof ausente -> exit 2
    code_missing, env_missing = run_quant_command(_ns(quant_command="metrics", db=db_path, asof=None))
    assert code_missing == int(ExitCode.ARGS)
    assert REQUIRED_ENVELOPE_KEYS.issubset(env_missing.keys())
    assert env_missing["schema"] == CLI_SCHEMA
    assert env_missing["status"] == "FAILED"

    # --asof sábado (não pregão SPX) -> exit 2
    code_sat, env_sat = run_quant_command(_ns(quant_command="coverage", db=db_path, asof="2026-12-19"))
    assert code_sat == int(ExitCode.ARGS)
    assert REQUIRED_ENVELOPE_KEYS.issubset(env_sat.keys())
    assert env_sat["status"] == "FAILED"

    # quant status funciona sem --asof -> exit 0
    code_st, env_st = run_quant_command(_ns(quant_command="status", db=db_path))
    assert code_st == int(ExitCode.OK)
    assert REQUIRED_ENVELOPE_KEYS.issubset(env_st.keys())
    assert env_st["status"] == "OK"


def test_rerun_inserts_zero_rows_and_conflict_exit8(synthetic_quant_env: dict) -> None:
    """AC-4A-6: 2ª execução de cada comando insere 0 linhas (exit 0); perturbar dado => exit 8."""
    db_path: Path = synthetic_quant_env["db_path"]
    asof: str = synthetic_quant_env["asof"]
    fake_yf: FakeYF = synthetic_quant_env["fake_yf"]

    # 1ª execução de collect, coverage, factors, metrics
    c1, e1 = run_quant_command(
        _ns(quant_command="collect", db=db_path, start="2021-12-01", end=asof, max_calls=12),
        downloader=fake_yf,
    )
    assert c1 == 0
    assert sum(e1["rows_written"].values()) > 0

    c2, e2 = run_quant_command(_ns(quant_command="coverage", db=db_path, asof=asof))
    assert c2 == 0
    assert e2["rows_written"]["descriptive_history_coverage"] == 42

    c3, e3 = run_quant_command(_ns(quant_command="factors", db=db_path, asof=asof, scope="both"))
    assert c3 == 0
    assert sum(e3["rows_written"].values()) > 0

    c4, e4 = run_quant_command(_ns(quant_command="metrics", db=db_path, asof=asof))
    assert c4 == 0
    assert sum(e4["rows_written"].values()) > 0

    # 2ª execução de CADA comando -> 0 linhas inseridas, rows_skipped_idempotent > 0, exit 0
    for cmd_name, extra in [
        ("collect", {"start": "2021-12-01", "end": asof, "max_calls": 12}),
        ("coverage", {"asof": asof}),
        ("factors", {"asof": asof, "scope": "both"}),
        ("metrics", {"asof": asof}),
    ]:
        code_r, env_r = run_quant_command(
            _ns(quant_command=cmd_name, db=db_path, **extra),
            downloader=fake_yf if cmd_name == "collect" else None,
        )
        assert code_r == 0, f"{cmd_name} falhou na 2ª execução: {env_r}"
        assert sum(env_r["rows_written"].values()) == 0, f"{cmd_name} inseriu linhas na 2ª execução!"
        assert env_r["rows_skipped_idempotent"] > 0

    # Perturbar um dado na fonte (FakeYF com NVDA +5% no último pregão) => conflito row_sha256 => exit 8
    sym_to_can = {sym: can for can, sym in synthetic_quant_env["universe"].yf_symbol_map.items()}
    perturbed_yf = FakeYF(
        all_dates=synthetic_quant_env["all_dates"],
        symbol_to_canonical=sym_to_can,
        seed=20261219,
        short_counts={"CRWV": 251, "GEV": 252},
        perturb_ticker="NVDA",
        perturb_factor=1.05,
    )
    code_conflict, env_conflict = run_quant_command(
        _ns(quant_command="collect", db=db_path, start="2021-12-01", end=asof, max_calls=12),
        downloader=perturbed_yf,
    )
    assert code_conflict == int(ExitCode.NONDETERMINISM)
    assert env_conflict["status"] == "FAILED"
