"""Testes offline de coleta 5a, cobertura (251 vs 252), max-calls, orçamento DB e universo t ∩ (t-1)."""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from terminal.quant.cli_quant import run_quant_command
from terminal.quant.contracts import ExitCode
from terminal.quant.io.adapters_ro import open_ro_connection
from terminal.quant.stats.universe import build_stitched_prices, compute_basket_returns, window_crosses_seam
from tests.quant.conftest import FakeYF

pytestmark = getattr(pytest.mark, "4A")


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


def test_coverage_251_vs_252_and_late_ipo_collect_ok(synthetic_quant_env: dict) -> None:
    """AC-4A-3: ticker com 251 pregões => eligible=0; com 252 => eligible=1; coleta de IPO tardio sai com exit 0."""
    db_path: Path = synthetic_quant_env["db_path"]
    asof: str = synthetic_quant_env["asof"]
    fake_yf: FakeYF = synthetic_quant_env["fake_yf"]

    # Remove CRWV e GEV da Camada A em datas anteriores para que seus totais costurados sejam exatamente 251 e 252
    import sqlite3

    all_dates = synthetic_quant_env["all_dates"]
    crwv_start = all_dates[-251]
    gev_start = all_dates[-252]
    # Remove linhas da Camada A anteriores a crwv_start/gev_start criando um DB limpo só para este teste
    c_raw = sqlite3.connect(str(db_path))
    c_raw.execute("DROP TRIGGER IF EXISTS trg_precos_diarios_no_delete")
    c_raw.execute("DELETE FROM precos_diarios WHERE ticker = 'CRWV' AND data_pregao < ?", (crwv_start,))
    c_raw.execute("DELETE FROM precos_diarios WHERE ticker = 'GEV' AND data_pregao < ?", (gev_start,))
    c_raw.commit()
    c_raw.close()

    code_c, env_c = run_quant_command(
        _ns(quant_command="collect", db=db_path, start="2021-12-01", end=asof, max_calls=12),
        downloader=fake_yf,
    )
    assert code_c == int(ExitCode.OK)
    assert env_c["result"]["calls_used"] <= 12
    assert env_c["result"]["short_n"] >= 1  # CRWV tem 251 < 252

    code_cov, env_cov = run_quant_command(_ns(quant_command="coverage", db=db_path, asof=asof))
    assert code_cov == int(ExitCode.OK)

    by_ticker = {t["ticker"]: t for t in env_cov["result"]["tickers"]}
    assert by_ticker["CRWV"]["n_valid"] == 251
    assert by_ticker["CRWV"]["eligible"] == 0
    assert by_ticker["CRWV"]["eligibility_reason"] == "EXCLUDED_SHORT"

    assert by_ticker["GEV"]["n_valid"] == 252
    assert by_ticker["GEV"]["eligible"] == 1
    assert by_ticker["GEV"]["eligibility_reason"] == "OK"

    assert by_ticker["SPX"]["eligible"] == 1
    assert by_ticker["SPX"]["seam_overlap_days"] > 200
    assert by_ticker["SPX"]["seam_max_abs_ret_diff"] == pytest.approx(0.0, abs=1e-6)
    assert by_ticker["SPX"]["seam_flag"] == 0


