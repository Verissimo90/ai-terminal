"""Testes offline do Bloco 4B — Matriz de propagação Camada 3 (AC-4B-3), saídas (AC-4B-6) e PIT B."""

from __future__ import annotations

import itertools
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from terminal.db import apply_migrations, get_connection
from terminal.quant.ceiling.layer3 import (
    build_layer3_decision_row,
    evaluate_ceiling_b,
)
from terminal.quant.contracts import CEILING_RANK, REGIME_VERSION, SIGNAL_VERSION
from terminal.quant.io.adapters_ro import LayerBSnapshot, load_layer_b_snapshot

pytestmark = getattr(pytest.mark, "4B")


def test_incompleto_matrix_exhaustive_ac_4b_3() -> None:
    """AC-4B-3: enumeração exaustiva 2^3 (P2-P4) x 2^3 (F1-F3) x {DE_PE, ATRASOU, INCOMPLETO, FALHOU, DESCONHECIDO}
    + cenários b_stale=1 e snapshot ausente, validando B1-B5 e ceiling_final <= ceiling_b em 100% dos casos.
    """
    tese_values = ("DE_PE", "ATRASOU", "INCOMPLETO", "FALHOU", "DESCONHECIDO")
    regime_cases = [
        ("EXPANSAO", "OK", 1),
        ("EXPANSAO", "OK", 0),
        ("CONCENTRACAO", "OK", 0),
        ("ROTACAO_DISPERSAO", "OK", 0),
        ("DETERIORACAO", "OK", 0),
        ("ESTRESSE", "OK", 0),
        ("EXPANSAO", "INCOMPLETO", 1),
        (None, "SEM_DADOS", 0),
    ]

    total_checked = 0
    for p_bits in itertools.product((0, 1), repeat=3):
        n_p_miss = sum(1 for b in p_bits if b == 0)
        for f_bits in itertools.product((0, 1), repeat=3):
            n_f_miss = sum(1 for b in f_bits if b == 0)
            for tese in tese_values:
                for b_stale in (0, 1):
                    b_eval = evaluate_ceiling_b(
                        tese_geral=tese,
                        n_pilares_sem_cob=n_p_miss,
                        n_regras_sem_cob=n_f_miss,
                        b_stale=b_stale,
                        b_data_ref="2026-12-18" if b_stale == 0 else "2026-12-01",
                    )

                    # Oráculo independente das regras B1–B5 (§3.5)
                    if tese == "FALHOU":
                        exp_b, exp_rule = "SUSPENSA", "B1"
                    elif n_p_miss >= 2 or n_f_miss >= 2:
                        exp_b, exp_rule = "SUSPENSA", "B2"
                    elif tese in ("INCOMPLETO", "ATRASOU") or n_p_miss >= 1 or n_f_miss == 1 or b_stale == 1:
                        exp_b, exp_rule = "REDUZIDA", "B3"
                    elif tese not in ("DE_PE", "ATRASOU", "FALHOU", "INCOMPLETO"):
                        exp_b, exp_rule = "REDUZIDA", "B4"
                    else:
                        exp_b, exp_rule = "PLENA", "B5"

                    assert b_eval.ceiling_b == exp_b, (
                        f"Mismatch B em p={p_bits}, f={f_bits}, tese={tese}, stale={b_stale}: "
                        f"got={b_eval}, expected=({exp_b}, {exp_rule})"
                    )
                    assert b_eval.rule_id == exp_rule
                    if exp_rule == "B4":
                        assert "UNKNOWN_TESE_VALUE" in b_eval.codes

                    # Valida ceiling_final <= ceiling_b em todos os regimes possíveis (Camada A nunca eleva acima de B)
                    snap_b = LayerBSnapshot(
                        asof_date="2026-12-18",
                        b_data_ref="2026-12-18" if b_stale == 0 else "2026-12-01",
                        age_days=0 if b_stale == 0 else 17,
                        b_stale=b_stale,
                        tese_geral=tese,
                        n_pilares_sem_cob=n_p_miss,
                        n_regras_sem_cob=n_f_miss,
                        pilares={},
                        falseabilidade={},
                        signals_mvp2={
                            "S1": {
                                "sinal_id": "S1",
                                "variante": None,
                                "estado": "DISPARADO",
                                "cobertura_ok": 1,
                                "periodo_referencia": "2026Q3",
                                "data_ref": "2026-12-18",
                            },
                            "S2": {
                                "sinal_id": "S2",
                                "variante": None,
                                "estado": "DISPARADO",
                                "cobertura_ok": 1,
                                "periodo_referencia": "2026Q3",
                                "data_ref": "2026-12-18",
                            },
                        },
                    )
                    for reg, r_st, pc in regime_cases:
                        reg_row = (
                            None
                            if reg is None
                            else {"regime": reg, "regime_status": r_st, "positive_confirmation": pc}
                        )
                        dec = build_layer3_decision_row(
                            asof_date="2026-12-18",
                            regime_row=reg_row,
                            layer_b=snap_b,
                            active_ks_triggers=[],
                            preregistration_sha256="a" * 64,
                            has_deploy=False,
                        )
                        # Propriedade obrigatória R13 / AC-4B-3: ceiling_final <= ceiling_b
                        assert CEILING_RANK[dec["ceiling_final"]] <= CEILING_RANK[dec["ceiling_b"]]
                        assert CEILING_RANK[dec["ceiling_final"]] <= CEILING_RANK[dec["ceiling_regime"]]
                        assert CEILING_RANK[dec["ceiling_final"]] <= CEILING_RANK[dec["ceiling_data"]]
                        assert CEILING_RANK[dec["ceiling_final"]] <= CEILING_RANK[dec["ceiling_killswitch"]]
                        # AC-4B-6: campos obrigatórios e costs_modeled = 0
                        assert dec["costs_modeled"] == 0
                        assert len(dec["invalidation_condition"].strip()) > 0
                        just = json.loads(dec["justification_json"])
                        assert just["signals_mvp2"]["S1"]["estado"] == "DISPARADO"
                        assert just["signals_mvp2"]["S2"]["estado"] == "DISPARADO"
                        assert just["costs_modeled"] is False
                        total_checked += 1

    # 8 * 8 * 5 * 2 * 8 = 5120 cenários validados
    assert total_checked == 5120

    # Cenário explícito: snapshot da Camada B ausente (b_data_ref IS NULL -> B2 SUSPENSA)
    missing_snap = LayerBSnapshot(
        asof_date="2026-12-18",
        b_data_ref=None,
        age_days=None,
        b_stale=1,
        tese_geral=None,
        n_pilares_sem_cob=3,
        n_regras_sem_cob=3,
        pilares={},
        falseabilidade={},
        signals_mvp2={},
    )
    dec_miss = build_layer3_decision_row(
        asof_date="2026-12-18",
        regime_row={"regime": "EXPANSAO", "regime_status": "OK", "positive_confirmation": 1},
        layer_b=missing_snap,
        active_ks_triggers=[],
        preregistration_sha256="a" * 64,
        has_deploy=False,
    )
    assert dec_miss["ceiling_b"] == "SUSPENSA"
    assert dec_miss["ceiling_final"] == "SUSPENSA"
    assert dec_miss["n_pilares_sem_cob"] == 3
    assert dec_miss["n_regras_sem_cob"] == 3
    assert dec_miss["b_data_ref"] is None
    just_miss = json.loads(dec_miss["justification_json"])
    assert just_miss["b_rule"] == "B2"
    assert "B_SNAPSHOT_MISSING" in just_miss["active_restrictions"]


