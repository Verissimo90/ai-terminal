"""Testes offline dos critérios VALIDACAO_PRELIMINAR, trava VALIDADO, run-daily e regressão (AC-4C-6/8/9)."""

from __future__ import annotations

import argparse
import time
from pathlib import Path
from typing import Any

import pytest

from terminal.db import DEFAULT_MIGRATIONS_DIR, PROJECT_ROOT
from terminal.quant.cli_quant import run_quant_command
from terminal.quant.contracts import (
    EVENT_TYPES,
    REGIME_VERSION,
    ExitCode,
    resolve_exit_code,
)
from terminal.quant.validation.status import (
    count_complete_oos_quarters,
    evaluate_reliability_criteria,
)
from terminal.quant.validation.wilson import evaluate_event_type_wilson
from tests.quant.conftest import make_trading_dates

pytestmark = getattr(pytest.mark, "4C")

GOLDEN_DIR = PROJECT_ROOT / "tests" / "quant" / "golden"


def _make_passing_per_type(n_per_type: int = 4, confirmed_per_type: int = 3) -> dict[str, Any]:
    out = {}
    for et in EVENT_TYPES:
        br = 0.25 if et in ("E1_ESTRESSE", "E2_DETERIORACAO") else 0.50
        out[et] = evaluate_event_type_wilson(
            n_confirmed=confirmed_per_type,
            n_nonoverlap=n_per_type,
            base_rate=br,
        )
    return out


