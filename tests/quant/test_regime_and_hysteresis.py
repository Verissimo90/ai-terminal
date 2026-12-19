"""Testes offline do Bloco 4B — Regimes determinísticos (AC-4B-1), histerese (AC-4B-2) e variáveis S1–S7."""

from __future__ import annotations

import itertools
import math
from typing import Any

import numpy as np
import pytest

from terminal.quant.contracts import REGIME_STATE_VARS
from terminal.quant.io.adapters_ro import (
    load_descriptive_calendar,
    load_layer_a_prices,
    load_quant_raw_prices,
    open_ro_connection,
)
from terminal.quant.io.prices_yf import collect_5y_prices
from terminal.quant.io.writer import QuantWriter
from terminal.quant.regime.classifier import (
    CandidateClassification,
    classify_from_conditions,
    evaluate_daily_candidate,
)
from terminal.quant.regime.hysteresis import HysteresisState, step_hysteresis
from terminal.quant.regime.state import compute_daily_state_series
from terminal.quant.stats.metrics import compute_layer1_metrics
from terminal.quant.stats.universe import (
    build_stitched_prices,
    compute_basket_returns,
    compute_simple_returns,
)

pytestmark = getattr(pytest.mark, "4B")

FROZEN_TEST_PARAMS: dict[str, float] = {
    "VOL_C.q70": 0.25,
    "VOL_C.q90": 0.35,
    "VOL_C.max": 0.60,
    "CORR_C.q50": 0.45,
    "CORR_C.q80": 0.70,
    "CORR_C.max": 0.90,
    "BR63_C.q30": 0.30,
    "BR63_C.q50": 0.50,
    "BR200_C.q30": 0.35,
    "DEPTH_C.q50": 0.08,
    "DEPTH_C.q80": 0.18,
    "DISP63.q80": 0.14,
    "DISP63.max": 0.30,
    "SPREAD63.q80": 0.06,
}


def _make_classification(cand: str | None, *, pos_conf: int = 0) -> CandidateClassification:
    if cand is None:
        return CandidateClassification(
            is_complete=False,
            missing_vars=("VOL_C",),
            candidate_regime=None,
            positive_confirmation=0,
            conditions={
                "ESTRESSE": False,
                "DETERIORACAO": False,
                "ROTACAO_DISPERSAO": False,
                "CONCENTRACAO": False,
                "EXPANSAO": False,
            },
        )
    return CandidateClassification(
        is_complete=True,
        missing_vars=(),
        candidate_regime=cand,
        positive_confirmation=pos_conf,
        conditions={
            "ESTRESSE": cand == "ESTRESSE",
            "DETERIORACAO": cand == "DETERIORACAO",
            "ROTACAO_DISPERSAO": cand == "ROTACAO_DISPERSAO",
            "CONCENTRACAO": cand == "CONCENTRACAO",
            "EXPANSAO": cand == "EXPANSAO",
        },
    )