def test_layer_b_pit_strict_and_max_id_dedup(tmp_path: Path) -> None:
    """Valida leitura segura MAX(id) em tabelas append-only da Camada B e PIT estrito (data_ref <= asof)."""
    db_path = tmp_path / "layer_b_pit.db"
    conn = get_connection(db_path)
    apply_migrations(conn)

    # Execução 1 em 2026-12-18 (INCOMPLETO em F1/F2/TESE_GERAL e S1)
    conn.executemany(
        """
        INSERT INTO pilares_semaforo (pilar_id, periodo_referencia, data_ref, estado, cobertura_ok)
        VALUES (?, '2026Q3', '2026-12-18', ?, ?)
        """,
        [("P2", "AMARELO", 1), ("P3", "VERDE", 1), ("P4", "VERDE", 1)],
    )
    conn.executemany(
        """
        INSERT INTO falseabilidade_estado (condicao_id, periodo_referencia, data_ref, estado, cobertura_ok)
        VALUES (?, '2026Q3', '2026-12-18', ?, ?)
        """,
        [
            ("F1", "INCOMPLETO", 0),
            ("F2", "INCOMPLETO", 0),
            ("F3", "NORMAL", 1),
            ("TESE_GERAL", "INCOMPLETO", 0),
            # Execução 2 mais recente no mesmo data_ref (MAX(id) vence!)
            ("F1", "NORMAL", 1),
            ("F2", "NORMAL", 1),
            ("TESE_GERAL", "DE_PE", 1),
        ],
    )
    conn.executemany(
        """
        INSERT INTO sinais_compostos_estado (sinal_id, variante, periodo_referencia, data_ref, estado, cobertura_ok)
        VALUES (?, ?, '2026Q3', '2026-12-18', ?, ?)
        """,
        [
            ("S1", None, "INCOMPLETO", 0),
            ("S2", None, "DISPARADO", 1),
            ("S4", None, "ALERTA", 1),
            ("S5", "E", "NORMAL", 1),
            ("S5", "S", "NORMAL", 1),
            # Execução 2 mais recente para S1 -> DISPARADO
            ("S1", None, "DISPARADO", 1),
        ],
    )
    # Snapshot futuro em 2026-12-19 (FALHOU) -> NÃO pode vazar para asof=2026-12-18!
    conn.execute(
        """
        INSERT INTO falseabilidade_estado (condicao_id, periodo_referencia, data_ref, estado, cobertura_ok)
        VALUES ('TESE_GERAL', '2026Q3', '2026-12-19', 'FALHOU', 1)
        """
    )
    conn.commit()

    try:
        # 1. asof = 2026-12-17 (antes de qualquer snapshot) -> snapshot ausente (B2 SUSPENSA)
        snap_before = load_layer_b_snapshot(conn, "2026-12-17")
        assert snap_before.b_data_ref is None
        assert snap_before.n_pilares_sem_cob == 3
        assert snap_before.n_regras_sem_cob == 3
        assert snap_before.b_stale == 1

        # 2. asof = 2026-12-18 -> lê MAX(id) de 2026-12-18 (DE_PE, cobertura plena, S1/S2 DISPARADO) e ignora 2026-12-19
        snap_18 = load_layer_b_snapshot(conn, "2026-12-18")
        assert snap_18.b_data_ref == "2026-12-18"
        assert snap_18.b_stale == 0
        assert snap_18.tese_geral == "DE_PE"
        assert snap_18.n_pilares_sem_cob == 0
        assert snap_18.n_regras_sem_cob == 0
        assert snap_18.signals_mvp2["S1"]["estado"] == "DISPARADO"
        assert snap_18.signals_mvp2["S2"]["estado"] == "DISPARADO"
        assert snap_18.signals_mvp2["S4"]["estado"] == "ALERTA"
        assert snap_18.signals_mvp2["S5_E"]["estado"] == "NORMAL"
        assert snap_18.signals_mvp2["S5_S"]["estado"] == "NORMAL"

        # 3. asof = 2026-12-26 (snapshot de 2026-12-18 tem 8 dias > B_STALE_DAYS=7, mas 2026-12-19 tem 7 dias <= 7)
        # Vamos testar com um snapshot antigo removendo o de 19 para validar b_stale = 1 (idade = 8 > 7)
        conn.execute("DELETE FROM falseabilidade_estado WHERE data_ref = '2026-12-19'")
        conn.commit()
        snap_25 = load_layer_b_snapshot(conn, "2026-12-25")  # 7 dias -> ainda não stale
        assert snap_25.age_days == 7
        assert snap_25.b_stale == 0
        snap_26 = load_layer_b_snapshot(conn, "2026-12-26")  # 8 dias -> stale!
        assert snap_26.age_days == 8
        assert snap_26.b_stale == 1
        b_eval_stale = evaluate_ceiling_b(
            tese_geral=snap_26.tese_geral,
            n_pilares_sem_cob=snap_26.n_pilares_sem_cob,
            n_regras_sem_cob=snap_26.n_regras_sem_cob,
            b_stale=snap_26.b_stale,
            b_data_ref=snap_26.b_data_ref,
        )
        assert b_eval_stale.rule_id == "B3"
        assert b_eval_stale.ceiling_b == "REDUZIDA"
    finally:
        conn.close()


