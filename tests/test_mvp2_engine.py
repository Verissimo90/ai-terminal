"""Testes 100% offline do Motor Determinístico MVP 2 (Bloco 3B) com bancos SQLite sintéticos."""

from __future__ import annotations

import json
import math
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from terminal.cli import build_parser
from terminal.db import init_db
from terminal.engine import ENGINE_IN_SAMPLE_CUTOFF, evaluate_mvp2_engine
from terminal.engine.falsifiability import evaluate_and_persist_falsifiability
from terminal.engine.signals import evaluate_and_persist_signals_and_pillars
from terminal.normalize.calendar import parse_quarter_str, quarter_end_date, shift_quarter


def _insert_edgar_q(
    conn: sqlite3.Connection,
    ticker: str,
    conceito: str,
    periodo: str,
    valor: float,
    *,
    filed_at: str | None = None,
    classe_dado: str = "A",
    derivado: int = 0,
) -> None:
    ano, tri = parse_quarter_str(periodo)
    q_end = quarter_end_date(ano, tri)
    filed = filed_at or (q_end + timedelta(days=30)).isoformat()
    cik_row = conn.execute("SELECT cik FROM cfg_ativos WHERE ticker = ?", (ticker,)).fetchone()
    cik = str(cik_row["cik"]) if (cik_row and cik_row["cik"]) else "0000000000"
    conn.execute(
        """
        INSERT INTO fatos_edgar (
            ticker, cik, conceito, frame_calendario, ano_calendario, trimestre_calendario,
            tipo_periodo, data_fim, valor, accession_number, filed_at,
            derivado, classe_dado, in_sample
        ) VALUES (?, ?, ?, ?, ?, ?, 'Q', ?, ?, ?, ?, ?, ?, 1)
        """,
        (
            ticker,
            cik,
            conceito,
            f"CY{periodo}",
            ano,
            tri,
            q_end.isoformat(),
            float(valor),
            f"acc-{ticker}-{conceito}-{periodo}",
            filed,
            derivado,
            "B" if derivado == 1 else classe_dado,
        ),
    )


def _insert_manual(
    conn: sqlite3.Connection,
    *,
    categoria: str,
    entidade: str,
    metrica: str,
    periodo: str,
    valor: float,
    moeda: str = "USD",
    valor_usd: float | None = None,
    classe_dado: str = "B",
    is_proxy: int = 0,
    data_publicacao: str = "2026-01-15",
) -> None:
    v_usd = valor if (valor_usd is None and moeda == "USD") else valor_usd
    conn.execute(
        """
        INSERT INTO inputs_manuais (
            categoria, entidade, metrica, periodo, valor, moeda, valor_usd,
            classe_dado, is_proxy, in_sample, fonte, data_publicacao, hash_origem
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'TESTE_SINTETICO', ?, ?)
        """,
        (
            categoria,
            entidade,
            metrica,
            periodo,
            float(valor),
            moeda,
            v_usd,
            classe_dado,
            is_proxy,
            data_publicacao,
            f"h-{categoria}-{entidade}-{metrica}-{periodo}-{valor}",
        ),
    )


def _seed_basket_daily(
    conn: sqlite3.Connection,
    cesta_codigo: str,
    dates: list[str],
    returns: list[float],
) -> None:
    idx = 100.0
    for i, dt in enumerate(dates):
        ret = None if i == 0 else returns[i]
        if ret is not None:
            idx = idx * (1.0 + ret)
        conn.execute(
            """
            INSERT OR REPLACE INTO cestas_indice_diario (
                cesta_codigo, data_pregao, metodo, retorno_diario, indice_base100,
                n_ativos_validos, n_ativos_esperados, cobertura_ok
            ) VALUES (?, ?, 'EW_DIARIO_V1', ?, ?, 4, 4, 1)
            """,
            (cesta_codigo, dt, ret, idx),
        )


def _business_days(start: date, count: int) -> list[str]:
    out: list[str] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


# =============================================================================
# Teste 1: Trava cobertura_ok (falta de dado nunca gera VERDE / DE_PE / DISPARADO)
# =============================================================================


