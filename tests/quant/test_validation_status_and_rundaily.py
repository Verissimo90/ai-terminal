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
        # live_db_copy pré-regeneração (F-07) só possui Camada B em 2026-12-19 (ausente em <= 2026-12-18)
        allow_missing_layer_b=True,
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


def test_f07_run_daily_preflight_requires_layer_b_and_allows_override(live_db_copy: Path, tmp_path: Path) -> None:
    """F-07: run-daily aborta antes de gravar quant_decision_daily se Camada B <= asof ausente (sem flag);
    passa com --allow-missing-layer-b ou quando Camada B existe em asof; quant ceiling isolado preserva B2_4.
    """
    import shutil
    import sqlite3

    from terminal.cli import build_parser
    from terminal.db import get_connection
    from terminal.engine import evaluate_mvp2_engine

    # Verifica flag no CLI parser
    parser = build_parser()
    parsed = parser.parse_args(
        ["quant", "run-daily", "--asof", "2026-12-18", "--allow-missing-layer-b"]
    )
    assert parsed.allow_missing_layer_b is True

    # Limpa a linha pré-existente de 2026-12-18 em quant_decision_daily apenas nesta cópia descartável
    # (mantendo as demais tabelas intactas; Camada B só existe em 2026-12-19, ausente em <= 2026-12-18)
    conn_clean = sqlite3.connect(live_db_copy)
    try:
        conn_clean.execute("DROP TRIGGER IF EXISTS trg_ao_del_quant_decision_daily")
        conn_clean.execute("DELETE FROM quant_decision_daily WHERE asof_date = '2026-12-18'")
        conn_clean.execute("DELETE FROM pilares_semaforo WHERE SUBSTR(data_ref, 1, 10) <= '2026-12-18'")
        conn_clean.execute("DELETE FROM falseabilidade_estado WHERE SUBSTR(data_ref, 1, 10) <= '2026-12-18'")
        conn_clean.execute("DELETE FROM sinais_compostos_estado WHERE SUBSTR(data_ref, 1, 10) <= '2026-12-18'")
        conn_clean.commit()
    finally:
        conn_clean.close()

    # Cria cópias irmãs descartáveis para isolar os cenários (override, Camada B presente, ceiling isolado)
    db_with_b = tmp_path / "copy_with_layer_b.db"
    db_isolated_ceiling = tmp_path / "copy_isolated_ceiling.db"
    shutil.copy2(live_db_copy, db_with_b)
    shutil.copy2(live_db_copy, db_isolated_ceiling)

    # 1. Sem Camada B <= 2026-12-18 e sem flag -> falha limpa ANTES de gravar quant_decision_daily
    ns_no_b = argparse.Namespace(
        quant_command="run-daily",
        db=live_db_copy,
        asof="2026-12-18",
        dry_run=False,
        run_id=None,
        scope="validated",
        anchor="2026-12-19",
        golden_dir=GOLDEN_DIR,
        migrations_dir=DEFAULT_MIGRATIONS_DIR,
        skip_verify=True,
        allow_missing_layer_b=False,
    )
    code_fail, env_fail = run_quant_command(ns_no_b)
    assert code_fail == int(ExitCode.ARGS)
    assert env_fail["result"]["stopped_at_step"] == "ceiling"
    assert any(
        "Snapshot Camada B ausente até 2026-12-18; rode evaluate-mvp2 --data-ref 2026-12-18 primeiro"
        in str(e.get("detail") or "")
        for e in env_fail["errors"]
    )
    assert "quant_decision_daily" not in env_fail["rows_written"]

    conn_check = sqlite3.connect(live_db_copy)
    try:
        cnt_18 = conn_check.execute(
            "SELECT COUNT(*) FROM quant_decision_daily WHERE asof_date = '2026-12-18'"
        ).fetchone()[0]
        assert cnt_18 == 0
    finally:
        conn_check.close()

    # 2. Com --allow-missing-layer-b -> exit 0 e idempotente
    ns_override = argparse.Namespace(**{**vars(ns_no_b), "allow_missing_layer_b": True})
    code_ov1, env_ov1 = run_quant_command(ns_override)
    assert code_ov1 == int(ExitCode.OK), f"override falhou: {env_ov1}"
    code_ov2, env_ov2 = run_quant_command(ns_override)
    assert code_ov2 == int(ExitCode.OK)
    assert env_ov2["rows_written"] == {}

    # 3. Com Camada B presente em 2026-12-18 (sem flag) -> exit 0 e idempotente
    conn_b = get_connection(db_with_b)
    try:
        evaluate_mvp2_engine(conn_b, data_ref="2026-12-18")
    finally:
        conn_b.close()

    ns_with_b = argparse.Namespace(
        **{**vars(ns_no_b), "db": db_with_b, "skip_verify": True, "allow_missing_layer_b": False}
    )
    code_b1, env_b1 = run_quant_command(ns_with_b)
    assert code_b1 == int(ExitCode.OK), f"run-daily com Camada B falhou: {env_b1}"
    code_b2, env_b2 = run_quant_command(ns_with_b)
    assert code_b2 == int(ExitCode.OK)
    assert env_b2["rows_written"] == {}

    conn_check = sqlite3.connect(db_with_b)
    try:
        row_18 = conn_check.execute(
            "SELECT b_data_ref, ceiling_b FROM quant_decision_daily WHERE asof_date = '2026-12-18'"
        ).fetchone()
        assert row_18 is not None and row_18[0] == "2026-12-18"
    finally:
        conn_check.close()

    # 4. Contrato unitário de quant ceiling isolado (B2_4) intacto: sem Camada B <= 2026-12-18 grava SUSPENSA
    code_ceil, env_ceil = run_quant_command(
        argparse.Namespace(
            quant_command="ceiling",
            db=db_isolated_ceiling,
            asof="2026-12-18",
            dry_run=False,
            run_id=None,
        )
    )
    assert code_ceil == int(ExitCode.OK)
    assert env_ceil["result"]["ceiling_b"] == "SUSPENSA"
    assert env_ceil["result"]["b_data_ref"] is None