def test_max_calls_cap_never_exceeded_under_simulated_failures(synthetic_quant_env: dict) -> None:
    """AC-4A-7: collect com --max-calls 12 (e --max-calls 3) nunca ultrapassa o teto sob falhas simuladas."""
    db_path: Path = synthetic_quant_env["db_path"]
    asof: str = synthetic_quant_env["asof"]
    universe = synthetic_quant_env["universe"]
    sym_to_can = {sym: can for can, sym in universe.yf_symbol_map.items()}

    # Falha simulada em todos os lotes -> teto 12 não pode ser ultrapassado (42 tickers = 5 lotes + 5 retries = 10 <= 12)
    failing_yf = FakeYF(
        all_dates=synthetic_quant_env["all_dates"],
        symbol_to_canonical=sym_to_can,
        always_fail=True,
    )
    code, env = run_quant_command(
        _ns(quant_command="collect", db=db_path, start="2021-12-01", end=asof, max_calls=12),
        downloader=failing_yf,
    )
    assert code == int(ExitCode.INGESTION_CRITICAL)  # benchmarks falharam
    assert len(failing_yf.calls) <= 12

    # Com --max-calls 3: no máximo 3 chamadas mesmo havendo 5 lotes
    failing_yf_3 = FakeYF(
        all_dates=synthetic_quant_env["all_dates"],
        symbol_to_canonical=sym_to_can,
        always_fail=True,
    )
    code3, _ = run_quant_command(
        _ns(quant_command="collect", db=db_path, start="2021-12-01", end=asof, max_calls=3),
        downloader=failing_yf_3,
    )
    assert code3 == int(ExitCode.INGESTION_CRITICAL)
    assert len(failing_yf_3.calls) == 3

    # --max-calls > 12 é rejeitado com exit 2
    code_bad, _ = run_quant_command(
        _ns(quant_command="collect", db=db_path, start="2021-12-01", end=asof, max_calls=13),
        downloader=failing_yf_3,
    )
    assert code_bad == int(ExitCode.ARGS)


def test_db_growth_budget_under_30mb(synthetic_quant_env: dict) -> None:
    """AC-4A-8: backfill completo 5a em fixture => crescimento do DB <= 30 MB."""
    db_path: Path = synthetic_quant_env["db_path"]
    asof: str = synthetic_quant_env["asof"]
    size_before = db_path.stat().st_size

    code, _ = run_quant_command(
        _ns(quant_command="collect", db=db_path, start="2021-12-01", end=asof, max_calls=12),
        downloader=synthetic_quant_env["fake_yf"],
    )
    assert code == int(ExitCode.OK)
    run_quant_command(_ns(quant_command="coverage", db=db_path, asof=asof))
    run_quant_command(_ns(quant_command="factors", db=db_path, asof=asof, scope="both"))
    run_quant_command(_ns(quant_command="metrics", db=db_path, asof=asof))

    growth_mb = (db_path.stat().st_size - size_before) / (1024 * 1024)
    assert growth_mb <= 30.0


def test_scope_split_and_seam_flag(synthetic_quant_env: dict) -> None:
    """R02: role DESCRIPTIVE (< validated_start) vs CROSSCHECK (>= validated_start) e seam_flag."""
    db_path: Path = synthetic_quant_env["db_path"]
    asof: str = synthetic_quant_env["asof"]
    validated_start: str = synthetic_quant_env["validated_start"]

    code, _ = run_quant_command(
        _ns(quant_command="collect", db=db_path, start="2021-12-01", end=asof, max_calls=12),
        downloader=synthetic_quant_env["fake_yf"],
    )
    assert code == int(ExitCode.OK)

    conn = open_ro_connection(db_path)
    try:
        bad_desc = conn.execute(
            "SELECT COUNT(*) FROM quant_price_raw WHERE role = 'DESCRIPTIVE' AND trade_date >= ?",
            (validated_start,),
        ).fetchone()[0]
        bad_xc = conn.execute(
            "SELECT COUNT(*) FROM quant_price_raw WHERE role = 'CROSSCHECK' AND trade_date < ?",
            (validated_start,),
        ).fetchone()[0]
        assert bad_desc == 0
        assert bad_xc == 0
    finally:
        conn.close()

    # Lookback em VALIDATED logo após validated_start cruza a costura -> seam_flag = 1
    early_val_date = synthetic_quant_env["validated_dates"][30]
    code_m, _ = run_quant_command(_ns(quant_command="metrics", db=db_path, asof=early_val_date))
    assert code_m in (int(ExitCode.OK), int(ExitCode.INCOMPLETO))

    conn = open_ro_connection(db_path)
    try:
        seam_200 = conn.execute(
            """
            SELECT seam_flag FROM quant_basket_metrics
            WHERE asof_date = ? AND basket_id = 'HYPERSCALERS' AND metric_code = 'BR_MA200' AND history_scope = 'VALIDATED'
            """,
            (early_val_date,),
        ).fetchone()
        seam_21 = conn.execute(
            """
            SELECT seam_flag FROM quant_basket_metrics
            WHERE asof_date = ? AND basket_id = 'HYPERSCALERS' AND metric_code = 'RET_21' AND history_scope = 'VALIDATED'
            """,
            (early_val_date,),
        ).fetchone()
        assert int(seam_200["seam_flag"]) == 1
        assert int(seam_21["seam_flag"]) == 0
    finally:
        conn.close()

    assert window_crosses_seam(["2025-08-08", "2025-08-11"], "2025-08-11", "VALIDATED") == 1
    assert window_crosses_seam(["2025-08-11", "2025-08-12"], "2025-08-11", "VALIDATED") == 0
    assert window_crosses_seam(["2025-08-08", "2025-08-11"], "2025-08-11", "DESCRIPTIVE") == 0