def test_1_cobertura_ok_guard_never_produces_verde_on_missing_data(tmp_path: Path) -> None:
    conn = init_db(db_path=tmp_path / "cov_guard.db")
    try:
        # Popula apenas alguns fatos parciais de Big4 (sem Rec_nuvem, sem TSMC, sem P1, sem ARR ciber, sem IFR)
        quarters = [shift_quarter("2025Q4", -k) for k in range(7, -1, -1)]
        for q in quarters:
            for t in ("MSFT", "AMZN", "GOOGL", "META"):
                _insert_edgar_q(conn, t, "receita_total", q, 60e9)
                _insert_edgar_q(conn, t, "cfo", q, 25e9)
                _insert_edgar_q(conn, t, "capex_total", q, 12e9, derivado=1)
                _insert_edgar_q(conn, t, "emissao_divida", q, 0.0, derivado=1)
                _insert_edgar_q(conn, t, "amortizacao_divida", q, 1e9, derivado=1)
        conn.commit()

        rep = evaluate_mvp2_engine(conn, data_ref="2026-06-01", periodo_referencia="2025Q4")
        assert rep["status"] == "SUCESSO"

        # Nenhum pilar pode sair VERDE quando faltam dados obrigatórios
        for pid in ("P1", "P2", "P3", "P4", "P5", "P6"):
            p = rep["pilares"]["estados"][pid]
            assert p["estado"] == "INCOMPLETO", f"{pid} deveria ser INCOMPLETO, veio {p['estado']}"
            assert p["cobertura_ok"] == 0
            assert p["detalhes"]["inputs_faltantes"]

        # F1, F2, F4, F5 e TESE_GERAL são INCOMPLETO; F3 tem Big4 completo => NORMAL
        assert rep["falseabilidade"]["condicoes"]["F1"]["estado"] == "INCOMPLETO"
        assert rep["falseabilidade"]["condicoes"]["F2"]["estado"] == "INCOMPLETO"
        assert rep["falseabilidade"]["condicoes"]["F3"]["estado"] == "NORMAL"
        assert rep["falseabilidade"]["condicoes"]["F5"]["estado"] == "INCOMPLETO"
        assert rep["falseabilidade"]["veredito"]["estado"] == "INCOMPLETO"
        assert rep["falseabilidade"]["veredito"]["cobertura_ok"] == 0

        # S1..S5 todos INCOMPLETO (sem preços e sem histórico >= 11 tri para S1)
        for skey, sdata in rep["sinais"]["estados"].items():
            assert sdata["estado"] == "INCOMPLETO", f"{skey} deveria ser INCOMPLETO"
            assert sdata["cobertura_ok"] == 0

        # Trava CHECK a nível SQLite em pilares_semaforo bloqueia VERDE com cobertura_ok=0
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO pilares_semaforo (
                    pilar_id, periodo_referencia, data_ref, estado, cobertura_ok
                ) VALUES ('P1', '2025Q4', '2026-06-01', 'VERDE', 0)
                """
            )
    finally:
        conn.close()


# =============================================================================
# Teste 2: Transição NORMAL -> ALERTA (2 tri) -> ATIVADA (3 tri) em F1 e F3
# =============================================================================


def test_2_f1_and_f3_transitions_normal_alerta_ativada_and_veredito(tmp_path: Path) -> None:
    conn = init_db(db_path=tmp_path / "f1_f3.db")
    try:
        # 16 trimestres: 2022Q1 .. 2025Q4 (permite lag L=4 para E_4 e séries de CAPEX/CFO/Dívida)
        quarters = [shift_quarter("2022Q1", k) for k in range(16)]
        # Índices:
        # 0..11 = 2022Q1..2024Q4 (base crescente estável)
        # 12 = 2025Q1 (normal)
        # 13 = 2025Q2 (1º tri deteriorando -> NORMAL)
        # 14 = 2025Q3 (2º tri consecutivo -> ALERTA)
        # 15 = 2025Q4 (3º tri consecutivo -> ATIVADA)
        for idx, q in enumerate(quarters):
            # CAPEX cresce monotonicamente em todos os Big4 -> CAPEX_TTM_YoY > 0 sempre
            base_capex = 10e9 * (1.0 + 0.08 * idx)
            for t in ("AMZN", "MSFT", "GOOGL", "META"):
                # Para F3: a partir do idx 13 (2025Q2), AMZN e META passam CAPEX_TTM / CFO_TTM > 1.0
                if t in ("AMZN", "META") and idx >= 10:
                    # Ajusta CFO menor que CAPEX para TTM > 1.0 a partir de 2025Q2 (idx 13)
                    cfo_val = base_capex * (0.75 if idx >= 12 else 1.25)
                else:
                    cfo_val = base_capex * 1.6

                # P4.4 Big4: emissão líquida de dívida crescente a partir de idx 12
                if idx <= 11:
                    iss_val, rep_val = 2e9, 3e9  # líquido negativo
                elif idx == 12:
                    iss_val, rep_val = 4e9, 3e9  # TTM ainda negativo/pequeno
                elif idx == 13:
                    iss_val, rep_val = 12e9, 2e9  # TTM positivo e subindo
                elif idx == 14:
                    iss_val, rep_val = 18e9, 2e9  # TTM positivo e subindo mais
                else:
                    iss_val, rep_val = 26e9, 2e9  # TTM positivo e subindo mais ainda

                _insert_edgar_q(conn, t, "receita_total", q, 60e9 + idx * 1e9, filed_at="2026-02-01")
                _insert_edgar_q(conn, t, "capex_total", q, base_capex, filed_at="2026-02-01", derivado=1)
                _insert_edgar_q(conn, t, "cfo", q, cfo_val, filed_at="2026-02-01")
                _insert_edgar_q(conn, t, "emissao_divida", q, iss_val, filed_at="2026-02-01", derivado=1)
                _insert_edgar_q(conn, t, "amortizacao_divida", q, rep_val, filed_at="2026-02-01", derivado=1)

            # Receita de nuvem (AMZN, MSFT, GOOGL):
            # Até idx=12 (2025Q1), nuvem cresce exponencialmente mais rápido que CAPEX -> E_4 sobe (NORMAL).
            # Em idx=13 (2025Q2), idx=14 (2025Q3), idx=15 (2025Q4), AMZN e MSFT estagnam -> E_4 cai por 1, 2, 3 tri!
            # GOOGL mantém forte expansão (2 de 3 caindo já ativa F1!)
            for t in ("AMZN", "MSFT"):
                if idx <= 12:
                    cloud_q = 15e9 * (1.14 ** idx)
                elif idx == 13:
                    cloud_q = 15e9 * (1.14 ** 12) + 0.2e9
                elif idx == 14:
                    cloud_q = 15e9 * (1.14 ** 12) + 0.3e9
                else:
                    cloud_q = 15e9 * (1.14 ** 12) + 0.35e9
                _insert_manual(
                    conn,
                    categoria="RECEITA_NUVEM",
                    entidade=t,
                    metrica="RECEITA_NUVEM",
                    periodo=q,
                    valor=cloud_q,
                    classe_dado="B" if t == "AMZN" else "C",
                    is_proxy=0 if t == "AMZN" else 1,
                    data_publicacao="2026-02-01",
                )
            _insert_manual(
                conn,
                categoria="RECEITA_NUVEM",
                entidade="GOOGL",
                metrica="RECEITA_NUVEM",
                periodo=q,
                valor=10e9 * (1.12 ** idx),
                classe_dado="C",
                is_proxy=1,
                data_publicacao="2026-02-01",
            )
        conn.commit()

        # 2025Q2 (1º trimestre deteriorando) -> NORMAL
        r_q2 = evaluate_and_persist_falsifiability(conn, data_ref="2026-06-01", periodo_referencia="2025Q2")
        assert r_q2["condicoes"]["F1"]["estado"] == "NORMAL"
        assert r_q2["condicoes"]["F1"]["trimestres_consecutivos"] == 1
        assert r_q2["condicoes"]["F3"]["estado"] == "NORMAL"
        assert r_q2["condicoes"]["F3"]["trimestres_consecutivos"] == 1

        # 2025Q3 (2º trimestre consecutivo) -> ALERTA em F1 e F3
        r_q3 = evaluate_and_persist_falsifiability(conn, data_ref="2026-06-01", periodo_referencia="2025Q3")
        assert r_q3["condicoes"]["F1"]["estado"] == "ALERTA"
        assert r_q3["condicoes"]["F1"]["trimestres_consecutivos"] == 2
        assert r_q3["condicoes"]["F3"]["estado"] == "ALERTA"
        assert r_q3["condicoes"]["F3"]["trimestres_consecutivos"] == 2

        # 2025Q4 (3º trimestre consecutivo) -> ATIVADA em F1 e F3 => TESE_GERAL = FALHOU (>= 2 entre F1, F2, F3)
        r_q4 = evaluate_and_persist_falsifiability(conn, data_ref="2026-06-01", periodo_referencia="2025Q4")
        assert r_q4["condicoes"]["F1"]["estado"] == "ATIVADA"
        assert r_q4["condicoes"]["F1"]["trimestres_consecutivos"] == 3
        assert r_q4["condicoes"]["F3"]["estado"] == "ATIVADA"
        assert r_q4["condicoes"]["F3"]["trimestres_consecutivos"] == 3
        assert r_q4["veredito"]["estado"] == "FALHOU"
        assert r_q4["veredito"]["cobertura_ok"] == 1
    finally:
        conn.close()


# =============================================================================
# Teste 3: Regra de quórum de F2 quando AMZN RPO está ausente
# =============================================================================


def _seed_big4_capex_non_falling(conn: sqlite3.Connection, quarters: list[str]) -> None:
    for idx, q in enumerate(quarters):
        for t in ("MSFT", "AMZN", "GOOGL", "META"):
            _insert_edgar_q(conn, t, "receita_total", q, 50e9 + idx * 1e9, filed_at="2026-02-01")
            _insert_edgar_q(conn, t, "capex_total", q, 10e9 + idx * 1e9, filed_at="2026-02-01", derivado=1)
            _insert_edgar_q(conn, t, "cfo", q, 25e9, filed_at="2026-02-01")


def _seed_rpo_series_from_yoy(
    conn: sqlite3.Connection,
    ticker: str,
    quarters: list[str],
    yoy_by_last_quarters: dict[str, float],
) -> None:
    # Constrói valores trimestrais de RPO para que YoY(q) = RPO(q)/RPO(q-4) - 1 bata exatamente
    vals: dict[str, float] = {}
    for q in quarters:
        prev4 = shift_quarter(q, -4)
        if prev4 not in vals:
            vals[q] = 100e9
        else:
            y = yoy_by_last_quarters.get(q, 0.25)
            vals[q] = round(vals[prev4] * (1.0 + y), 2)
        _insert_edgar_q(conn, ticker, "rpo_total", q, vals[q], filed_at="2026-02-01")


def test_3_f2_quorum_rule_with_amzn_rpo_absent(tmp_path: Path) -> None:
    quarters = [shift_quarter("2024Q1", k) for k in range(8)]  # 2024Q1..2025Q4

    # Caso A: AMZN ausente, 2/3 desacelerando (MSFT, GOOGL) e 1/3 acelerando (ORCL) -> INCOMPLETO explicando AMZN
    conn_a = init_db(db_path=tmp_path / "f2_indet.db")
    try:
        _seed_big4_capex_non_falling(conn_a, quarters)
        _seed_rpo_series_from_yoy(conn_a, "MSFT", quarters, {"2025Q1": 0.30, "2025Q2": 0.28, "2025Q3": 0.25, "2025Q4": 0.20})
        _seed_rpo_series_from_yoy(conn_a, "GOOGL", quarters, {"2025Q1": 0.30, "2025Q2": 0.27, "2025Q3": 0.24, "2025Q4": 0.19})
        _seed_rpo_series_from_yoy(conn_a, "ORCL", quarters, {"2025Q1": 0.30, "2025Q2": 0.35, "2025Q3": 0.40, "2025Q4": 0.45})
        conn_a.commit()

        res_a = evaluate_and_persist_falsifiability(conn_a, data_ref="2026-06-01", periodo_referencia="2025Q4")
        f2_a = res_a["condicoes"]["F2"]
        assert f2_a["estado"] == "INCOMPLETO"
        assert f2_a["cobertura_ok"] == 0
        assert "AMZN" in f2_a["detalhes"]["motivo"]
    finally:
        conn_a.close()

    # Caso B: AMZN ausente, mas 3/3 presentes desacelerando por 3 tri -> fecha definitivamente ATIVADA (3/4 cravado!)
    conn_b = init_db(db_path=tmp_path / "f2_ativada.db")
    try:
        _seed_big4_capex_non_falling(conn_b, quarters)
        for t in ("MSFT", "GOOGL", "ORCL"):
            _seed_rpo_series_from_yoy(
                conn_b, t, quarters, {"2025Q1": 0.35, "2025Q2": 0.30, "2025Q3": 0.24, "2025Q4": 0.18}
            )
        conn_b.commit()

        res_b = evaluate_and_persist_falsifiability(conn_b, data_ref="2026-06-01", periodo_referencia="2025Q4")
        f2_b = res_b["condicoes"]["F2"]
        assert f2_b["estado"] == "ATIVADA"
        assert f2_b["cobertura_ok"] == 1
        assert f2_b["trimestres_consecutivos"] == 3
    finally:
        conn_b.close()

    # Caso C: AMZN ausente, mas 2/3 presentes acelerando -> impossível chegar a 3/4 -> fecha definitivamente NORMAL!
    conn_c = init_db(db_path=tmp_path / "f2_normal.db")
    try:
        _seed_big4_capex_non_falling(conn_c, quarters)
        _seed_rpo_series_from_yoy(conn_c, "MSFT", quarters, {"2025Q1": 0.25, "2025Q2": 0.28, "2025Q3": 0.30, "2025Q4": 0.33})
        _seed_rpo_series_from_yoy(conn_c, "GOOGL", quarters, {"2025Q1": 0.20, "2025Q2": 0.22, "2025Q3": 0.25, "2025Q4": 0.29})
        _seed_rpo_series_from_yoy(conn_c, "ORCL", quarters, {"2025Q1": 0.40, "2025Q2": 0.35, "2025Q3": 0.30, "2025Q4": 0.25})
        conn_c.commit()

        res_c = evaluate_and_persist_falsifiability(conn_c, data_ref="2026-06-01", periodo_referencia="2025Q4")
        f2_c = res_c["condicoes"]["F2"]
        assert f2_c["estado"] == "NORMAL"
        assert f2_c["cobertura_ok"] == 1
    finally:
        conn_c.close()


# =============================================================================
# Teste 4: Disparo de F4 (P3.2 a(t) < 0 + NOW e CRM desacelerando em 2 de 4 tri; P3.3 não trava)
# =============================================================================


def test_4_f4_triggers_in_2_of_4_quarters_and_p3_3_never_blocks(tmp_path: Path) -> None:
    conn = init_db(db_path=tmp_path / "f4.db")
    try:
        quarters = [shift_quarter("2024Q1", k) for k in range(8)]  # 2024Q1..2025Q4
        # Usage-based revenue YoY:
        # 2025Q1: +30%, 2025Q2: +24% (a < 0), 2025Q3: +26% (a > 0), 2025Q4: +20% (a < 0)
        yoy_usage = {"2025Q1": 0.30, "2025Q2": 0.24, "2025Q3": 0.26, "2025Q4": 0.20}
        for t in ("SNOW", "DDOG", "MDB", "NET"):
            vals: dict[str, float] = {}
            for q in quarters:
                p4 = shift_quarter(q, -4)
                vals[q] = 1e9 if p4 not in vals else round(vals[p4] * (1.0 + yoy_usage.get(q, 0.30)), 2)
                _insert_edgar_q(conn, t, "receita_total", q, vals[q], filed_at="2026-02-01")

        # NOW e CRM RPO desaceleram em 2025Q2 e 2025Q4 (2 de 4 trimestres na janela 2025Q1..2025Q4)
        for t in ("NOW", "CRM"):
            _seed_rpo_series_from_yoy(
                conn, t, quarters, {"2025Q1": 0.28, "2025Q2": 0.22, "2025Q3": 0.25, "2025Q4": 0.19}
            )
        conn.commit()

        # Sem nenhum registro em ARR_PRIVADO (P3.3 vazio), F4 ainda deve fechar ATIVADA!
        res = evaluate_and_persist_falsifiability(conn, data_ref="2026-06-01", periodo_referencia="2025Q4")
        f4 = res["condicoes"]["F4"]
        assert f4["estado"] == "ATIVADA"
        assert f4["cobertura_ok"] == 1
        assert f4["trimestres_consecutivos"] == 2
        assert f4["detalhes"]["p3_3_nunca_trava_f4"] is True
        assert f4["detalhes"]["contexto_p3_3_arr_privado"]["n_declaracoes"] == 0
    finally:
        conn.close()


# =============================================================================
# Teste 5: Braço parcial de F5 (DIO_TTM ativo + TSMC ausente = INCOMPLETO com detalhe explícito)
# =============================================================================


def test_5_f5_partial_dio_arm_incomplete_without_tsmc_then_activates_with_tsmc(tmp_path: Path) -> None:
    conn = init_db(db_path=tmp_path / "f5.db")
    try:
        quarters = [shift_quarter("2023Q1", k) for k in range(12)]  # 2023Q1..2025Q4 (TTM+YoY completos em 2025Q3/Q4)
        # NVDA, AMD, MU (3/4) com DIO_TTM YoY crescente em 2025Q3 e 2025Q4 (2 tri consecutivos)
        # AVGO estável/caindo
        for t in ("NVDA", "AMD", "MU", "AVGO"):
            for idx, q in enumerate(quarters):
                _insert_edgar_q(conn, t, "custo_mercadoria_vendida", q, 1000.0, filed_at="2026-02-01")
                if t == "AVGO":
                    inv = 800.0
                else:
                    # 2023Q1..2025Q2: 800; 2025Q3 (idx=10) e 2025Q4 (idx=11): 1000 (+25% YoY!)
                    inv = 1000.0 if idx >= 10 else 800.0
                _insert_edgar_q(conn, t, "estoques", q, inv, filed_at="2026-02-01")
        conn.commit()

        # Sem TSMC mensal: F5 DEVE ser INCOMPLETO, reportando braço DIO_TTM ATIVO explicitamente
        res1 = evaluate_and_persist_falsifiability(conn, data_ref="2026-06-01", periodo_referencia="2025Q4")
        f5_1 = res1["condicoes"]["F5"]
        assert f5_1["estado"] == "INCOMPLETO"
        assert f5_1["cobertura_ok"] == 0
        assert f5_1["detalhes"]["braco_dio_ttm"]["estado_braco"] == "ATIVO"
        assert f5_1["detalhes"]["braco_dio_ttm"]["ativo"] is True
        assert f5_1["detalhes"]["braco_dio_ttm"]["trimestres_consecutivos"] == 2
        assert f5_1["detalhes"]["braco_tsmc_mensal"]["estado_braco"] == "SEM_DADO"

        # Agora adiciona FX DEXTAUS + 15 meses de TSMC mensal com últimos 3 meses (2025-10..2025-12) YoY < 0 em USD
        months_2024 = [f"2024-{m:02d}" for m in range(10, 13)]
        months_2025 = [f"2025-{m:02d}" for m in range(10, 13)]
        for ym in months_2024:
            conn.execute(
                "INSERT INTO fx_series (serie_fred, moeda_origem, data_obs, taxa) VALUES ('DEXTAUS', 'TWD', ?, 30.0)",
                (f"{ym}-15",),
            )
            _insert_manual(
                conn,
                categoria="TSMC_RECEITA_MENSAL",
                entidade="TSM",
                metrica="RECEITA_MENSAL_TWD",
                periodo=ym,
                valor=300e9,  # 10B USD
                moeda="TWD",
                valor_usd=None,  # testa conversão PiT via NTD / DEXTAUS
                data_publicacao="2025-01-10",
            )
        for ym in months_2025:
            conn.execute(
                "INSERT INTO fx_series (serie_fred, moeda_origem, data_obs, taxa) VALUES ('DEXTAUS', 'TWD', ?, 32.0)",
                (f"{ym}-15",),
            )
            _insert_manual(
                conn,
                categoria="TSMC_RECEITA_MENSAL",
                entidade="TSM",
                metrica="RECEITA_MENSAL_TWD",
                periodo=ym,
                valor=288e9,  # 9B USD (-10% YoY!)
                moeda="TWD",
                valor_usd=None,
                data_publicacao="2026-01-10",
            )
        conn.commit()

        res2 = evaluate_and_persist_falsifiability(conn, data_ref="2026-06-01", periodo_referencia="2025Q4")
        f5_2 = res2["condicoes"]["F5"]
        assert f5_2["estado"] == "ATIVADA"
        assert f5_2["cobertura_ok"] == 1
        assert f5_2["detalhes"]["braco_tsmc_mensal"]["ativo"] is True
        assert f5_2["detalhes"]["braco_tsmc_mensal"]["meses_consecutivos_negativos"] == 3
    finally:
        conn.close()


# =============================================================================
# Teste 6: S4 via GrossProfit_TTM (1 família = ALERTA, 2 famílias persistentes = DISPARADO)
# =============================================================================


def test_6_s4_gross_profit_ttm_alerta_then_disparado(tmp_path: Path) -> None:
    conn = init_db(db_path=tmp_path / "s4.db")
    try:
        quarters = [shift_quarter("2024Q1", k) for k in range(8)]  # 2024Q1..2025Q4
        # Montante (NVDA): GrossProfit estável = 100 por tri; VST ignorado mesmo se inserido; HYPERSCALERS excluído
        for idx, q in enumerate(quarters):
            _insert_edgar_q(conn, "NVDA", "lucro_bruto", q, 100.0, filed_at="2026-02-01")
            _insert_edgar_q(conn, "MSFT", "lucro_bruto", q, 99999.0, filed_at="2026-02-01")  # excluído
            _insert_edgar_q(conn, "VST", "lucro_bruto", q, 50000.0, filed_at="2026-02-01")  # excluído

            # Jusante (NOW, CRM, SNOW, DDOG, MDB, NET): lucro_bruto cresce fortemente em 2025Q3 e 2025Q4
            gp_jus = 10.0 + (idx * 2.0 if idx >= 5 else 0.0)
            for t in ("NOW", "CRM", "SNOW", "DDOG", "MDB", "NET"):
                _insert_edgar_q(conn, t, "lucro_bruto", q, gp_jus, filed_at="2026-02-01")

        # Caso 1: P3.2 desacelera em 2025Q4 (a(t) < 0), Share_jusante sobe -> 1 família fundamental = ALERTA
        yoy_decel = {"2025Q1": 0.30, "2025Q2": 0.28, "2025Q3": 0.25, "2025Q4": 0.20}
        for t in ("SNOW", "DDOG", "MDB", "NET"):
            vals: dict[str, float] = {}
            for q in quarters:
                p4 = shift_quarter(q, -4)
                vals[q] = 100.0 if p4 not in vals else round(vals[p4] * (1.0 + yoy_decel.get(q, 0.30)), 4)
                _insert_edgar_q(conn, t, "receita_total", q, vals[q], filed_at="2026-02-01")

        # Camada A: SW_USAGE_BASED supera COMPUTE_FOUNDRY em 3M e 12M
        days = _business_days(date(2025, 1, 2), 340)
        _seed_basket_daily(conn, "SW_USAGE_BASED", days, [0.0020] * len(days))
        _seed_basket_daily(conn, "COMPUTE_FOUNDRY", days, [0.0005] * len(days))
        _seed_basket_daily(conn, "CTRL_SP500_EW", days, [0.0003] * len(days))
        conn.commit()

        data_ref_price = days[-1]
        res_alerta = evaluate_and_persist_signals_and_pillars(
            conn, data_ref=data_ref_price, periodo_referencia="2025Q4"
        )
        s4_1 = res_alerta["sinais"]["S4"]
        assert s4_1["estado"] == "ALERTA"
        assert s4_1["cobertura_ok"] == 1
        assert s4_1["evidencias"]["observacao_atual"]["camada_a_rotacao"]["candidato"] == "CANDIDATO_3M_12M"
        assert s4_1["evidencias"]["observacao_atual"]["familia_fundamental_1_share_jusante"]["ativa"] is True
        assert s4_1["evidencias"]["observacao_atual"]["familia_fundamental_2_p3_2"]["ativa"] is False
        # Verifica exclusão de VST e nota de estrangeiros ausentes
        assert "VST" in s4_1["evidencias"]["observacao_atual"]["familia_fundamental_1_share_jusante"]["excluidos_fixos"]
        assert set(s4_1["evidencias"]["observacao_atual"]["familia_fundamental_1_share_jusante"]["estrangeiros_ausentes"]) == {
            "TSM",
            "ASML",
            "ASX",
        }
    finally:
        conn.close()

    # Caso 2: 2 famílias fundamentais ativas (Share_jusante subindo E P3.2 acelerando) em 2025Q3 e 2025Q4 -> DISPARADO
    conn2 = init_db(db_path=tmp_path / "s4_disp.db")
    try:
        for idx, q in enumerate(quarters):
            _insert_edgar_q(conn2, "NVDA", "lucro_bruto", q, 100.0, filed_at="2026-02-01")
            gp_jus = 10.0 + (idx * 3.0 if idx >= 5 else 0.0)
            for t in ("NOW", "CRM", "SNOW", "DDOG", "MDB", "NET"):
                _insert_edgar_q(conn2, t, "lucro_bruto", q, gp_jus, filed_at="2026-02-01")

        # P3.2 acelera em 2025Q3 (+22% -> +28%) e 2025Q4 (+28% -> +36%)
        yoy_accel = {"2025Q1": 0.20, "2025Q2": 0.22, "2025Q3": 0.28, "2025Q4": 0.36}
        for t in ("SNOW", "DDOG", "MDB", "NET"):
            vals: dict[str, float] = {}
            for q in quarters:
                p4 = shift_quarter(q, -4)
                vals[q] = 100.0 if p4 not in vals else round(vals[p4] * (1.0 + yoy_accel.get(q, 0.20)), 4)
                _insert_edgar_q(conn2, t, "receita_total", q, vals[q], filed_at="2026-02-01")

        days = _business_days(date(2025, 1, 2), 340)
        _seed_basket_daily(conn2, "SW_USAGE_BASED", days, [0.0020] * len(days))
        _seed_basket_daily(conn2, "COMPUTE_FOUNDRY", days, [0.0005] * len(days))
        _seed_basket_daily(conn2, "CTRL_SP500_EW", days, [0.0003] * len(days))
        conn2.commit()

        res_disp = evaluate_and_persist_signals_and_pillars(
            conn2, data_ref=days[-1], periodo_referencia="2025Q4"
        )
        s4_2 = res_disp["sinais"]["S4"]
        assert s4_2["estado"] == "DISPARADO"
        assert s4_2["familias_convergentes"] == 3
        assert s4_2["persistencia_obs"] == 2
        assert s4_2["cobertura_ok"] == 1
    finally:
        conn2.close()


# =============================================================================
# Teste 7: S5 respeitando teto ALERTA com n e IC 95%
# =============================================================================


def test_7_s5_respects_alerta_ceiling_and_records_n_and_ci(tmp_path: Path) -> None:
    conn = init_db(db_path=tmp_path / "s5.db")
    try:
        # 350 pregões: primeiros 260 dias altamente correlacionados (+0.98) e spread ~0;
        # últimos 90 dias (cobre janela 1T atual e checkpoint -21 pregões) fortemente anticorrelação (-0.95) e spread enorme!
        days = _business_days(date(2025, 1, 2), 350)
        r_a: list[float] = []
        r_b: list[float] = []
        for i in range(350):
            wave = 0.015 * math.sin(i * 0.45) + 0.005 * math.cos(i * 0.2)
            if i < 260:
                r_a.append(wave + 0.0002)
                r_b.append(wave * 0.98 + 0.0002 + (0.0005 if i % 2 == 0 else -0.0005))
            else:
                r_a.append(wave + 0.012)
                r_b.append(-wave - 0.010)

        for pair in (("HYPERSCALERS", "SW_USAGE_BASED"), ("COMPUTE_FOUNDRY", "CTRL_SEMIS_EX_CESTA")):
            _seed_basket_daily(conn, pair[0], days, r_a)
            _seed_basket_daily(conn, pair[1], days, r_b)
        conn.commit()

        res = evaluate_and_persist_signals_and_pillars(conn, data_ref=days[-1], periodo_referencia="2025Q4")
        for key in ("S5-E", "S5-S"):
            s5 = res["sinais"][key]
            assert s5["estado"] == "ALERTA", f"{key} deveria bater no teto ALERTA, veio {s5['estado']}"
            assert s5["estado"] != "DISPARADO"
            assert s5["cobertura_ok"] == 1
            assert s5["n_amostra"] == 63
            assert s5["ic_inferior"] is not None and s5["ic_superior"] is not None
            assert s5["ic_inferior"] < s5["ic_superior"]
            ev = s5["evidencias"]
            assert ev["n"] == 63
            assert len(ev["ic_95"]) == 2
            assert ev["teto_estado"] == "ALERTA"
            assert ev["teto_estado_aplicado"] is True

        # Verifica no banco que nenhuma linha S5 foi gravada como DISPARADO e tem n/IC populados
        rows = conn.execute(
            "SELECT variante, estado, n_amostra, ic_inferior, ic_superior, evidencias_json "
            "FROM sinais_compostos_estado WHERE sinal_id = 'S5'"
        ).fetchall()
        assert len(rows) == 2
        for r in rows:
            assert r["estado"] == "ALERTA"
            assert r["n_amostra"] == 63
            assert r["ic_inferior"] < r["ic_superior"]
            parsed = json.loads(r["evidencias_json"])
            assert parsed["n"] == 63
    finally:
        conn.close()


# =============================================================================
# Teste 8: in_sample (<= 2026-12-19 vs > 2026-12-19), PiT cutoff, idempotência e CLI
# =============================================================================


def test_8_in_sample_flag_pit_cutoff_idempotency_and_cli_parser(tmp_path: Path) -> None:
    conn = init_db(db_path=tmp_path / "insample_idemp.db")
    try:
        quarters = [shift_quarter("2024Q1", k) for k in range(8)]
        for q in quarters:
            for t in ("MSFT", "AMZN", "GOOGL", "META"):
                _insert_edgar_q(conn, t, "receita_total", q, 50e9, filed_at="2026-02-01")
                _insert_edgar_q(conn, t, "cfo", q, 20e9, filed_at="2026-02-01")
                _insert_edgar_q(conn, t, "capex_total", q, 10e9, filed_at="2026-02-01", derivado=1)
                _insert_edgar_q(conn, t, "emissao_divida", q, 1e9, filed_at="2026-02-01", derivado=1)
                _insert_edgar_q(conn, t, "amortizacao_divida", q, 2e9, filed_at="2026-02-01", derivado=1)
        conn.commit()

        # 1. data_ref <= 2026-12-19 -> in_sample = 1
        rep_in_1 = evaluate_mvp2_engine(conn, data_ref=ENGINE_IN_SAMPLE_CUTOFF, periodo_referencia="2025Q4")
        assert rep_in_1["in_sample"] == 1
        assert rep_in_1["kpis"]["inseridos"] > 0
        assert rep_in_1["falseabilidade"]["inseridos"] == 6
        assert rep_in_1["sinais"]["inseridos"] == 6
        assert rep_in_1["pilares"]["inseridos"] == 6

        # 2. Idempotência total na reexecução com mesma data_ref
        rep_in_2 = evaluate_mvp2_engine(conn, data_ref=ENGINE_IN_SAMPLE_CUTOFF, periodo_referencia="2025Q4")
        assert rep_in_2["kpis"]["inseridos"] == 0
        assert rep_in_2["falseabilidade"]["inseridos"] == 0
        assert rep_in_2["sinais"]["inseridos"] == 0
        assert rep_in_2["pilares"]["inseridos"] == 0

        # Confirma in_sample = 1 persistido nas 4 tabelas
        for tbl in ("kpi_valores", "falseabilidade_estado", "sinais_compostos_estado", "pilares_semaforo"):
            vals = {r[0] for r in conn.execute(f"SELECT DISTINCT in_sample FROM {tbl}").fetchall()}
            assert vals == {1}, f"{tbl} deveria ter in_sample=1, encontrado {vals}"

        # 3. data_ref > 2026-12-19 -> in_sample = 0
        rep_out = evaluate_mvp2_engine(conn, data_ref="2026-12-20", periodo_referencia="2025Q4")
        assert rep_out["in_sample"] == 0
        for tbl in ("falseabilidade_estado", "sinais_compostos_estado", "pilares_semaforo"):
            row = conn.execute(
                f"SELECT DISTINCT in_sample FROM {tbl} WHERE data_ref = '2026-12-20'"
            ).fetchall()
            assert {r[0] for r in row} == {0}

        # 4. Corte PiT estrito: data_ref anterior a filed_at ('2026-02-01') não enxerga fatos futuros
        rep_early = evaluate_mvp2_engine(conn, data_ref="2026-01-15", periodo_referencia="2025Q4")
        assert rep_early["falseabilidade"]["condicoes"]["F3"]["estado"] == "INCOMPLETO"
    finally:
        conn.close()

    # 5. CLI parser suporta evaluate-mvp2 e update-mvp2
    parser = build_parser()
    args_eval = parser.parse_args(
        ["evaluate-mvp2", "--db", "data/ai_terminal.db", "--data-ref", "2026-12-19"]
    )
    assert args_eval.command == "evaluate-mvp2"
    assert args_eval.db == Path("data/ai_terminal.db")
    assert args_eval.data_ref == "2026-12-19"

    args_upd = parser.parse_args(
        ["update-mvp2", "--db", "data/ai_terminal.db", "--skip-prices", "--skip-edgar"]
    )
    assert args_upd.command == "update-mvp2"
    assert args_upd.skip_prices is True
    assert args_upd.skip_edgar is True


# =============================================================================
# Teste 9 (F-06 + UI-P1): Governança de P1.2 (staleness + S_ref) e n_registros
# =============================================================================


def test_9_p1_governance_staleness_sref_and_ui_n_registros(tmp_path: Path) -> None:
    conn = init_db(db_path=tmp_path / "p1_governance.db")
    try:
        # P1.1 (METR): última publicação 2026-04-07 -> 255 dias em 2026-12-18 (<= 365, fresco)
        _insert_manual(
            conn,
            categoria="P1_BENCHMARK",
            entidade="METR",
            metrica="P1.1",
            periodo="2026-02-05",
            valor=718.807,
            classe_dado="C",
            data_publicacao="2026-02-05",
        )
        _insert_manual(
            conn,
            categoria="P1_BENCHMARK",
            entidade="METR",
            metrica="P1.1",
            periodo="2026-04-07",
            valor=1044.78,
            classe_dado="C",
            data_publicacao="2026-04-07",
        )
        # P1.2 (Epoch AI): última publicação 2025-02-05 -> 682 dias em 2026-12-18 (> 365, obsoleto)
        _insert_manual(
            conn,
            categoria="P1_BENCHMARK",
            entidade="EPOCH_AI",
            metrica="P1.2",
            periodo="2024-12-26",
            valor=0.4775,
            classe_dado="C",
            data_publicacao="2024-12-26",
        )
        _insert_manual(
            conn,
            categoria="P1_BENCHMARK",
            entidade="EPOCH_AI",
            metrica="P1.2",
            periodo="2025-02-05",
            valor=0.175,
            classe_dado="C",
            data_publicacao="2025-02-05",
        )
        conn.commit()

        # 0. Verifica que config/limiares.yaml real já carrega S_ref fixado e trava de 365d,
        #    e que P1.2 obsoleto (>365d) bloqueia P1 mesmo com S_ref fixado.
        row_p12 = conn.execute("SELECT valor_json FROM cfg_limiares WHERE chave = 'kpi.P1.2'").fetchone()
        assert row_p12 is not None
        spec_p12_default = json.loads(row_p12["valor_json"])
        assert spec_p12_default.get("p1_2_max_staleness_dias") == 365
        assert spec_p12_default.get("s_ref_fixado_thesis_log") == "GPQA Diamond >= 56.0% (Epoch AI)"

        rep_stale_with_sref = evaluate_mvp2_engine(conn, data_ref="2026-12-18", periodo_referencia="2026Q3")
        p1_stale_with_sref = rep_stale_with_sref["pilares"]["estados"]["P1"]
        assert p1_stale_with_sref["estado"] == "INCOMPLETO"
        assert p1_stale_with_sref["cobertura_ok"] == 0
        assert p1_stale_with_sref["detalhes"]["n_registros"] == 4
        assert p1_stale_with_sref["detalhes"]["p1_2_defasagem_dias"] == 681
        assert "681" in p1_stale_with_sref["detalhes"]["motivo"]

        # 1. Override em memória para s_ref_fixado_thesis_log=null: testa bloqueio conjunto (staleness + S_ref)
        spec_p12_null = dict(spec_p12_default)
        spec_p12_null["s_ref_fixado_thesis_log"] = None
        conn.execute(
            "UPDATE cfg_limiares SET valor_json = ? WHERE chave = 'kpi.P1.2'",
            (json.dumps(spec_p12_null, sort_keys=True, ensure_ascii=False),),
        )
        conn.commit()

        rep_stale = evaluate_mvp2_engine(conn, data_ref="2026-12-18", periodo_referencia="2026Q3")
        p1_stale = rep_stale["pilares"]["estados"]["P1"]
        assert p1_stale["estado"] == "INCOMPLETO"
        assert p1_stale["cobertura_ok"] == 0
        assert p1_stale["detalhes"]["n_registros"] == 4
        assert p1_stale["detalhes"]["kpis_encontrados"] == ["P1.1", "P1.2"]
        assert p1_stale["detalhes"]["p1_1_defasagem_dias"] == 255
        assert p1_stale["detalhes"]["p1_2_defasagem_dias"] == 681
        assert "681" in p1_stale["detalhes"]["motivo"]
        assert "S_ref" in p1_stale["detalhes"]["motivo"]

        rep_stale_19 = evaluate_mvp2_engine(conn, data_ref="2026-12-19", periodo_referencia="2026Q3")
        p1_stale_19 = rep_stale_19["pilares"]["estados"]["P1"]
        assert p1_stale_19["estado"] == "INCOMPLETO"
        assert p1_stale_19["cobertura_ok"] == 0
        assert p1_stale_19["detalhes"]["p1_2_defasagem_dias"] == 682
        assert "682" in p1_stale_19["detalhes"]["motivo"]

        # 2. Adiciona P1.2 fresco (2026-06-01 -> 200 dias <= 365), mas S_ref ainda null -> continua INCOMPLETO
        _insert_manual(
            conn,
            categoria="P1_BENCHMARK",
            entidade="EPOCH_AI",
            metrica="P1.2",
            periodo="2026-06-01",
            valor=0.09,
            classe_dado="C",
            data_publicacao="2026-06-01",
        )
        conn.commit()
        rep_no_sref = evaluate_mvp2_engine(conn, data_ref="2026-12-18", periodo_referencia="2026Q3")
        p1_no_sref = rep_no_sref["pilares"]["estados"]["P1"]
        assert p1_no_sref["estado"] == "INCOMPLETO"
        assert p1_no_sref["cobertura_ok"] == 0
        assert p1_no_sref["detalhes"]["n_registros"] == 5
        assert "S_ref" in p1_no_sref["detalhes"]["motivo"]

        # 3. Restaura S_ref em cfg_limiares -> P1.1 (255d) + P1.2 (200d) + S_ref fixado -> P1 VERDE com n_registros > 0
        conn.execute(
            "UPDATE cfg_limiares SET valor_json = ? WHERE chave = 'kpi.P1.2'",
            (json.dumps(spec_p12_default, sort_keys=True, ensure_ascii=False),),
        )
        conn.commit()

        rep_ok = evaluate_mvp2_engine(conn, data_ref="2026-12-18", periodo_referencia="2026Q3")
        p1_ok = rep_ok["pilares"]["estados"]["P1"]
        assert p1_ok["estado"] == "VERDE"
        assert p1_ok["cobertura_ok"] == 1
        assert p1_ok["detalhes"]["n_registros"] == 5
        assert p1_ok["detalhes"]["kpis_encontrados"] == ["P1.1", "P1.2"]
        assert p1_ok["detalhes"]["p1_1_defasagem_dias"] == 255
        assert p1_ok["detalhes"]["p1_2_defasagem_dias"] == 200
        assert p1_ok["detalhes"]["s_ref_fixado_thesis_log"] == "GPQA Diamond >= 56.0% (Epoch AI)"
    finally:
        conn.close()