def test_decision_schema_checks_costs_and_min_ceiling_ac_4b_6(tmp_path: Path) -> None:
    """AC-4B-6 & R13/R14: schema rejeita costs_modeled != 0 e ceiling_final > ceiling_b."""
    db_path = tmp_path / "checks_l3.db"
    conn = get_connection(db_path)
    apply_migrations(conn)
    sha = "b" * 64
    conn.execute(
        """
        INSERT INTO preregistration_log
            (entry_type, tag, regime_version, signal_version, preregistration_sha256, frozen_asof, created_at_utc)
        VALUES ('PREREG', 'test-v1', ?, ?, ?, '2026-12-18', '2026-12-19T00:00:00Z')
        """,
        (REGIME_VERSION, SIGNAL_VERSION, sha),
    )
    conn.commit()

    try:
        # 1. costs_modeled = 1 -> viola CHECK
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO quant_decision_daily (
                    asof_date, regime_version, mode, ceiling_final, ceiling_regime, ceiling_b,
                    ceiling_data, ceiling_killswitch, ks_active, tese_geral, n_pilares_sem_cob,
                    n_regras_sem_cob, b_data_ref, b_stale, justification_json, invalidation_condition,
                    costs_modeled, in_sample, signal_version, preregistration_sha256,
                    calc_version, computed_at_utc, row_sha256
                ) VALUES (
                    '2026-12-18', ?, 'DIAGNOSTICO_COM_TETO', 'PLENA', 'PLENA', 'PLENA',
                    'PLENA', 'PLENA', 0, 'DE_PE', 0, 0, '2026-12-18', 0, '{}', 'cond',
                    1, 1, ?, ?, 'quant-v1.0.0', '2026-12-19T00:00:00Z', 'c'
                )
                """,
                (REGIME_VERSION, SIGNAL_VERSION, sha),
            )

        # 2. ceiling_final = PLENA acima de ceiling_b = REDUZIDA -> viola CHECK instr/MIN
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO quant_decision_daily (
                    asof_date, regime_version, mode, ceiling_final, ceiling_regime, ceiling_b,
                    ceiling_data, ceiling_killswitch, ks_active, tese_geral, n_pilares_sem_cob,
                    n_regras_sem_cob, b_data_ref, b_stale, justification_json, invalidation_condition,
                    costs_modeled, in_sample, signal_version, preregistration_sha256,
                    calc_version, computed_at_utc, row_sha256
                ) VALUES (
                    '2026-12-18', ?, 'DIAGNOSTICO_COM_TETO', 'PLENA', 'PLENA', 'REDUZIDA',
                    'PLENA', 'PLENA', 0, 'ATRASOU', 0, 0, '2026-12-18', 0, '{}', 'cond',
                    0, 1, ?, ?, 'quant-v1.0.0', '2026-12-19T00:00:00Z', 'c'
                )
                """,
                (REGIME_VERSION, SIGNAL_VERSION, sha),
            )
    finally:
        conn.close()
