"""Testes offline do Bloco 4B — Matriz de propagação Camada 3 (AC-4B-3), saídas (AC-4B-6) e PIT B."""

from __future__ import annotations

import itertools
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from terminal.db import apply_migrations, get_connection
from terminal.engine.falsifiability import _persist_falsifiability_rows
from terminal.engine.signals import _persist_pilares, _persist_signals
from terminal.quant.ceiling.layer3 import (
    build_layer3_decision_row,
    evaluate_ceiling_b,
)
from terminal.quant.contracts import CEILING_RANK, REGIME_VERSION, SIGNAL_VERSION
from terminal.quant.io.adapters_ro import LayerBSnapshot, load_layer_b_snapshot
from terminal.read_model import load_mvp2_scorecard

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


def _make_layer_b_payload(
    *,
    pilar_estado: str,
    fals_estado: str,
    tese_estado: str,
    sinal_estado: str,
    tag: str,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    pilares = {
        pid: {
            "estado": pilar_estado,
            "cobertura_ok": 1 if pilar_estado != "INCOMPLETO" else 0,
            "detalhes": {"motivo": f"{pid}:{tag}", "inputs_faltantes": []},
        }
        for pid in ("P1", "P2", "P3", "P4", "P5", "P6")
    }
    fals_rows = [
        {
            "condicao_id": fid,
            "estado": fals_estado,
            "trimestres_consecutivos": 1 if fals_estado != "NORMAL" else 0,
            "cobertura_ok": 1 if fals_estado != "INCOMPLETO" else 0,
            "detalhes": {"motivo": f"{fid}:{tag}", "inputs_faltantes": []},
        }
        for fid in ("F1", "F2", "F3", "F4", "F5")
    ]
    fals_rows.append(
        {
            "condicao_id": "TESE_GERAL",
            "estado": tese_estado,
            "trimestres_consecutivos": None,
            "cobertura_ok": 1 if tese_estado != "INCOMPLETO" else 0,
            "detalhes": {"motivo": f"TESE:{tag}", "inputs_faltantes": []},
        }
    )
    sig_estado_s5 = "ALERTA" if sinal_estado == "DISPARADO" else sinal_estado
    signals_list = [
        {
            "sinal_id": "S1",
            "variante": None,
            "estado": sinal_estado,
            "cobertura_ok": 1,
            "familias_convergentes": 2,
            "persistencia_obs": 3,
            "n_amostra": None,
            "ic_inferior": None,
            "ic_superior": None,
            "evidencias": {"tag": tag, "inputs_faltantes": []},
        },
        {
            "sinal_id": "S2",
            "variante": None,
            "estado": sinal_estado,
            "cobertura_ok": 1,
            "familias_convergentes": 2,
            "persistencia_obs": 2,
            "n_amostra": None,
            "ic_inferior": None,
            "ic_superior": None,
            "evidencias": {"tag": tag, "inputs_faltantes": []},
        },
        {
            "sinal_id": "S3",
            "variante": None,
            "estado": sinal_estado,
            "cobertura_ok": 1,
            "familias_convergentes": 1,
            "persistencia_obs": 1,
            "n_amostra": None,
            "ic_inferior": None,
            "ic_superior": None,
            "evidencias": {"tag": tag, "inputs_faltantes": []},
        },
        {
            "sinal_id": "S4",
            "variante": None,
            "estado": sinal_estado,
            "cobertura_ok": 1,
            "familias_convergentes": 1,
            "persistencia_obs": 1,
            "n_amostra": None,
            "ic_inferior": None,
            "ic_superior": None,
            "evidencias": {"tag": tag, "inputs_faltantes": []},
        },
        {
            "sinal_id": "S5",
            "variante": "E",
            "estado": sig_estado_s5,
            "cobertura_ok": 1,
            "familias_convergentes": 1,
            "persistencia_obs": 1,
            "n_amostra": 60,
            "ic_inferior": -0.01,
            "ic_superior": 0.05,
            "evidencias": {"tag": tag, "inputs_faltantes": []},
        },
        {
            "sinal_id": "S5",
            "variante": "S",
            "estado": sig_estado_s5,
            "cobertura_ok": 1,
            "familias_convergentes": 1,
            "persistencia_obs": 1,
            "n_amostra": 60,
            "ic_inferior": -0.02,
            "ic_superior": 0.04,
            "evidencias": {"tag": tag, "inputs_faltantes": []},
        },
    ]
    return pilares, fals_rows, signals_list


def _assert_readers_parity(
    conn: sqlite3.Connection,
    db_path: Path,
    target_ref: str,
) -> tuple[LayerBSnapshot, dict[str, Any]]:
    snap = load_layer_b_snapshot(conn, target_ref)
    sc = load_mvp2_scorecard(db_path, data_ref=target_ref)

    assert sc["data_ref"] == snap.b_data_ref

    sc_pilares = {p["pilar_id"]: p for p in sc["pilares"]}
    assert set(sc_pilares.keys()) == set(snap.pilares.keys())
    for pid, p_snap in snap.pilares.items():
        p_sc = sc_pilares[pid]
        assert p_sc["estado"] == p_snap["estado"], f"Divergência pilar {pid}: sc={p_sc} snap={p_snap}"
        assert p_sc["cobertura_ok"] == p_snap["cobertura_ok"]
        assert p_sc["periodo_referencia"] == p_snap["periodo_referencia"]
        assert p_sc["data_ref"] == p_snap["data_ref"]

    sc_fals = {f["condicao_id"]: f for f in sc["falseabilidade"]}
    if sc["tese_geral"] is not None:
        sc_fals["TESE_GERAL"] = sc["tese_geral"]
    assert set(sc_fals.keys()) == set(snap.falseabilidade.keys())
    for fid, f_snap in snap.falseabilidade.items():
        f_sc = sc_fals[fid]
        assert f_sc["estado"] == f_snap["estado"], f"Divergência falseabilidade {fid}: sc={f_sc} snap={f_snap}"
        assert f_sc["cobertura_ok"] == f_snap["cobertura_ok"]
        assert f_sc["periodo_referencia"] == f_snap["periodo_referencia"]
        assert f_sc["data_ref"] == f_snap["data_ref"]

    sc_sinais = {
        (f"{s['sinal_id']}_{s['variante']}" if s.get("variante") else s["sinal_id"]): s
        for s in sc["sinais"]
    }
    assert set(sc_sinais.keys()) == set(snap.signals_mvp2.keys())
    for skey, s_snap in snap.signals_mvp2.items():
        s_sc = sc_sinais[skey]
        assert s_sc["estado"] == s_snap["estado"], f"Divergência sinal {skey}: sc={s_sc} snap={s_snap}"
        assert s_sc["cobertura_ok"] == s_snap["cobertura_ok"]
        assert s_sc["periodo_referencia"] == s_snap["periodo_referencia"]
        assert s_sc["data_ref"] == s_snap["data_ref"]

    return snap, sc


def test_b2_3_append_only_dedup_max_id_scenarios(tmp_path: Path) -> None:
    """F-03 / B2_3_APPEND_ONLY_DEDUP_MAX_ID: cenários (2026Q4 -> 2026Q3) e (2026Q3 -> 2026Q4 -> 2026Q3) no mesmo data_ref."""
    data_ref = "2026-12-19"

    # --- Cenário 1: 2026Q4 -> 2026Q3 no mesmo data_ref ---
    db1 = tmp_path / "b2_3_q4_to_q3.db"
    conn1 = get_connection(db1)
    apply_migrations(conn1)
    try:
        p_q4, f_q4, s_q4 = _make_layer_b_payload(
            pilar_estado="VERDE", fals_estado="NORMAL", tese_estado="DE_PE", sinal_estado="ALERTA", tag="run_q4"
        )
        p_q3, f_q3, s_q3 = _make_layer_b_payload(
            pilar_estado="AMARELO", fals_estado="ALERTA", tese_estado="ATRASOU", sinal_estado="NORMAL", tag="run_q3"
        )

        assert _persist_falsifiability_rows(conn1, f_q4, periodo_referencia="2026Q4", data_ref=data_ref, in_sample=1, run_id=None) == (6, 0)
        assert _persist_signals(conn1, s_q4, periodo_referencia="2026Q4", data_ref=data_ref, in_sample=1, run_id=None) == (6, 0)
        assert _persist_pilares(conn1, p_q4, periodo_referencia="2026Q4", data_ref=data_ref, in_sample=1, run_id=None) == (6, 0)

        assert _persist_falsifiability_rows(conn1, f_q3, periodo_referencia="2026Q3", data_ref=data_ref, in_sample=1, run_id=None) == (6, 0)
        assert _persist_signals(conn1, s_q3, periodo_referencia="2026Q3", data_ref=data_ref, in_sample=1, run_id=None) == (6, 0)
        assert _persist_pilares(conn1, p_q3, periodo_referencia="2026Q3", data_ref=data_ref, in_sample=1, run_id=None) == (6, 0)

        snap1, sc1 = _assert_readers_parity(conn1, db1, data_ref)
        assert snap1.tese_geral == "ATRASOU"
        assert all(v["periodo_referencia"] == "2026Q3" and v["estado"] == "AMARELO" for v in snap1.pilares.values())
        assert all(v["periodo_referencia"] == "2026Q3" for v in snap1.falseabilidade.values())
        assert all(v["periodo_referencia"] == "2026Q3" and v["estado"] == "NORMAL" for v in snap1.signals_mvp2.values())
        assert sc1["periodo_referencia"] == "2026Q3"
    finally:
        conn1.close()

    # --- Cenário 2: 2026Q3 -> 2026Q4 -> 2026Q3 no mesmo data_ref ---
    db2 = tmp_path / "b2_3_q3_q4_q3.db"
    conn2 = get_connection(db2)
    apply_migrations(conn2)
    try:
        p_q3, f_q3, s_q3 = _make_layer_b_payload(
            pilar_estado="AMARELO", fals_estado="ALERTA", tese_estado="ATRASOU", sinal_estado="CANDIDATO", tag="state_q3"
        )
        p_q4, f_q4, s_q4 = _make_layer_b_payload(
            pilar_estado="VERDE", fals_estado="NORMAL", tese_estado="DE_PE", sinal_estado="DISPARADO", tag="state_q4"
        )

        # 1ª execução: 2026Q3
        assert _persist_falsifiability_rows(conn2, f_q3, periodo_referencia="2026Q3", data_ref=data_ref, in_sample=1, run_id=None) == (6, 0)
        assert _persist_signals(conn2, s_q3, periodo_referencia="2026Q3", data_ref=data_ref, in_sample=1, run_id=None) == (6, 0)
        assert _persist_pilares(conn2, p_q3, periodo_referencia="2026Q3", data_ref=data_ref, in_sample=1, run_id=None) == (6, 0)

        # 2ª execução: 2026Q4
        assert _persist_falsifiability_rows(conn2, f_q4, periodo_referencia="2026Q4", data_ref=data_ref, in_sample=1, run_id=None) == (6, 0)
        assert _persist_signals(conn2, s_q4, periodo_referencia="2026Q4", data_ref=data_ref, in_sample=1, run_id=None) == (6, 0)
        assert _persist_pilares(conn2, p_q4, periodo_referencia="2026Q4", data_ref=data_ref, in_sample=1, run_id=None) == (6, 0)

        max_id_p_r2 = int(conn2.execute("SELECT MAX(id) FROM pilares_semaforo").fetchone()[0])
        max_id_f_r2 = int(conn2.execute("SELECT MAX(id) FROM falseabilidade_estado").fetchone()[0])
        max_id_s_r2 = int(conn2.execute("SELECT MAX(id) FROM sinais_compostos_estado").fetchone()[0])

        snap_r2, _ = _assert_readers_parity(conn2, db2, data_ref)
        assert snap_r2.tese_geral == "DE_PE"
        assert all(v["periodo_referencia"] == "2026Q4" for v in snap_r2.pilares.values())

        # 3ª execução: volta a 2026Q3 com o MESMO payload da 1ª execução -> DEVE gravar novo estado com id > MAX(id) anterior!
        assert _persist_falsifiability_rows(conn2, f_q3, periodo_referencia="2026Q3", data_ref=data_ref, in_sample=1, run_id=None) == (6, 0)
        assert _persist_signals(conn2, s_q3, periodo_referencia="2026Q3", data_ref=data_ref, in_sample=1, run_id=None) == (6, 0)
        assert _persist_pilares(conn2, p_q3, periodo_referencia="2026Q3", data_ref=data_ref, in_sample=1, run_id=None) == (6, 0)

        max_id_p_r3 = int(conn2.execute("SELECT MAX(id) FROM pilares_semaforo").fetchone()[0])
        max_id_f_r3 = int(conn2.execute("SELECT MAX(id) FROM falseabilidade_estado").fetchone()[0])
        max_id_s_r3 = int(conn2.execute("SELECT MAX(id) FROM sinais_compostos_estado").fetchone()[0])
        assert max_id_p_r3 > max_id_p_r2
        assert max_id_f_r3 > max_id_f_r2
        assert max_id_s_r3 > max_id_s_r2

        snap_r3, sc_r3 = _assert_readers_parity(conn2, db2, data_ref)
        assert snap_r3.tese_geral == "ATRASOU"
        assert all(v["periodo_referencia"] == "2026Q3" and v["estado"] == "AMARELO" for v in snap_r3.pilares.values())
        assert all(v["periodo_referencia"] == "2026Q3" for v in snap_r3.falseabilidade.values())
        assert all(v["periodo_referencia"] == "2026Q3" and v["estado"] == "CANDIDATO" for v in snap_r3.signals_mvp2.values())
        assert sc_r3["periodo_referencia"] == "2026Q3"

        # 4ª execução: repetição imediata do mesmo estado 2026Q3 -> estritamente idempotente (0 inseridos, 6 ignorados)
        assert _persist_falsifiability_rows(conn2, f_q3, periodo_referencia="2026Q3", data_ref=data_ref, in_sample=1, run_id=None) == (0, 6)
        assert _persist_signals(conn2, s_q3, periodo_referencia="2026Q3", data_ref=data_ref, in_sample=1, run_id=None) == (0, 6)
        assert _persist_pilares(conn2, p_q3, periodo_referencia="2026Q3", data_ref=data_ref, in_sample=1, run_id=None) == (0, 6)
    finally:
        conn2.close()


def test_layer_b_readers_parity_all_keys_and_pit(tmp_path: Path) -> None:
    """F-03: paridade absoluta entre load_layer_b_snapshot e load_mvp2_scorecard em pilares, falseabilidade e sinais."""
    db_path = tmp_path / "layer_b_parity.db"
    conn = get_connection(db_path)
    apply_migrations(conn)
    try:
        # Snapshot 1 em 2026-12-10 (com linhas antigas de calculado_em posterior para garantir que MAX(id) vence)
        p1, f1, s1 = _make_layer_b_payload(
            pilar_estado="VERMELHO", fals_estado="ATIVADA", tese_estado="FALHOU", sinal_estado="DISPARADO", tag="d10_v1"
        )
        p2, f2, s2 = _make_layer_b_payload(
            pilar_estado="VERDE", fals_estado="NORMAL", tese_estado="DE_PE", sinal_estado="NORMAL", tag="d10_v2"
        )
        _persist_falsifiability_rows(conn, f1, periodo_referencia="2026Q4", data_ref="2026-12-10", in_sample=1, run_id=None)
        _persist_signals(conn, s1, periodo_referencia="2026Q4", data_ref="2026-12-10", in_sample=1, run_id=None)
        _persist_pilares(conn, p1, periodo_referencia="2026Q4", data_ref="2026-12-10", in_sample=1, run_id=None)

        # Força calculado_em futuro nos registros mais antigos (id menor) para testar que MAX(id) prevalece
        conn.execute("UPDATE pilares_semaforo SET calculado_em = '2099-01-01T00:00:00Z'")
        conn.execute("UPDATE falseabilidade_estado SET calculado_em = '2099-01-01T00:00:00Z'")
        conn.execute("UPDATE sinais_compostos_estado SET calculado_em = '2099-01-01T00:00:00Z'")
        conn.commit()

        _persist_falsifiability_rows(conn, f2, periodo_referencia="2026Q3", data_ref="2026-12-10", in_sample=1, run_id=None)
        _persist_signals(conn, s2, periodo_referencia="2026Q3", data_ref="2026-12-10", in_sample=1, run_id=None)
        _persist_pilares(conn, p2, periodo_referencia="2026Q3", data_ref="2026-12-10", in_sample=1, run_id=None)

        # Snapshot 2 em 2026-12-18
        p3, f3, s3 = _make_layer_b_payload(
            pilar_estado="AMARELO", fals_estado="ALERTA", tese_estado="ATRASOU", sinal_estado="ALERTA", tag="d18"
        )
        _persist_falsifiability_rows(conn, f3, periodo_referencia="2026Q3", data_ref="2026-12-18", in_sample=1, run_id=None)
        _persist_signals(conn, s3, periodo_referencia="2026Q3", data_ref="2026-12-18", in_sample=1, run_id=None)
        _persist_pilares(conn, p3, periodo_referencia="2026Q3", data_ref="2026-12-18", in_sample=1, run_id=None)

        # 1. Antes do primeiro snapshot -> ambos vazios
        snap_before, sc_before = _assert_readers_parity(conn, db_path, "2026-12-09")
        assert snap_before.b_data_ref is None
        assert sc_before["has_data"] is False

        # 2. Data exata do primeiro snapshot -> ambos leem v2 (MAX(id), ignorando calculado_em=2099 e periodo 2026Q4)
        snap_10, _ = _assert_readers_parity(conn, db_path, "2026-12-10")
        assert snap_10.b_data_ref == "2026-12-10"
        assert snap_10.tese_geral == "DE_PE"

        # 3. Data intermediária (PIT: MAX(data_ref) <= 2026-12-15 -> resolve 2026-12-10)
        snap_15, _ = _assert_readers_parity(conn, db_path, "2026-12-15")
        assert snap_15.b_data_ref == "2026-12-10"
        assert snap_15.tese_geral == "DE_PE"

        # 4. Data posterior ao último snapshot -> resolve 2026-12-18
        snap_20, _ = _assert_readers_parity(conn, db_path, "2026-12-20")
        assert snap_20.b_data_ref == "2026-12-18"
        assert snap_20.tese_geral == "ATRASOU"
    finally:
        conn.close()