def test_reliability_promotion_rules_each_criterion_isolated_and_validado_never_automatic() -> None:
    """AC-4C-6: cada critério (i)–(v) falhando isoladamente bloqueia VALIDACAO_PRELIMINAR; VALIDADO nunca automático."""
    # Verifica contagem determinística de trimestres civis completos OOS
    full_year_2027 = make_trading_dates("2027-01-04", "2027-12-31")
    n_q_full, labels_full = count_complete_oos_quarters(
        oos_dates=full_year_2027,
        insample_dates=[],
        asof_date="2027-12-31",
    )
    assert n_q_full == 4
    assert labels_full == ["2027Q1", "2027Q2", "2027Q3", "2027Q4"]

    # Trimestre parcial (início no meio de janeiro -> Q1 não conta => apenas 3 trimestres completos)
    partial_year = make_trading_dates("2027-01-15", "2027-12-31")
    n_q_partial, _ = count_complete_oos_quarters(
        oos_dates=partial_year,
        insample_dates=[],
        asof_date="2027-12-31",
    )
    assert n_q_partial == 3

    # Caso base: todos (i)–(v) atendidos => VALIDACAO_PRELIMINAR
    base_evals = _make_passing_per_type(n_per_type=4, confirmed_per_type=3)  # 5 * 4 = 20 >= 12; 5 tipos >= 3
    res_ok = evaluate_reliability_criteria(
        n_pregoes_oos=260,
        n_trimestres_oos=4,
        complete_oos_quarters=["2027Q1", "2027Q2", "2027Q3", "2027Q4"],
        per_type_evals=base_evals,
        ks4_active=False,
        n_invalidated_by_version=0,
        has_manual_promote=False,
    )
    assert res_ok.preliminary_passed is True
    assert res_ok.reliability_status == "VALIDACAO_PRELIMINAR"

    # Falha isolada de (i) trimestres < 4
    res_i_q = evaluate_reliability_criteria(
        n_pregoes_oos=260,
        n_trimestres_oos=3,
        complete_oos_quarters=["2027Q2", "2027Q3", "2027Q4"],
        per_type_evals=base_evals,
        ks4_active=False,
        n_invalidated_by_version=0,
    )
    assert res_i_q.reliability_status == "PRE_VALIDACAO"
    assert res_i_q.criteria["i_oos_horizon"]["passed"] is False

    # Falha isolada de (i) pregões < 252
    res_i_d = evaluate_reliability_criteria(
        n_pregoes_oos=251,
        n_trimestres_oos=4,
        complete_oos_quarters=["2027Q1", "2027Q2", "2027Q3", "2027Q4"],
        per_type_evals=base_evals,
        ks4_active=False,
        n_invalidated_by_version=0,
    )
    assert res_i_d.reliability_status == "PRE_VALIDACAO"
    assert res_i_d.criteria["i_oos_horizon"]["passed"] is False

    # Falha isolada de (ii) total nonoverlap < 12 (ex.: 3 tipos com 3 eventos = 9 < 12; critério iii passa, ii falha)
    evals_ii_fail = {
        "E1_ESTRESSE": evaluate_event_type_wilson(n_confirmed=3, n_nonoverlap=3, base_rate=0.25),
        "E2_DETERIORACAO": evaluate_event_type_wilson(n_confirmed=3, n_nonoverlap=3, base_rate=0.25),
        "E3_ROTACAO": evaluate_event_type_wilson(n_confirmed=3, n_nonoverlap=3, base_rate=0.50),
        "E4_CONCENTRACAO": evaluate_event_type_wilson(n_confirmed=1, n_nonoverlap=1, base_rate=0.50),
        "E5_EXPANSAO": evaluate_event_type_wilson(n_confirmed=1, n_nonoverlap=1, base_rate=0.50),
    }  # total = 11 < 12
    res_ii = evaluate_reliability_criteria(
        n_pregoes_oos=260,
        n_trimestres_oos=4,
        complete_oos_quarters=["2027Q1", "2027Q2", "2027Q3", "2027Q4"],
        per_type_evals=evals_ii_fail,
        ks4_active=False,
        n_invalidated_by_version=0,
    )
    assert res_ii.reliability_status == "PRE_VALIDACAO"
    assert res_ii.criteria["ii_total_nonoverlap"]["passed"] is False
    assert res_ii.criteria["iii_distinct_types"]["passed"] is True

    # Falha isolada de (iii) < 3 tipos com >= 3 eventos (ex.: 2 tipos com 10 eventos = 20 >= 12)
    evals_iii_fail = {
        "E1_ESTRESSE": evaluate_event_type_wilson(n_confirmed=8, n_nonoverlap=10, base_rate=0.25),
        "E2_DETERIORACAO": evaluate_event_type_wilson(n_confirmed=8, n_nonoverlap=10, base_rate=0.25),
        "E3_ROTACAO": evaluate_event_type_wilson(n_confirmed=2, n_nonoverlap=2, base_rate=0.50),
        "E4_CONCENTRACAO": evaluate_event_type_wilson(n_confirmed=0, n_nonoverlap=0, base_rate=0.50),
        "E5_EXPANSAO": evaluate_event_type_wilson(n_confirmed=0, n_nonoverlap=0, base_rate=0.50),
    }
    res_iii = evaluate_reliability_criteria(
        n_pregoes_oos=260,
        n_trimestres_oos=4,
        complete_oos_quarters=["2027Q1", "2027Q2", "2027Q3", "2027Q4"],
        per_type_evals=evals_iii_fail,
        ks4_active=False,
        n_invalidated_by_version=0,
    )
    assert res_iii.reliability_status == "PRE_VALIDACAO"
    assert res_iii.criteria["ii_total_nonoverlap"]["passed"] is True
    assert res_iii.criteria["iii_distinct_types"]["passed"] is False

    # Falha isolada de (iv) KS4 ativo
    res_iv = evaluate_reliability_criteria(
        n_pregoes_oos=260,
        n_trimestres_oos=4,
        complete_oos_quarters=["2027Q1", "2027Q2", "2027Q3", "2027Q4"],
        per_type_evals=base_evals,
        ks4_active=True,
        n_invalidated_by_version=0,
    )
    assert res_iv.reliability_status == "PRE_VALIDACAO"
    assert res_iv.criteria["iv_no_ks4_active"]["passed"] is False

    # Falha isolada de (v) INVALIDADO_POR_VERSAO > 0
    res_v = evaluate_reliability_criteria(
        n_pregoes_oos=260,
        n_trimestres_oos=4,
        complete_oos_quarters=["2027Q1", "2027Q2", "2027Q3", "2027Q4"],
        per_type_evals=base_evals,
        ks4_active=False,
        n_invalidated_by_version=1,
    )
    assert res_v.reliability_status == "PRE_VALIDACAO"
    assert res_v.criteria["v_no_invalidated_by_version"]["passed"] is False

    # VALIDADO NUNCA É AUTOMÁTICO: mesmo com 10 trimestres e 20/20 confirmados em todos os 5 tipos!
    super_evals = _make_passing_per_type(n_per_type=20, confirmed_per_type=20)
    res_no_promote = evaluate_reliability_criteria(
        n_pregoes_oos=650,
        n_trimestres_oos=10,
        complete_oos_quarters=[f"2027Q{q}" for q in (1, 2, 3, 4)] + [f"2028Q{q}" for q in (1, 2, 3, 4)] + ["2029Q1", "2029Q2"],
        per_type_evals=super_evals,
        ks4_active=False,
        n_invalidated_by_version=0,
        has_manual_promote=False,
    )
    assert res_no_promote.validado_quantitative_ready is True
    assert res_no_promote.reliability_status == "VALIDACAO_PRELIMINAR"  # nunca VALIDADO sem PROMOTE manual!

    # Com linha manual PROMOTE em preregistration_log -> pode atingir VALIDADO
    res_with_promote = evaluate_reliability_criteria(
        n_pregoes_oos=650,
        n_trimestres_oos=10,
        complete_oos_quarters=[f"2027Q{q}" for q in (1, 2, 3, 4)] + [f"2028Q{q}" for q in (1, 2, 3, 4)] + ["2029Q1", "2029Q2"],
        per_type_evals=super_evals,
        ks4_active=False,
        n_invalidated_by_version=0,
        has_manual_promote=True,
    )
    assert res_with_promote.reliability_status == "VALIDADO"