def test_intersection_no_backfill_weights() -> None:
    """AC-4A-9: injetar ativo novo no dia t não altera R_{b,t-1} nem retroage pesos; entra em t+1."""
    dates = ["2026-01-02", "2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08"]
    base_prices = pd.DataFrame(
        {
            "A": [100.0, 102.0, 104.04, 106.1208, 108.243216],
            "B": [50.0, 52.0, 54.08, 56.2432, 58.492928],
        },
        index=dates,
    )
    members_before = {"BASKET1": ["A", "B"]}
    res_before = compute_basket_returns(base_prices, members_before)

    # Injeta ativo novo C (IPO no dia t = 2026-01-06, com retorno enorme +50% em t+1 = 2026-01-07)
    with_ipo = base_prices.copy()
    with_ipo["C"] = [np.nan, np.nan, 20.0, 30.0, 33.0]
    members_after = {"BASKET1": ["A", "B", "C"]}
    res_after = compute_basket_returns(with_ipo, members_after)

    # Dia t-1 (2026-01-05) e dia do IPO t (2026-01-06) permanecem 100% idênticos!
    assert res_after.returns.loc["2026-01-05", "BASKET1"] == pytest.approx(
        res_before.returns.loc["2026-01-05", "BASKET1"], abs=1e-12
    )
    assert res_after.returns.loc["2026-01-06", "BASKET1"] == pytest.approx(
        res_before.returns.loc["2026-01-06", "BASKET1"], abs=1e-12
    )
    assert int(res_after.n_valid.loc["2026-01-06", "BASKET1"]) == 2

    # Em t+1 (2026-01-07), C entra pela 1ª vez com retorno +50% (média de +2%, +4%, +50% = +18.6667%)
    expected_t_plus_1 = (0.02 + 0.04 + 0.50) / 3.0
    assert res_after.returns.loc["2026-01-07", "BASKET1"] == pytest.approx(expected_t_plus_1, abs=1e-12)
    assert int(res_after.n_valid.loc["2026-01-07", "BASKET1"]) == 3

    # Teste de piso para cesta de 1 ativo elegível (ex.: ESTENDIDA_CREDITO com CRWV inelegível)
    ext_res = compute_basket_returns(
        with_ipo,
        {"ESTENDIDA_CREDITO": ["A", "C"]},
        eligible_tickers={"A"},
    )
    assert ext_res.returns.loc["2026-01-07", "ESTENDIDA_CREDITO"] == pytest.approx(0.02, abs=1e-12)
    assert int(ext_res.n_valid.loc["2026-01-07", "ESTENDIDA_CREDITO"]) == 1
    assert int(ext_res.n_expected.loc["2026-01-07", "ESTENDIDA_CREDITO"]) == 1
