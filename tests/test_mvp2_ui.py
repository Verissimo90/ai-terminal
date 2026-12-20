"""Testes offline e AppTest para o Bloco 3C: Scorecard & Tese (MVP 2) e Leitura Dinâmica."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from terminal.explanations import build_terminal_readings
from terminal.glossario import MAPA_FALSEABILIDADE, MAPA_SINAIS_COMPOSTOS
from terminal.read_model import (
    load_mvp2_scorecard,
    load_mvp2_series,
    open_readonly_connection,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = PROJECT_ROOT / "db" / "migrations"
STREAMLIT_APP_PATH = PROJECT_ROOT / "app" / "streamlit_app.py"
LIVE_DB_PATH = PROJECT_ROOT / "data" / "ai_terminal.db"


def _create_temp_migrated_db(tmp_path: Path, name: str = "test_mvp2_ui.db") -> Path:
    """Aplica as migrações SQL via sqlite3 puro (sem depender de PyYAML)."""
    db_path = tmp_path / name
    conn = sqlite3.connect(db_path)
    try:
        for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
            conn.executescript(sql_file.read_text(encoding="utf-8"))
        conn.commit()
    finally:
        conn.close()
    return db_path


def _populate_synthetic_mvp2_db(
    db_path: Path,
    *,
    data_ref: str = "2026-12-19",
    periodo: str = "2026Q3",
    in_sample: int = 1,
    all_complete: bool = False,
) -> None:
    """Popula um snapshot sintético completo de pilares, F1–F5, S1–S5, kpi_valores e macro_series."""
    conn = sqlite3.connect(db_path)
    try:
        # 1. Pilares (P1..P6)
        pilar_rows = [
            (
                "P1",
                "VERDE" if all_complete else "INCOMPLETO",
                1 if all_complete else 0,
                {
                    "nome": "Fronteira Tecnológica",
                    "n_registros": 4 if all_complete else 0,
                    "kpis_encontrados": ["P1.1", "P1.2"] if all_complete else [],
                    "p1_1_subindo": True if all_complete else None,
                    "p1_2_caindo": True if all_complete else None,
                    "motivo": "P1 VERDE" if all_complete else "P1 INCOMPLETO: faltam benchmarks.",
                    "inputs_faltantes": [] if all_complete else ["p1_benchmarks (P1.1, P1.2, P1.3)"],
                },
            ),
            (
                "P2",
                "AMARELO" if all_complete else "INCOMPLETO",
                1 if all_complete else 0,
                {
                    "nome": "Infraestrutura & Gargalos Físicos",
                    "p2_1_big4_capex_rev": 0.35,
                    "p2_1_big4_capex_yoy": 0.78,
                    "p2_2_tsmc_yoy_ultimo": 0.25 if all_complete else None,
                    "p2_3_ppi_mes": "2026-11",
                    "p2_3_ppi_yoy_ultimo": 0.059,
                    "p2_4_dio_crescentes": 4,
                    "f5_estado": "NORMAL" if all_complete else "INCOMPLETO",
                    "motivo": "P2 AMARELO" if all_complete else "P2 INCOMPLETO: faltam tsmc_receita_mensal (P2.2).",
                    "inputs_faltantes": [] if all_complete else ["tsmc_receita_mensal (P2.2)"],
                },
            ),
            (
                "P3",
                "VERDE" if all_complete else "INCOMPLETO",
                1 if all_complete else 0,
                {
                    "nome": "Adoção Corporativa",
                    "p3_2_g_yoy": 0.37,
                    "p3_2_a_t": 0.018,
                    "p3_4_now": {"yoy": 0.22},
                    "p3_4_crm": {"yoy": 0.10},
                    "f2_estado": "NORMAL" if all_complete else "INCOMPLETO",
                    "f4_estado": "NORMAL",
                    "motivo": "P3 VERDE" if all_complete else "P3 INCOMPLETO: falta rpo_backlog_trimestral (AMZN).",
                    "inputs_faltantes": [] if all_complete else ["rpo_backlog_trimestral (AMZN)"],
                },
            ),
            (
                "P4",
                "VERDE" if all_complete else "INCOMPLETO",
                1 if all_complete else 0,
                {
                    "nome": "Monetização & Retorno sobre Capital",
                    "p4_1_big4": 0.95,
                    "p4_4_big4": 0.41,
                    "f1_estado": "NORMAL" if all_complete else "INCOMPLETO",
                    "f3_estado": "NORMAL",
                    "fcf_margin_usado": False,
                    "motivo": "P4 VERDE" if all_complete else "P4 INCOMPLETO: falta receita_nuvem_trimestral.",
                    "inputs_faltantes": [] if all_complete else ["receita_nuvem_trimestral (P4.2: AMZN, MSFT, GOOGL)"],
                },
            ),
            (
                "P5",
                "VERDE" if all_complete else "INCOMPLETO",
                1 if all_complete else 0,
                {
                    "nome": "Cibersegurança de Plataforma",
                    "p5_1_edgar": {
                        "CRWD": {"rpo_yoy": 0.48, "rev_yoy": 0.28},
                        "PANW": {"rpo_yoy": 0.35, "rev_yoy": 0.39},
                    },
                    "motivo": "P5 VERDE" if all_complete else "P5 INCOMPLETO: falta arr_ciberseguranca.",
                    "inputs_faltantes": [] if all_complete else ["arr_ciberseguranca (P5.2: CRWD)", "arr_ciberseguranca (P5.2: PANW)"],
                },
            ),
            (
                "P6",
                "VERDE" if all_complete else "INCOMPLETO",
                1 if all_complete else 0,
                {
                    "nome": "Robótica Industrial (Satélite)",
                    "ifr_yoy": 0.08 if all_complete else None,
                    "periodo_ultimo": "2026" if all_complete else None,
                    "n_registros_ifr": 3 if all_complete else 0,
                    "motivo": "P6 VERDE" if all_complete else "P6 INCOMPLETO: falta p6_ifr_robotica.",
                    "inputs_faltantes": [] if all_complete else ["p6_ifr_robotica (P6.1, >= 2 anos)"],
                },
            ),
        ]
        for pid, est, cov, det in pilar_rows:
            conn.execute(
                """
                INSERT INTO pilares_semaforo (
                    pilar_id, periodo_referencia, data_ref, estado, cobertura_ok, in_sample, detalhes_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (pid, periodo, data_ref, est, cov, in_sample, json.dumps(det, ensure_ascii=False)),
            )

        # 2. Falseabilidade (F1..F5 + TESE_GERAL)
        fals_rows = [
            (
                "F1",
                "NORMAL" if all_complete else "INCOMPLETO",
                0,
                1 if all_complete else 0,
                {
                    "motivo": "F1 normal." if all_complete else "Falta receita_nuvem_trimestral em manual_inputs.yaml.",
                    "inputs_faltantes": [] if all_complete else ["receita_nuvem_trimestral"],
                },
            ),
            (
                "F2",
                "NORMAL" if all_complete else "INCOMPLETO",
                0 if all_complete else 1,
                1 if all_complete else 0,
                {
                    "motivo": "F2 normal." if all_complete else "Quórum inconclusivo: falta o RPO de AMZN para desempatar.",
                    "emissores_rpo_ausentes": [] if all_complete else ["AMZN"],
                    "trimestres_avaliados": [{"periodo": periodo, "desacelerando": ["MSFT", "GOOGL"], "ausentes": [] if all_complete else ["AMZN"]}],
                    "inputs_faltantes": [] if all_complete else ["rpo_backlog_trimestral (AMZN)"],
                },
            ),
            (
                "F3",
                "NORMAL",
                0,
                1,
                {
                    "motivo": "P4.1 > 1.0 em apenas 1/4 (AMZN).",
                    "trimestres_avaliados": [
                        {
                            "periodo": periodo,
                            "p4_1_por_emissor": {"AMZN": 1.30, "GOOGL": 0.91, "META": 0.81, "MSFT": 0.77},
                            "p4_4_big4_atual": 0.416,
                        }
                    ],
                    "inputs_faltantes": [],
                },
            ),
            (
                "F4",
                "NORMAL",
                0,
                1,
                {
                    "motivo": "F4 normal: 0/4 trimestres satisfazem ambos os braços.",
                    "inputs_faltantes": [],
                },
            ),
            (
                "F5",
                "NORMAL" if all_complete else "INCOMPLETO",
                2,
                1 if all_complete else 0,
                {
                    "motivo": "F5 normal." if all_complete else "Receita mensal TSMC ausente em manual_inputs.yaml.",
                    "braco_dio_ttm": {
                        "estado_braco": "ATIVO",
                        "ativo": True,
                        "trimestres_consecutivos": 2,
                        "motivo": "DIO_TTM YoY crescente em 4/4 (NVDA, AMD, MU, AVGO).",
                    },
                    "braco_tsmc_mensal": {
                        "estado_braco": "INATIVO" if all_complete else "SEM_DADO",
                        "motivo": "TSMC YoY positivo." if all_complete else "Ausente em manual_inputs.yaml.",
                    },
                    "inputs_faltantes": [] if all_complete else ["tsmc_receita_mensal"],
                },
            ),
            (
                "TESE_GERAL",
                "DE_PE" if all_complete else "INCOMPLETO",
                None,
                1 if all_complete else 0,
                {
                    "veredito": "DE_PE" if all_complete else "INCOMPLETO",
                    "motivo": (
                        "Tese DE_PE: nenhuma condição F1–F5 ativada com cobertura integral."
                        if all_complete
                        else "Veredito INCOMPLETO: regras centrais sem cobertura (F1, F2)."
                    ),
                    "inputs_faltantes": [] if all_complete else ["receita_nuvem_trimestral", "rpo_backlog_trimestral (AMZN)", "tsmc_receita_mensal"],
                },
            ),
        ]
        for cid, est, t_cons, cov, det in fals_rows:
            payload = json.dumps(det, ensure_ascii=False)
            conn.execute(
                """
                INSERT INTO falseabilidade_estado (
                    condicao_id, periodo_referencia, data_ref, estado, trimestres_consecutivos,
                    cobertura_ok, in_sample, evidencia_json, detalhes_json, versao_tese
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'thesis-v1')
                """,
                (cid, periodo, data_ref, est, t_cons, cov, in_sample, payload, payload),
            )

        # 3. Sinais Compostos (S1..S4, S5-E, S5-S)
        sinais_rows = [
            (
                "S1",
                None,
                "NORMAL" if all_complete else "INCOMPLETO",
                1 if all_complete else 2,
                0,
                1 if all_complete else 0,
                24,
                None,
                None,
                {
                    "nome": "Exaustão de CAPEX",
                    "motivo": "S1 NORMAL" if all_complete else "P4.2 (receita_nuvem_trimestral) ausente em manual_inputs.yaml",
                    "inputs_faltantes": [] if all_complete else ["receita_nuvem_trimestral"],
                },
            ),
            (
                "S2",
                None,
                "DISPARADO",
                2,
                2,
                1,
                None,
                None,
                None,
                {"nome": "Monetização emergente", "motivo": "S2 DISPARADO: >= 2 famílias convergentes por 2 obs.", "inputs_faltantes": []},
            ),
            (
                "S3",
                None,
                "NORMAL",
                1,
                0,
                1,
                None,
                None,
                None,
                {"nome": "Gargalo físico persistente", "motivo": "S3 NORMAL: 1 família ativa.", "inputs_faltantes": []},
            ),
            (
                "S4",
                None,
                "ALERTA",
                2,
                2,
                1,
                20,
                None,
                None,
                {
                    "nome": "Rotação de captura de valor",
                    "motivo": "S4 ALERTA: CANDIDATO_3M + 1/2 família fundamental ativa.",
                    "nota_estrangeiros_share_jusante": "Emissores estrangeiros ausentes: TSM, ASML, ASX",
                    "inputs_faltantes": [],
                },
            ),
            (
                "S5",
                "E",
                "NORMAL",
                0,
                0,
                1,
                63,
                0.34,
                0.70,
                {
                    "nome": "Desacoplamento tecnológico (Variante E)",
                    "motivo": "S5-E NORMAL (n=63, IC95%=[0.34, 0.70]).",
                    "observacao_atual": {"corr_1t": 0.54, "corr_4t_ref": 0.31, "z_spread": 0.4, "n": 63, "ic_95": [0.34, 0.70]},
                    "inputs_faltantes": [],
                },
            ),
            (
                "S5",
                "S",
                "ALERTA",
                2,
                2,
                1,
                63,
                0.40,
                0.62,
                {
                    "nome": "Desacoplamento tecnológico (Variante S)",
                    "motivo": "S5-S ALERTA (teto máximo aplicado; n=63, IC95%=[0.40, 0.62]).",
                    "observacao_atual": {"corr_1t": 0.52, "corr_4t_ref": 0.75, "z_spread": 2.3, "n": 63, "ic_95": [0.40, 0.62]},
                    "inputs_faltantes": [],
                },
            ),
        ]
        for sid, var, est, fam, pers, cov, n_amp, ic_lo, ic_hi, ev in sinais_rows:
            payload = json.dumps(ev, ensure_ascii=False)
            conn.execute(
                """
                INSERT INTO sinais_compostos_estado (
                    sinal_id, variante, periodo_referencia, data_ref, estado,
                    familias_convergentes, observacoes_persistentes, persistencia_obs,
                    cobertura_ok, n_amostra, ic_inferior, ic_superior, in_sample,
                    evidencia_json, evidencias_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (sid, var, periodo, data_ref, est, fam, pers, pers, cov, n_amp, ic_lo, ic_hi, in_sample, payload, payload),
            )

        # 4. Séries históricas em kpi_valores e macro_series (inclui FCF_MARGIN para provar isolamento)
        kpi_seed = [
            ("P2.4", "NVDA", "2026Q2", 110.0, {"dio_ttm_yoy": 0.15, "dio_ttm_yoy_dias": 14.0}),
            ("P2.4", "NVDA", "2026Q3", 122.0, {"dio_ttm_yoy": 0.24, "dio_ttm_yoy_dias": 23.0}),
            ("P2.4_YOY", "NVDA", "2026Q2", 0.15, {}),
            ("P2.4_YOY", "NVDA", "2026Q3", 0.24, {}),
            ("P2.4", "AMD", "2026Q3", 135.0, {"dio_ttm_yoy": 0.23}),
            ("P2.4_YOY", "AMD", "2026Q3", 0.23, {}),
            ("P4.4", "BIG4", "2026Q2", 0.365, {"divida_liquida_ttm": 150e9, "capex_total_ttm": 410e9}),
            ("P4.4", "BIG4", "2026Q3", 0.416, {"divida_liquida_ttm": 200e9, "capex_total_ttm": 480e9}),
            ("P4.4", "MSFT", "2026Q3", 0.25, {"divida_liquida_ttm": 30e9, "capex_total_ttm": 120e9}),
            ("PPI_TRANSFORMADORES_YoY", "PCU335311335311", "2026-10", 0.055, {}),
            ("PPI_TRANSFORMADORES_YoY", "PCU335311335311", "2026-11", 0.059, {}),
            (
                "SHARE_JUSANTE",
                "CADEIA_EX_HYPERSCALERS",
                "2026Q2",
                0.285,
                {"share_jusante_constante_t": 0.285, "delta_share_qoq": -0.005, "gp_jusante_ttm": 100e9, "gp_montante_ttm": 250e9, "n_universo_constante": 20, "nota_estrangeiros": "Sem TSM/ASML/ASX"},
            ),
            (
                "SHARE_JUSANTE",
                "CADEIA_EX_HYPERSCALERS",
                "2026Q3",
                0.292,
                {"share_jusante_constante_t": 0.292, "delta_share_qoq": 0.007, "gp_jusante_ttm": 108e9, "gp_montante_ttm": 262e9, "n_universo_constante": 20, "nota_estrangeiros": "Sem TSM/ASML/ASX"},
            ),
            ("P3.2_G_YOY", "SW_USAGE_BASED", "2026Q2", 0.354, {}),
            ("P3.2", "SW_USAGE_BASED", "2026Q2", 0.025, {}),
            ("P3.2_G_YOY", "SW_USAGE_BASED", "2026Q3", 0.372, {}),
            ("P3.2", "SW_USAGE_BASED", "2026Q3", 0.018, {}),
            ("FCF_MARGIN", "BIG4", "2026Q3", 0.03, {}),
        ]
        for kid, ent, per, val, meta in kpi_seed:
            conn.execute(
                """
                INSERT OR IGNORE INTO kpi_valores (
                    kpi_id, entidade, periodo, valor, valor_is_na, classe_dado,
                    cobertura_ok, in_sample, metadados_json, calculado_em
                ) VALUES (?, ?, ?, ?, 0, 'B', 1, ?, ?, ?)
                """,
                (kid, ent, per, val, in_sample, json.dumps(meta, ensure_ascii=False), f"{data_ref}T12:00:00Z"),
            )

        macro_seed = [
            ("PCU335311335311", "2025-10-01", 310.0),
            ("PCU335311335311", "2025-11-01", 312.0),
            ("PCU335311335311", "2026-10-01", 327.05),
            ("PCU335311335311", "2026-11-01", 330.40),
        ]
        for sid, dt, val in macro_seed:
            conn.execute(
                """
                INSERT OR IGNORE INTO macro_series (serie_id, fonte, data_obs, valor, classe_dado, in_sample)
                VALUES (?, 'FRED', ?, ?, 'A', ?)
                """,
                (sid, dt, val, in_sample),
            )
        conn.commit()
    finally:
        conn.close()


def test_read_model_mvp2_readonly_multiple_refs_and_series(tmp_path: Path) -> None:
    db_path = _create_temp_migrated_db(tmp_path, "multi_ref.db")
    _populate_synthetic_mvp2_db(db_path, data_ref="2026-12-19", periodo="2026Q3", in_sample=1, all_complete=False)
    _populate_synthetic_mvp2_db(db_path, data_ref="2027-01-15", periodo="2026Q4", in_sample=0, all_complete=True)

    # Confirma conexão estritamente read-only (PRAGMA query_only = ON)
    ro_conn = open_readonly_connection(db_path)
    try:
        with pytest.raises(sqlite3.OperationalError):
            ro_conn.execute("DELETE FROM pilares_semaforo")
    finally:
        ro_conn.close()

    # Default pega data_ref mais recente (PROSPECTIVO)
    latest = load_mvp2_scorecard(db_path)
    assert latest["has_data"] is True
    assert latest["available_data_refs"] == ["2027-01-15", "2026-12-19"]
    assert latest["data_ref"] == "2027-01-15"
    assert latest["in_sample"] == 0
    assert latest["in_sample_label"] == "PROSPECTIVO"
    assert latest["tese_geral"]["estado"] == "DE_PE"
    assert latest["counts"]["pilares_completos"] == 6
    assert latest["manual_inputs_checklist"] == []

    # Seleção explícita do snapshot anterior (IN-SAMPLE)
    hist = load_mvp2_scorecard(db_path, data_ref="2026-12-19")
    assert hist["data_ref"] == "2026-12-19"
    assert hist["in_sample"] == 1
    assert hist["in_sample_label"] == "IN-SAMPLE"
    assert hist["tese_geral"]["estado"] == "INCOMPLETO"
    assert [p["pilar_id"] for p in hist["pilares"]] == ["P1", "P2", "P3", "P4", "P5", "P6"]
    assert [f["condicao_id"] for f in hist["falseabilidade"]] == ["F1", "F2", "F3", "F4", "F5"]
    assert [s["codigo"] for s in hist["sinais"]] == ["S1", "S2", "S3", "S4", "S5-E", "S5-S"]
    assert hist["counts"]["sinais_ativos"] == 3  # S2 DISPARADO, S4 ALERTA, S5-S ALERTA
    chk_keys = [c["input_key"] for c in hist["manual_inputs_checklist"]]
    assert "receita_nuvem_trimestral" in chk_keys
    assert "rpo_backlog_trimestral (AMZN)" in chk_keys
    assert "tsmc_receita_mensal" in chk_keys

    # Séries históricas de auditoria (e FCF_MARGIN nunca misturado)
    series = load_mvp2_series(db_path)
    assert set(series.keys()) == {"dio", "p4_4", "ppi", "share_jusante", "p3_2"}
    assert not series["dio"].empty
    assert set(series["dio"]["entidade"]) == {"NVDA", "AMD"}
    assert not series["p4_4"].empty
    assert "BIG4" in set(series["p4_4"]["entidade"])
    assert not series["ppi"].empty
    assert "yoy" in series["ppi"].columns and "nivel" in series["ppi"].columns
    assert not series["share_jusante"].empty
    assert not series["p3_2"].empty
    for df in series.values():
        assert "FCF_MARGIN" not in df.columns


def test_read_model_and_explanations_without_evaluate_mvp2(tmp_path: Path) -> None:
    empty_db = _create_temp_migrated_db(tmp_path, "no_mvp2.db")
    sc = load_mvp2_scorecard(empty_db)
    assert sc["has_data"] is False
    assert sc["tese_geral"] is None
    assert sc["pilares"] == []
    assert sc["falseabilidade"] == []
    assert sc["sinais"] == []

    series = load_mvp2_series(empty_db)
    assert all(df.empty for df in series.values())

    # build_terminal_readings continua compatível sem mvp2_scorecard populado
    readings = build_terminal_readings({"mvp2_scorecard": sc})
    assert readings["motor_mvp2"]["disponivel"] is False
    assert readings["motor_mvp2"]["veredito"] == "NAO_EXECUTADO"
    assert "evaluate-mvp2" in readings["motor_mvp2"]["bullets"][0]


def test_glossario_real_mvp2_badges_and_explanations_executive_summary(tmp_path: Path) -> None:
    # Badges atualizados em glossario.py (zero "previsto no MVP 2" / "Motor no MVP 2" / "Parcial no MVP 1")
    allowed = {"Ativo no Motor MVP 2", "Aguardando manual_inputs.yaml"}
    for item in (*MAPA_FALSEABILIDADE, *MAPA_SINAIS_COMPOSTOS):
        assert item["status_mvp"] in allowed, f"Badge desatualizado em {item['id']}: {item['status_mvp']}"

    f_by_id = {x["id"]: x["status_mvp"] for x in MAPA_FALSEABILIDADE}
    assert f_by_id["F3"] == "Ativo no Motor MVP 2"
    assert f_by_id["F4"] == "Ativo no Motor MVP 2"
    assert f_by_id["F1"] == "Aguardando manual_inputs.yaml"

    s_by_id = {x["id"]: x["status_mvp"] for x in MAPA_SINAIS_COMPOSTOS}
    assert s_by_id["S2"] == "Ativo no Motor MVP 2"
    assert s_by_id["S5"] == "Ativo no Motor MVP 2"
    assert s_by_id["S1"] == "Aguardando manual_inputs.yaml"

    # Resumo executivo em build_terminal_readings reflete estados reais + top 3 manuais
    db_path = _create_temp_migrated_db(tmp_path, "exec_summary.db")
    _populate_synthetic_mvp2_db(db_path, data_ref="2026-12-19", periodo="2026Q3", in_sample=1, all_complete=False)
    sc = load_mvp2_scorecard(db_path)
    readings = build_terminal_readings({"mvp2_scorecard": sc})
    exec_sum = readings["motor_mvp2"]
    assert exec_sum["disponivel"] is True
    assert exec_sum["veredito"] == "INCOMPLETO"
    assert exec_sum["in_sample_label"] == "IN-SAMPLE"
    assert len(exec_sum["top_3_inputs_pendentes"]) == 3
    joined = "\n".join(exec_sum["bullets"])
    assert "TESE_GERAL" in joined
    assert "S2" in joined and "DISPARADO" in joined
    assert "DIO_TTM" in joined


def test_streamlit_apptest_in_sample_vs_prospectivo_and_empty_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    streamlit_testing = pytest.importorskip("streamlit.testing.v1")
    AppTest = streamlit_testing.AppTest

    # 1. Banco sem evaluate-mvp2: renderiza todas as 6 abas sem exceção
    empty_db = _create_temp_migrated_db(tmp_path, "empty_ui.db")
    monkeypatch.setenv("TERMINAL_DB_PATH", str(empty_db))
    at_empty = AppTest.from_file(str(STREAMLIT_APP_PATH), default_timeout=10).run()
    assert not at_empty.exception
    assert len(at_empty.tabs) == 6
    assert any("Scorecard MVP 2 ainda não populado" in (w.proto.title or "") or "evaluate-mvp2" in w.value for w in at_empty.warning)

    # 2. Banco com 2 snapshots: 2027-01-15 (PROSPECTIVO) e 2026-12-19 (IN-SAMPLE com manuais faltantes)
    multi_db = _create_temp_migrated_db(tmp_path, "multi_ui.db")
    _populate_synthetic_mvp2_db(multi_db, data_ref="2026-12-19", periodo="2026Q3", in_sample=1, all_complete=False)
    _populate_synthetic_mvp2_db(multi_db, data_ref="2027-01-15", periodo="2026Q4", in_sample=0, all_complete=True)

    monkeypatch.setenv("TERMINAL_DB_PATH", str(multi_db))
    at = AppTest.from_file(str(STREAMLIT_APP_PATH), default_timeout=10).run()
    assert not at.exception
    md_all = "\n".join(m.value for m in at.markdown)
    assert "PROSPECTIVO" in md_all
    assert "DE_PE" in md_all

    # Troca para o snapshot IN-SAMPLE via selectbox
    at.selectbox(key="mvp2_data_ref_selector").select("2026-12-19").run()
    assert not at.exception
    md_hist = "\n".join(m.value for m in at.markdown)
    assert "IN-SAMPLE" in md_hist
    assert "Falta em manual_inputs.yaml" in md_hist
    assert "receita_nuvem_trimestral" in md_hist
    assert "tsmc_receita_mensal" in md_hist
    assert "rpo_backlog_trimestral (AMZN)" in md_hist


def test_streamlit_apptest_smoke_all_5_tabs_under_3s(monkeypatch: pytest.MonkeyPatch) -> None:
    streamlit_testing = pytest.importorskip("streamlit.testing.v1")
    if not LIVE_DB_PATH.exists():
        pytest.skip("Base local data/ai_terminal.db ausente para smoke test das 5 abas.")

    monkeypatch.setenv("TERMINAL_DB_PATH", str(LIVE_DB_PATH))
    AppTest = streamlit_testing.AppTest

    t0 = time.perf_counter()
    at = AppTest.from_file(str(STREAMLIT_APP_PATH), default_timeout=10).run()
    initial_elapsed = time.perf_counter() - t0
    assert not at.exception
    assert len(at.tabs) == 6
    assert initial_elapsed < 3.0, f"Carga inicial excedeu 3.0s: {initial_elapsed:.2f}s"

    # Valida conteúdo da 1ª aba (Scorecard & Tese)
    md_tab1 = "\n".join(m.value for m in at.markdown)
    assert "IN-SAMPLE" in md_tab1
    assert "P1 —" in md_tab1 and "P6 —" in md_tab1
    # Na base real, quando todos os blocos de manual_inputs.yaml estão preenchidos,
    # nenhum pilar fica INCOMPLETO; o badge "Falta em manual_inputs.yaml" segue validado
    # no teste sintético acima.
    if ":gray-badge[:material/help_outline: INCOMPLETO]" in md_tab1:
        assert "Falta em manual_inputs.yaml" in md_tab1
    else:
        assert "VERDE" in md_tab1
        assert "Todos os estrangeiros (TSM, ASML, ASX) incluídos." in md_tab1
    assert len(at.echarts_chart) >= 5  # DIO, PPI, P4.4, SHARE_JUSANTE, P3.2

    # Interage com o toggle DIO (dias) -> DIO YoY (%)
    at.segmented_control(key="mvp2_dio_mode").set_value("DIO YoY (%)").run()
    assert not at.exception

    # Percorre todas as outras 4 abas e garante zero exceções e tempo < 3.0s
    other_tabs = [
        ":material/show_chart: Cestas (Base 100)",
        ":material/compare_arrows: Força Relativa",
        ":material/account_balance: Hyperscalers (CAPEX & Caixa)",
        ":material/menu_book: Leitura & Glossário",
    ]
    for tab_label in other_tabs:
        t_tab = time.perf_counter()
        at.session_state["mvp1_tabs"] = tab_label
        at.run()
        elapsed_tab = time.perf_counter() - t_tab
        assert not at.exception, f"Exceção na aba {tab_label}: {at.exception}"
        assert elapsed_tab < 3.0, f"Aba {tab_label} excedeu 3.0s: {elapsed_tab:.2f}s"

    # Na 5ª aba, confirma que o resumo executivo do Motor MVP 2 está presente
    md_tab5 = "\n".join(m.value for m in at.markdown)
    assert "Resumo executivo do Motor MVP 2" in md_tab5
    assert "TESE_GERAL" in md_tab5


def test_kpi_valores_dedup_orders_by_id_desc_over_calculado_em(tmp_path: Path) -> None:
    """F-03: load_mvp2_series deve deduplicar kpi_valores por id DESC (MAX(id)), ignorando calculado_em."""
    db_path = _create_temp_migrated_db(tmp_path, "kpi_id_desc.db")
    conn = sqlite3.connect(db_path)
    try:
        # id=1 tem calculado_em futuro, mas id=2 é a inserção append-only mais recente -> id=2 deve vencer
        conn.execute(
            """
            INSERT INTO kpi_valores (
                kpi_id, entidade, periodo, valor, valor_is_na, classe_dado,
                cobertura_ok, in_sample, metadados_json, calculado_em
            ) VALUES ('P2.4', 'NVDA', '2026Q3', 999.0, 0, 'A', 1, 1, '{}', '2026-12-25T12:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO kpi_valores (
                kpi_id, entidade, periodo, valor, valor_is_na, classe_dado,
                cobertura_ok, in_sample, metadados_json, calculado_em
            ) VALUES ('P2.4', 'NVDA', '2026Q3', 111.5, 0, 'A', 1, 1, '{}', '2026-12-19T08:00:00Z')
            """
        )
        conn.commit()
    finally:
        conn.close()

    series = load_mvp2_series(db_path)
    dio_df = series["dio"]
    assert len(dio_df) == 1
    assert float(dio_df.iloc[0]["dio_ttm"]) == pytest.approx(111.5)


def test_ui_p1_card_displays_n_registros_nonzero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """UI-P1: cartão P1 no Streamlit deve exibir n_registros > 0 tanto em VERDE quanto em INCOMPLETO por staleness."""
    streamlit_testing = pytest.importorskip("streamlit.testing.v1")
    AppTest = streamlit_testing.AppTest

    # 1. Ramo VERDE com n_registros > 0
    db_path = _create_temp_migrated_db(tmp_path, "ui_p1_n_registros.db")
    _populate_synthetic_mvp2_db(db_path, all_complete=True)

    monkeypatch.setenv("TERMINAL_DB_PATH", str(db_path))
    at = AppTest.from_file(str(STREAMLIT_APP_PATH), default_timeout=10).run()
    assert not at.exception
    md_tab1 = "\n".join(m.value for m in at.markdown)
    assert "Benchmarks manuais carregados: **4** (P1.1, P1.2)." in md_tab1
    assert "Benchmarks manuais carregados: **0**" not in md_tab1

    # 2. Ramo INCOMPLETO por staleness com n_registros > 0
    db_stale = _create_temp_migrated_db(tmp_path, "ui_p1_stale.db")
    _populate_synthetic_mvp2_db(db_stale, all_complete=True)
    conn = sqlite3.connect(db_stale)
    try:
        stale_det = {
            "nome": "Fronteira Tecnológica (Capacidade & Custo de Inferência)",
            "kpis_obrigatorios": ["P1.1", "P1.2"],
            "kpis_encontrados": ["P1.1", "P1.2"],
            "n_registros": 5,
            "p1_1_subindo": True,
            "p1_2_caindo": True,
            "p1_2_defasagem_dias": 682,
            "motivo": "P1 INCOMPLETO: P1.2 obsoleto (defasagem 682 dias > limite 365 dias).",
            "inputs_faltantes": ["p1_benchmarks (atualizar P1.2: defasagem 682 dias > 365d)"],
        }
        conn.execute(
            """
            INSERT INTO pilares_semaforo (
                pilar_id, periodo_referencia, data_ref, estado, cobertura_ok, in_sample, detalhes_json
            ) VALUES ('P1', '2026Q3', '2026-12-20', 'INCOMPLETO', 0, 1, ?)
            """,
            (json.dumps(stale_det, ensure_ascii=False),),
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setenv("TERMINAL_DB_PATH", str(db_stale))
    at_stale = AppTest.from_file(str(STREAMLIT_APP_PATH), default_timeout=10).run()
    assert not at_stale.exception
    md_stale = "\n".join(m.value for m in at_stale.markdown)
    assert "Benchmarks manuais carregados: **5** (P1.1, P1.2)." in md_stale
    assert "Benchmarks manuais carregados: **0**" not in md_stale