def test_exit_code_precedence_section_2_3() -> None:
    """AC-4C-8: precedência contratual 4 > 5 > 10 > 9 > 8 > 7 > 6 > 3 > 0."""
    ordered = [4, 5, 10, 9, 8, 7, 6, 3, 0]
    for i, high in enumerate(ordered):
        for low in ordered[i + 1 :]:
            assert resolve_exit_code([low, high]) == high
            assert resolve_exit_code([high, low]) == high


def test_run_daily_end_to_end_under_60s_idempotent_and_regression_guards(live_db_copy: Path) -> None:
    """AC-4C-8 & AC-4C-9: run-daily completo em cópia do DB real <= 60s, idempotente e verify exit 0."""
    ns_daily = argparse.Namespace(
        quant_command="run-daily",
        db=live_db_copy,
        asof="2026-12-18",
        dry_run=False,
        run_id=None,
        scope="validated",
        anchor="2026-12-19",
        golden_dir=GOLDEN_DIR,
        migrations_dir=DEFAULT_MIGRATIONS_DIR,
        skip_verify=False,
    )

    t0 = time.perf_counter()
    code_1, env_1 = run_quant_command(ns_daily)
    elapsed_1 = time.perf_counter() - t0

    assert code_1 == int(ExitCode.OK), f"run-daily falhou: {env_1}"
    assert elapsed_1 <= 60.0, f"run-daily excedeu 60s: {elapsed_1:.2f}s"
    assert env_1["result"]["pipeline_order"] == [
        "verify",
        "factors",
        "metrics",
        "regime",
        "killswitch",
        "ceiling",
        "events",
        "validate",
        "snapshot",
    ]
    assert env_1["result"]["steps_executed"] == 9
    assert env_1["result"]["stopped_at_step"] is None

    # 2ª execução idempotente: 0 novas linhas escritas
    code_2, env_2 = run_quant_command(ns_daily)
    assert code_2 == int(ExitCode.OK)
    assert env_2["rows_written"] == {}
    assert env_2["rows_skipped_idempotent"] > 0

    # quant verify --anchor 2026-12-19 => exit 0 (AC-4C-9)
    code_ver, env_ver = run_quant_command(
        argparse.Namespace(
            quant_command="verify",
            db=live_db_copy,
            asof=None,
            dry_run=False,
            run_id=None,
            anchor="2026-12-19",
            golden_dir=GOLDEN_DIR,
            migrations_dir=DEFAULT_MIGRATIONS_DIR,
        )
    )
    assert code_ver == int(ExitCode.OK)
    assert env_ver["result"]["all_passed"] is True


def test_run_daily_fail_fast_on_prereg_mismatch(live_db_copy: Path) -> None:
    """AC-4C-8: run-daily interrompe em fail-fast com exit 5 (PREREG_MISMATCH) se pré-registro for adulterado."""
    import sqlite3

    # Adultera 1 byte em quant_param_frozen desativando trigger temporariamente só nesta cópia de teste
    conn = sqlite3.connect(live_db_copy)
    conn.execute("DROP TRIGGER IF EXISTS trg_ao_upd_quant_param_frozen")
    conn.execute(
        "UPDATE quant_param_frozen SET param_value = param_value + 0.01 WHERE regime_version = ? AND param_key = 'VOL_C.q90'",
        (REGIME_VERSION,),
    )
    conn.commit()
    conn.close()

    code, env = run_quant_command(
        argparse.Namespace(
            quant_command="run-daily",
            db=live_db_copy,
            asof="2026-12-18",
            dry_run=False,
            run_id=None,
            scope="validated",
            anchor="2026-12-19",
            golden_dir=GOLDEN_DIR,
            migrations_dir=DEFAULT_MIGRATIONS_DIR,
            skip_verify=False,
        )
    )
    assert code == int(ExitCode.PREREG_MISMATCH)
    assert env["result"]["stopped_at_step"] == "regime"
    assert env["result"]["steps_executed"] == 4  # verify, factors, metrics, regime (parou antes de killswitch..snapshot)