def test_priority_truth_table_exhaustive_ac_4b_1() -> None:
    """AC-4B-1: tabela-verdade exaustiva das 16 combinações de condições + complemento EXPANSAO."""
    for est, det, rot, conc in itertools.product((False, True), repeat=4):
        got = classify_from_conditions(
            estresse=est,
            deterioracao=det,
            rotacao_dispersao=rot,
            concentracao=conc,
        )
        if est:
            expected = "ESTRESSE"
        elif det:
            expected = "DETERIORACAO"
        elif rot:
            expected = "ROTACAO_DISPERSAO"
        elif conc:
            expected = "CONCENTRACAO"
        else:
            expected = "EXPANSAO"
        assert got == expected, f"Falha para {(est, det, rot, conc)}: got={got}, expected={expected}"

    # Verifica também com variáveis numéricas reais (nota: ESTRESSE exige CORR_C >= q80 e
    # ROTACAO exige CORR_C <= q50, que são mutuamente exclusivos quando q50 < q80; testamos todas
    # as combinações realizáveis + fronteiras exatas >= / <= / <)
    realizable_cases: list[tuple[dict[str, float], str, dict[str, bool]]] = [
        # ESTRESSE + DETERIORACAO + CONCENTRACAO simultâneos -> vence ESTRESSE (rank 1)
        (
            {
                "VOL_C": 0.40,
                "CORR_C": 0.75,
                "BR63_C": 0.20,
                "BR200_C": 0.25,
                "DEPTH_C": 0.22,
                "DISP63": 0.20,
                "SPREAD63": 0.10,
                "IRSPX_C": -0.5,
            },
            "ESTRESSE",
            {"ESTRESSE": True, "DETERIORACAO": True, "ROTACAO_DISPERSAO": False, "CONCENTRACAO": True},
        ),
        # DETERIORACAO + ROTACAO_DISPERSAO + CONCENTRACAO -> vence DETERIORACAO (rank 2)
        (
            {
                "VOL_C": 0.20,
                "CORR_C": 0.40,
                "BR63_C": 0.45,
                "BR200_C": 0.35,
                "DEPTH_C": 0.18,
                "DISP63": 0.14,
                "SPREAD63": 0.06,
                "IRSPX_C": -0.01,
            },
            "DETERIORACAO",
            {"ESTRESSE": False, "DETERIORACAO": True, "ROTACAO_DISPERSAO": True, "CONCENTRACAO": True},
        ),
        # ROTACAO_DISPERSAO + CONCENTRACAO -> vence ROTACAO_DISPERSAO (rank 3)
        (
            {
                "VOL_C": 0.20,
                "CORR_C": 0.45,
                "BR63_C": 0.50,
                "BR200_C": 0.60,
                "DEPTH_C": 0.05,
                "DISP63": 0.14,
                "SPREAD63": 0.06,
                "IRSPX_C": 0.2,
            },
            "ROTACAO_DISPERSAO",
            {"ESTRESSE": False, "DETERIORACAO": False, "ROTACAO_DISPERSAO": True, "CONCENTRACAO": True},
        ),
        # Apenas CONCENTRACAO -> vence CONCENTRACAO (rank 4)
        (
            {
                "VOL_C": 0.20,
                "CORR_C": 0.60,
                "BR63_C": 0.50,
                "BR200_C": 0.60,
                "DEPTH_C": 0.05,
                "DISP63": 0.20,
                "SPREAD63": 0.06,
                "IRSPX_C": 0.2,
            },
            "CONCENTRACAO",
            {"ESTRESSE": False, "DETERIORACAO": False, "ROTACAO_DISPERSAO": False, "CONCENTRACAO": True},
        ),
        # Nenhuma de 1-4 (IRSPX_C == 0.0 não satisfaz < 0) -> EXPANSAO (rank 5)
        (
            {
                "VOL_C": 0.20,
                "CORR_C": 0.55,
                "BR63_C": 0.60,
                "BR200_C": 0.30,
                "DEPTH_C": 0.20,
                "DISP63": 0.10,
                "SPREAD63": 0.02,
                "IRSPX_C": 0.0,
            },
            "EXPANSAO",
            {"ESTRESSE": False, "DETERIORACAO": False, "ROTACAO_DISPERSAO": False, "CONCENTRACAO": False},
        ),
    ]
    for sv, exp_cand, exp_conds in realizable_cases:
        res = evaluate_daily_candidate(sv, FROZEN_TEST_PARAMS)
        assert res.is_complete is True
        assert res.candidate_regime == exp_cand
        for k, v in exp_conds.items():
            assert res.conditions[k] is v


def test_positive_confirmation_truth_table_and_missing_vars() -> None:
    """Testa todas as 8 combinações de positive_confirmation e comportamento de variáveis faltantes."""
    for br_ok, vol_ok, depth_ok in itertools.product((False, True), repeat=3):
        sv = {
            "VOL_C": 0.25 if vol_ok else 0.26,
            "CORR_C": 0.55,
            "BR63_C": 0.50 if br_ok else 0.49,
            "BR200_C": 0.60,
            "DEPTH_C": 0.08 if depth_ok else 0.09,
            "DISP63": 0.10,
            "SPREAD63": 0.02,
            "IRSPX_C": 0.4,
        }
        res = evaluate_daily_candidate(sv, FROZEN_TEST_PARAMS)
        assert res.is_complete is True
        assert res.candidate_regime == "EXPANSAO"
        expected_pc = 1 if (br_ok and vol_ok and depth_ok) else 0
        assert res.positive_confirmation == expected_pc

    # Qualquer uma das 8 variáveis ausente/NaN -> is_complete=False, candidate=None, pos_conf=0
    base_sv = {
        "VOL_C": 0.20,
        "CORR_C": 0.50,
        "BR63_C": 0.60,
        "BR200_C": 0.60,
        "DEPTH_C": 0.05,
        "DISP63": 0.10,
        "SPREAD63": 0.02,
        "IRSPX_C": 0.3,
    }
    for var in REGIME_STATE_VARS:
        for bad_val in (None, float("nan"), float("inf")):
            sv_bad: dict[str, Any] = dict(base_sv)
            sv_bad[var] = bad_val
            res = evaluate_daily_candidate(sv_bad, FROZEN_TEST_PARAMS)
            assert res.is_complete is False
            assert res.candidate_regime is None
            assert res.positive_confirmation == 0
            assert var in res.missing_vars


def test_hysteresis_scenarios_ac_4b_2() -> None:
    """AC-4B-2: cenários completos de histerese (2,5,5), inicialização e congelamento em INCOMPLETO."""
    # 1. SEM_DADOS antes do 1º dia completo -> 1º dia completo INICIAL
    st = HysteresisState()
    out0 = step_hysteresis(st, asof_date="2026-01-01", classification=_make_classification(None))
    assert out0.regime is None
    assert out0.regime_status == "SEM_DADOS"
    assert out0.pending_count == 0
    st = out0.next_state

    out1 = step_hysteresis(st, asof_date="2026-01-02", classification=_make_classification("EXPANSAO", pos_conf=1))
    assert out1.regime == "EXPANSAO"
    assert out1.regime_status == "INICIAL"
    assert out1.regime_since == "2026-01-02"
    assert out1.pending_count == 0
    assert out1.positive_confirmation == 1
    st = out1.next_state

    # 2. Troca normal (EXPANSAO -> CONCENTRACAO): 4 dias não trocam; INCOMPLETO no meio congela; 5º troca
    seq_normal = [
        ("2026-01-05", "CONCENTRACAO", "EXPANSAO", "OK", "CONCENTRACAO", 1, False),
        ("2026-01-06", "CONCENTRACAO", "EXPANSAO", "OK", "CONCENTRACAO", 2, False),
        ("2026-01-07", None, "EXPANSAO", "INCOMPLETO", "CONCENTRACAO", 2, False),  # congela!
        ("2026-01-08", None, "EXPANSAO", "INCOMPLETO", "CONCENTRACAO", 2, False),  # ainda congelado!
        ("2026-01-09", "CONCENTRACAO", "EXPANSAO", "OK", "CONCENTRACAO", 3, False),
        ("2026-01-12", "CONCENTRACAO", "EXPANSAO", "OK", "CONCENTRACAO", 4, False),  # 4 dias NÃO troca
        ("2026-01-13", "CONCENTRACAO", "CONCENTRACAO", "OK", None, 0, True),  # 5º dia TROCA!
    ]
    for dt, cand, exp_reg, exp_status, exp_pend, exp_cnt, exp_tr in seq_normal:
        step = step_hysteresis(st, asof_date=dt, classification=_make_classification(cand))
        assert step.regime == exp_reg
        assert step.regime_status == exp_status
        assert step.pending_candidate == exp_pend
        assert step.pending_count == exp_cnt
        assert step.transition_occurred is exp_tr
        st = step.next_state
    assert st.regime_since == "2026-01-13"

    # 3. Candidato interrompido no 4º dia por retorno ao regime atual zera contador
    for i, dt in enumerate(("2026-01-14", "2026-01-15", "2026-01-16", "2026-01-19"), start=1):
        step = step_hysteresis(st, asof_date=dt, classification=_make_classification("DETERIORACAO"))
        assert step.regime == "CONCENTRACAO"
        assert step.pending_count == i
        st = step.next_state
    step_reset = step_hysteresis(st, asof_date="2026-01-20", classification=_make_classification("CONCENTRACAO"))
    assert step_reset.regime == "CONCENTRACAO"
    assert step_reset.pending_candidate is None
    assert step_reset.pending_count == 0
    st = step_reset.next_state

    # 4. Entrada rápida em ESTRESSE: 1 dia não entra, INCOMPLETO congela, 2º dia entra!
    s_e1 = step_hysteresis(st, asof_date="2026-01-21", classification=_make_classification("ESTRESSE"))
    assert s_e1.regime == "CONCENTRACAO"
    assert s_e1.pending_candidate == "ESTRESSE"
    assert s_e1.pending_count == 1
    st = s_e1.next_state

    s_e_inc = step_hysteresis(st, asof_date="2026-01-22", classification=_make_classification(None))
    assert s_e_inc.regime == "CONCENTRACAO"
    assert s_e_inc.regime_status == "INCOMPLETO"
    assert s_e_inc.pending_candidate == "ESTRESSE"
    assert s_e_inc.pending_count == 1
    st = s_e_inc.next_state

    s_e2 = step_hysteresis(st, asof_date="2026-01-23", classification=_make_classification("ESTRESSE"))
    assert s_e2.regime == "ESTRESSE"
    assert s_e2.regime_since == "2026-01-23"
    assert s_e2.pending_candidate is None
    assert s_e2.pending_count == 0
    assert s_e2.transition_occurred is True
    st = s_e2.next_state

    # 5. Saída lenta de ESTRESSE: 4 dias != ESTRESSE não saem; se aparecer ESTRESSE zera!
    for i, (dt, cand) in enumerate(
        [
            ("2026-01-26", "DETERIORACAO"),
            ("2026-01-27", "CONCENTRACAO"),
            ("2026-01-28", "ROTACAO_DISPERSAO"),
            ("2026-01-29", "EXPANSAO"),
        ],
        start=1,
    ):
        step = step_hysteresis(st, asof_date=dt, classification=_make_classification(cand))
        assert step.regime == "ESTRESSE"
        assert step.pending_count == i
        st = step.next_state

    # Dia com ESTRESSE zera a contagem de saída
    s_back = step_hysteresis(st, asof_date="2026-01-30", classification=_make_classification("ESTRESSE"))
    assert s_back.regime == "ESTRESSE"
    assert s_back.pending_count == 0
    assert s_back.pending_candidate is None
    st = s_back.next_state

    # Agora 5 dias consecutivos != ESTRESSE (com 1 INCOMPLETO no meio) -> sai para o c_t do 5º dia!
    exit_seq = [
        ("2026-02-02", "DETERIORACAO", "ESTRESSE", "OK", 1),
        ("2026-02-03", "CONCENTRACAO", "ESTRESSE", "OK", 2),
        ("2026-02-04", None, "ESTRESSE", "INCOMPLETO", 2),  # congela
        ("2026-02-05", "ROTACAO_DISPERSAO", "ESTRESSE", "OK", 3),
        ("2026-02-06", "CONCENTRACAO", "ESTRESSE", "OK", 4),
        ("2026-02-09", "EXPANSAO", "EXPANSAO", "OK", 0),  # 5º dia -> novo regime = EXPANSAO
    ]
    for dt, cand, exp_reg, exp_status, exp_cnt in exit_seq:
        step = step_hysteresis(st, asof_date=dt, classification=_make_classification(cand))
        assert step.regime == exp_reg
        assert step.regime_status == exp_status
        assert step.pending_count == exp_cnt
        st = step.next_state
    assert st.regime == "EXPANSAO"
    assert st.regime_since == "2026-02-09"


def test_state_series_matches_layer1_metrics_exact(synthetic_quant_env: dict[str, Any]) -> None:
    """Garante que ``compute_daily_state_series`` reproduz exatamente ``compute_layer1_metrics['state_vars']``."""
    db_path = synthetic_quant_env["db_path"]
    universe = synthetic_quant_env["universe"]
    asof = synthetic_quant_env["asof"]

    with QuantWriter.open(db_path, verify_schema=True) as writer:
        collect_5y_prices(
            writer,
            universe,
            start_date="2021-12-01",
            end_date=asof,
            downloader=synthetic_quant_env["fake_yf"],
        )

    ro = open_ro_connection(db_path)
    try:
        calendar, validated_start = load_descriptive_calendar(ro, end_date=asof)
        layer_a = load_layer_a_prices(ro, tickers=universe.all_tickers, end_date=asof)
        desc = load_quant_raw_prices(ro, role="DESCRIPTIVE", tickers=universe.all_tickers, end_date=asof)
    finally:
        ro.close()

    stitched = build_stitched_prices(
        layer_a_prices=layer_a,
        desc_prices=desc,
        calendar=calendar,
        validated_start=validated_start,
        tickers=universe.all_tickers,
    )
    eligible = {t for t in universe.all_tickers if t != "CRWV"}
    asset_rets = compute_simple_returns(stitched)
    b_bundle = compute_basket_returns(stitched, universe.basket_members, eligible_tickers=eligible)

    state_df, _ = compute_daily_state_series(
        prices_df=stitched,
        asset_returns_df=asset_rets,
        basket_returns_df=b_bundle.returns,
        basket_members=universe.basket_members,
        all_baskets=universe.all_baskets,
        central_baskets=universe.central_baskets,
        eligible_tickers=eligible,
        target_dates=[asof],
    )
    m_out = compute_layer1_metrics(
        asof_date=asof,
        history_scope="VALIDATED",
        prices_df=stitched,
        asset_returns_df=asset_rets,
        basket_returns_df=b_bundle.returns,
        basket_members=universe.basket_members,
        all_baskets=universe.all_baskets,
        central_baskets=universe.central_baskets,
        eligible_tickers=eligible,
        validated_start=validated_start,
    )
    m_sv = m_out["state_vars"]
    mapping = {
        "VOL_C": "S1_VOL_C",
        "CORR_C": "S2_CORR_C",
        "BR63_C": "S3_BR63_C",
        "BR200_C": "S3_BR200_C",
        "DEPTH_C": "S4_DEPTH_C",
        "DISP63": "S5_DISP63",
        "SPREAD63": "S6_SPREAD63",
        "IRSPX_C": "S7_IRSPX_C",
    }
    for s_col, m_key in mapping.items():
        v1 = float(state_df.loc[asof, s_col])
        v2 = float(m_sv[m_key])
        assert math.isfinite(v1) and math.isfinite(v2)
        assert abs(v1 - v2) <= 1e-11, f"Divergência em {s_col}: state={v1}, metrics={v2}"
