"""Testes 100% offline do Bloco 2A (Camada A — Preços, Validação Cruzada e Cestas)."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from terminal.db import init_db, start_ingestion_run
from terminal.ingest.prices import (
    FallbackKeyMissingError,
    StooqFetchError,
    StooqRateLimitError,
    TiingoFetchError,
    check_price_gaps,
    cross_validate_stooq,
    ingest_prices,
    insert_daily_prices,
)
from terminal.normalize.baskets import (
    CTRL_SEMIS_EX_CESTA,
    CTRL_SP500_EW,
    calculate_and_persist_baskets,
    compute_ew_daily_index,
    query_relative_strength,
)


def _make_ohlcv_df(
    dates: list[str],
    closes: list[float],
    adj_closes: list[float] | None = None,
    *,
    multiindex_symbol: str | None = None,
) -> pd.DataFrame:
    adj = adj_closes if adj_closes is not None else closes
    df = pd.DataFrame(
        {
            "Open": closes,
            "High": [c * 1.01 for c in closes],
            "Low": [c * 0.99 for c in closes],
            "Close": closes,
            "Adj Close": adj,
            "Volume": [1_000_000.0] * len(dates),
        },
        index=pd.to_datetime(dates),
    )
    df.index.name = "Date"
    if multiindex_symbol is not None:
        df.columns = pd.MultiIndex.from_tuples([(col, multiindex_symbol) for col in df.columns], names=["Price", "Ticker"])
    return df


def test_close_bruto_fator_ajuste_separation_and_idempotency(tmp_path: Path) -> None:
    conn = init_db(db_path=tmp_path / "prices_idemp.db")
    try:
        dates = ["2026-01-02", "2026-01-05", "2026-01-06"]
        # Simula MultiIndex igual ao yfinance 1.x e dividendo/split (Adj Close != Close)
        msft_df_v1 = _make_ohlcv_df(
            dates,
            closes=[400.0, 404.0, 204.0],  # ex.: split 2:1 no dia 3
            adj_closes=[200.0, 202.0, 204.0],  # fator_ajuste = 0.5, 0.5, 1.0
            multiindex_symbol="MSFT",
        )

        def fetcher_v1(symbol: str, start: str, end: str) -> pd.DataFrame:
            assert symbol == "MSFT"
            return msft_df_v1

        rep1 = ingest_prices(
            conn,
            start_date="2026-01-01",
            end_date="2026-01-10",
            tickers=["MSFT"],
            include_benchmarks=False,
            run_stooq_validation=False,
            yfinance_fetcher=fetcher_v1,
        )
        assert rep1["status"] == "SUCESSO"
        assert rep1["registros_inseridos"] == 3
        assert rep1["registros_ignorados"] == 0

        # Segunda execução idêntica: 100% idempotente
        rep2 = ingest_prices(
            conn,
            start_date="2026-01-01",
            end_date="2026-01-10",
            tickers=["MSFT"],
            include_benchmarks=False,
            run_stooq_validation=False,
            yfinance_fetcher=fetcher_v1,
        )
        assert rep2["status"] == "SUCESSO"
        assert rep2["registros_inseridos"] == 0
        assert rep2["registros_ignorados"] == 3

        # Valida separação close_bruto vs fator_ajuste e close_ajustado na view
        rows = conn.execute(
            """
            SELECT data_pregao, close_bruto, fator_ajuste, close_ajustado
            FROM vw_precos_diarios_atuais
            WHERE ticker = 'MSFT'
            ORDER BY data_pregao ASC
            """
        ).fetchall()
        assert len(rows) == 3
        assert rows[0]["close_bruto"] == pytest.approx(400.0)
        assert rows[0]["fator_ajuste"] == pytest.approx(0.5)
        assert rows[0]["close_ajustado"] == pytest.approx(200.0)
        assert rows[2]["close_bruto"] == pytest.approx(204.0)
        assert rows[2]["fator_ajuste"] == pytest.approx(1.0)
        assert rows[2]["close_ajustado"] == pytest.approx(204.0)

        # Verifica registro das duas execuções em ingestao_runs
        runs = conn.execute("SELECT status, registros_inseridos, registros_ignorados FROM ingestao_runs ORDER BY run_id").fetchall()
        assert len(runs) == 2
        assert (runs[0]["status"], runs[0]["registros_inseridos"], runs[0]["registros_ignorados"]) == ("SUCESSO", 3, 0)
        assert (runs[1]["status"], runs[1]["registros_inseridos"], runs[1]["registros_ignorados"]) == ("SUCESSO", 0, 3)
    finally:
        conn.close()


def test_ew_diario_v1_math_and_ipo_entry_crwv(tmp_path: Path) -> None:
    conn = init_db(db_path=tmp_path / "baskets_ipo.db")
    try:
        # 5 pregões: ORCL negocia em todos; CRWV faz IPO no 3º pregão (2026-01-06)
        dates_all = ["2026-01-02", "2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08"]
        # ORCL retornos: d1=+10%, d2=+10%, d3=+10%, d4=-10%
        orcl_closes = [100.0, 110.0, 121.0, 133.1, 119.79]
        # CRWV IPO em d2 (2026-01-06): d2=50.0 (primeiro dado), d3=60.0 (+20%), d4=54.0 (-10%)
        crwv_dates = ["2026-01-06", "2026-01-07", "2026-01-08"]
        crwv_closes = [50.0, 60.0, 54.0]

        def fetcher(symbol: str, start: str, end: str) -> pd.DataFrame:
            if symbol == "ORCL":
                return _make_ohlcv_df(dates_all, orcl_closes)
            if symbol == "CRWV":
                return _make_ohlcv_df(crwv_dates, crwv_closes)
            if symbol == "RSP":
                return _make_ohlcv_df(dates_all, [100.0, 101.0, 102.01, 103.0301, 104.060401])
            raise ValueError(f"Símbolo não esperado: {symbol}")

        rep = ingest_prices(
            conn,
            start_date="2026-01-01",
            end_date="2026-01-10",
            tickers=["ORCL", "CRWV", "RSP"],
            include_benchmarks=False,
            run_stooq_validation=False,
            yfinance_fetcher=fetcher,
        )
        assert rep["status"] == "SUCESSO"
        # CRWV pré-IPO NÃO pode gerar violação de gap
        assert rep["gaps"]["total_violacoes"] == 0

        res = calculate_and_persist_baskets(conn)
        assert res["registros_persistidos"] > 0

        rows = conn.execute(
            """
            SELECT data_pregao, retorno_diario, indice_base100, n_ativos_validos, n_ativos_esperados, cobertura_ok
            FROM cestas_indice_diario
            WHERE cesta_codigo = 'ESTENDIDA_CREDITO' AND metodo = 'EW_DIARIO_V1'
            ORDER BY data_pregao ASC
            """
        ).fetchall()
        assert len(rows) == 5

        # Dia 0: base 100, apenas ORCL com dado
        assert rows[0]["data_pregao"] == "2026-01-02"
        assert rows[0]["retorno_diario"] is None
        assert rows[0]["indice_base100"] == pytest.approx(100.0)
        assert rows[0]["n_ativos_validos"] == 1
        assert rows[0]["n_ativos_esperados"] == 2
        assert rows[0]["cobertura_ok"] == 0

        # Dia 1: retorno = +10% (ORCL apenas) -> 110.0
        assert rows[1]["retorno_diario"] == pytest.approx(0.10)
        assert rows[1]["indice_base100"] == pytest.approx(110.0)
        assert rows[1]["n_ativos_validos"] == 1
        assert rows[1]["cobertura_ok"] == 0

        # Dia 2 (IPO da CRWV): CRWV não dilui com 0%; retorno = +10% (ORCL) -> 121.0
        assert rows[2]["data_pregao"] == "2026-01-06"
        assert rows[2]["retorno_diario"] == pytest.approx(0.10)
        assert rows[2]["indice_base100"] == pytest.approx(121.0)
        assert rows[2]["n_ativos_validos"] == 1
        assert rows[2]["cobertura_ok"] == 0

        # Dia 3: primeiro retorno da CRWV (+20%) + ORCL (+10%) -> média = +15% -> 121 * 1.15 = 139.15
        assert rows[3]["data_pregao"] == "2026-01-07"
        assert rows[3]["retorno_diario"] == pytest.approx(0.15)
        assert rows[3]["indice_base100"] == pytest.approx(139.15)
        assert rows[3]["n_ativos_validos"] == 2
        assert rows[3]["cobertura_ok"] == 1

        # Dia 4: ORCL (-10%) + CRWV (-10%) -> média = -10% -> 139.15 * 0.90 = 125.235
        assert rows[4]["data_pregao"] == "2026-01-08"
        assert rows[4]["retorno_diario"] == pytest.approx(-0.10)
        assert rows[4]["indice_base100"] == pytest.approx(125.235)
        assert rows[4]["n_ativos_validos"] == 2
        assert rows[4]["cobertura_ok"] == 1

        # Reexecutar cálculo de cestas é idempotente
        res_again = calculate_and_persist_baskets(conn)
        assert res_again["registros_persistidos"] == res["registros_persistidos"]
    finally:
        conn.close()


def test_gap_rules_1_business_day_vs_3_business_days_otc(tmp_path: Path) -> None:
    conn = init_db(db_path=tmp_path / "gaps.db")
    try:
        run_id = start_ingestion_run(conn, fonte="TESTE_GAPS", tipo_execucao="TESTE")
        # 10 dias úteis consecutivos (Seg 2026-01-05 a Sex 2026-01-16)
        cal = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2026-01-05", periods=10)]

        # MSFT (gap_max = 1): falta apenas 1 dia útil (cal[2]) -> OK
        msft_dates = [d for i, d in enumerate(cal) if i != 2]
        # NVDA (gap_max = 1): faltam 2 dias úteis consecutivos (cal[2], cal[3]) -> VIOLAÇÃO
        nvda_dates = [d for i, d in enumerate(cal) if i not in (2, 3)]
        # ABB (OTC ROBOTICA, gap_max = 3): faltam 3 dias úteis consecutivos (cal[2..4]) -> OK
        abb_dates = [d for i, d in enumerate(cal) if i not in (2, 3, 4)]
        # FANUY (OTC ROBOTICA, gap_max = 3): faltam 4 dias úteis consecutivos (cal[2..5]) -> VIOLAÇÃO
        fanuy_dates = [d for i, d in enumerate(cal) if i not in (2, 3, 4, 5)]

        for ticker, dlist in (
            ("MSFT", msft_dates),
            ("NVDA", nvda_dates),
            ("ABB", abb_dates),
            ("FANUY", fanuy_dates),
        ):
            norm_df = pd.DataFrame(
                {
                    "data_pregao": dlist,
                    "open_bruto": [100.0] * len(dlist),
                    "high_bruto": [101.0] * len(dlist),
                    "low_bruto": [99.0] * len(dlist),
                    "close_bruto": [100.0] * len(dlist),
                    "fator_ajuste": [1.0] * len(dlist),
                    "volume": [1000.0] * len(dlist),
                }
            )
            insert_daily_prices(conn, ticker=ticker, norm_df=norm_df, run_id=run_id)

        report = check_price_gaps(
            conn,
            run_id=run_id,
            reference_dates=cal,
            tickers=["MSFT", "NVDA", "ABB", "FANUY"],
        )

        assert report["por_ticker"]["MSFT"]["max_gap_observado"] == 1
        assert report["por_ticker"]["MSFT"]["violacoes"] == []

        assert report["por_ticker"]["NVDA"]["max_gap_observado"] == 2
        assert len(report["por_ticker"]["NVDA"]["violacoes"]) == 1

        assert report["por_ticker"]["ABB"]["max_gap_observado"] == 3
        assert report["por_ticker"]["ABB"]["violacoes"] == []

        assert report["por_ticker"]["FANUY"]["max_gap_observado"] == 4
        assert len(report["por_ticker"]["FANUY"]["violacoes"]) == 1

        assert report["total_violacoes"] == 2

        log_rows = conn.execute(
            """
            SELECT chave_entidade, severidade, regra, detalhes
            FROM qualidade_dados_log
            WHERE regra = 'GAP_MAX_DIAS_UTEIS'
            ORDER BY chave_entidade ASC
            """
        ).fetchall()
        assert {r["chave_entidade"] for r in log_rows} == {"FANUY", "NVDA"}
        assert all(r["severidade"] == "ALERTA" for r in log_rows)
    finally:
        conn.close()


def test_abb_symbol_validation_fallback_from_delisted_nyse_to_abbny(tmp_path: Path) -> None:
    conn = init_db(db_path=tmp_path / "abb_fallback.db")
    try:
        # Força cenário onde cfg_ativos ainda aponta para 'ABB' (delistada na NYSE em 2023)
        conn.execute(
            """
            UPDATE cfg_ativos
            SET ticker_fonte_preco = 'ABB',
                flags_json = '{"ticker_fonte_preco_alternativos": ["ABBNY", "ABBN.SW"]}'
            WHERE ticker = 'ABB'
            """
        )
        conn.commit()

        recent_dates = ["2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17"]

        def fetcher(symbol: str, start: str, end: str) -> pd.DataFrame:
            if symbol == "ABB":
                # Simula histórico antigo de ação delistada em 2023
                return _make_ohlcv_df(["2023-05-19", "2023-05-22"], [36.0, 36.2])
            if symbol == "ABBNY":
                return _make_ohlcv_df(recent_dates, [58.0, 58.5, 59.0, 59.2])
            return pd.DataFrame()

        rep = ingest_prices(
            conn,
            start_date="2025-08-01",
            end_date="2026-12-18",
            tickers=["ABB"],
            include_benchmarks=False,
            run_stooq_validation=False,
            yfinance_fetcher=fetcher,
        )

        assert rep["status"] == "SUCESSO"
        assert rep["ativos_ok"] == 1
        assert rep["validacoes_simbolo"]["ABB"]["simbolo_validado"] == "ABBNY"
        assert rep["validacoes_simbolo"]["ABB"]["fallback_ativado"] is True

        # Preços gravados sob ticker canônico 'ABB' e cfg_ativos atualizado para 'ABBNY'
        n_rows = conn.execute("SELECT COUNT(*) FROM precos_diarios WHERE ticker = 'ABB'").fetchone()[0]
        assert n_rows == 4
        updated_sym = conn.execute("SELECT ticker_fonte_preco FROM cfg_ativos WHERE ticker = 'ABB'").fetchone()[0]
        assert updated_sym == "ABBNY"

        # Log de qualidade registrado
        q_row = conn.execute(
            """
            SELECT severidade, regra, detalhes
            FROM qualidade_dados_log
            WHERE chave_entidade = 'ABB' AND regra = 'VALIDACAO_SIMBOLO_PRECO'
            ORDER BY id DESC LIMIT 1
            """
        ).fetchone()
        assert q_row is not None
        assert q_row["severidade"] == "ALERTA"
        detalhes = json.loads(q_row["detalhes"])
        assert detalhes["simbolo_validado"] == "ABBNY"
        assert detalhes["fallback_ativado"] is True
    finally:
        conn.close()


def test_stooq_cross_validation_records_results_and_tolerates_rate_limit(tmp_path: Path) -> None:
    conn = init_db(db_path=tmp_path / "stooq.db")
    try:
        dates = ["2026-12-11", "2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17"]

        def yf_fetcher(symbol: str, start: str, end: str) -> pd.DataFrame:
            return _make_ohlcv_df(dates, [100.0, 101.0, 102.0, 103.0, 104.0])

        def stooq_ok_fetcher(stooq_sym: str, start: str, end: str, timeout: float) -> pd.DataFrame:
            # Pequeno desvio de 0.1% no último dia
            return pd.DataFrame(
                {
                    "Date": dates,
                    "Open": [100.0, 101.0, 102.0, 103.0, 104.0],
                    "High": [100.5, 101.5, 102.5, 103.5, 104.5],
                    "Low": [99.5, 100.5, 101.5, 102.5, 103.5],
                    "Close": [100.0, 101.0, 102.0, 103.0, 104.104],
                    "Volume": [1000] * 5,
                }
            )

        rep = ingest_prices(
            conn,
            start_date="2026-12-01",
            end_date="2026-12-18",
            tickers=["MSFT"],
            include_benchmarks=False,
            run_stooq_validation=True,
            stooq_tickers=["MSFT"],
            yfinance_fetcher=yf_fetcher,
            stooq_fetcher=stooq_ok_fetcher,
        )
        assert rep["status"] == "SUCESSO"
        assert rep["stooq"]["pares_gravados"] == 5
        assert rep["stooq"]["pendente_calibracao"] == 5

        val_rows = conn.execute(
            "SELECT data_pregao, desvio_pct, status FROM precos_validacao_cruzada WHERE ticker = 'MSFT' ORDER BY data_pregao"
        ).fetchall()
        assert len(val_rows) == 5
        assert all(r["status"] == "PENDENTE_CALIBRACAO" for r in val_rows)
        assert val_rows[-1]["desvio_pct"] == pytest.approx(abs(104.0 - 104.104) / 104.104 * 100.0, rel=1e-4)

        # Agora simula rate limit e timeout no Stooq: não pode derrubar a ingestão principal
        def stooq_rate_limit(stooq_sym: str, start: str, end: str, timeout: float) -> pd.DataFrame:
            raise StooqRateLimitError("Exceeded the daily hits limit")

        rep_rl = ingest_prices(
            conn,
            start_date="2026-12-01",
            end_date="2026-12-18",
            tickers=["MSFT"],
            include_benchmarks=False,
            run_stooq_validation=True,
            stooq_tickers=["MSFT"],
            yfinance_fetcher=yf_fetcher,
            stooq_fetcher=stooq_rate_limit,
        )
        assert rep_rl["status"] == "SUCESSO"
        assert rep_rl["stooq"]["rate_limited"] is True
        assert rep_rl["stooq"]["status_resumo"] == "INDISPONIVEL_RATE_LIMIT"

        # Simula timeout direto em cross_validate_stooq
        def stooq_timeout(stooq_sym: str, start: str, end: str, timeout: float) -> pd.DataFrame:
            raise StooqFetchError("Timeout simulado")

        res_to = cross_validate_stooq(
            conn,
            run_id=rep_rl["run_id"],
            start_date="2026-12-01",
            end_date="2026-12-18",
            tickers=["MSFT"],
            stooq_fetcher=stooq_timeout,
        )
        assert res_to["falhas_coleta"] == 1
        assert res_to["status_resumo"] == "INDISPONIVEL_COM_AVISO"
    finally:
        conn.close()


def test_relative_strength_windows_1m_3m_12m_against_both_controls(tmp_path: Path) -> None:
    conn = init_db(db_path=tmp_path / "rs_windows.db")
    try:
        # 16 meses de pregões sintéticos (2025-08-01 a 2026-12-18)
        b_dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-08-01", "2026-12-18")]
        n = len(b_dates)

        # Taxas diárias determinísticas por cesta para checagem analítica exata
        daily_rate_by_cesta = {
            "COMPUTE_FOUNDRY": 0.0020,  # forte outperformance
            "CTRL_SP500_EW": 0.0005,    # controle 1 (RSP)
            "CTRL_SEMIS_EX_CESTA": 0.0010,  # controle 2 (7 semis)
            "ROBOTICA": 0.0002,         # underperformance vs ambos controles
        }
        cesta_by_ticker = {
            str(r["ticker"]): str(r["cesta_codigo"])
            for r in conn.execute("SELECT ticker, cesta_codigo FROM cfg_ativos").fetchall()
        }
        ticker_by_price_sym = {
            str(r["ticker_fonte_preco"]): str(r["ticker"])
            for r in conn.execute("SELECT ticker, ticker_fonte_preco FROM cfg_ativos").fetchall()
        }

        def make_series(rate: float, offset: int = 0) -> list[float]:
            return [100.0 * ((1.0 + rate) ** i) for i in range(n - offset)]

        def fetcher(symbol: str, start: str, end: str) -> pd.DataFrame:
            if symbol == "ABB":
                return pd.DataFrame()  # força validação em ABBNY
            if symbol in ("^GSPC", "^NDX"):
                return _make_ohlcv_df(b_dates, make_series(0.0006))
            canonical = ticker_by_price_sym.get(symbol, symbol)
            cesta = cesta_by_ticker.get(canonical, "")
            rate = daily_rate_by_cesta.get(cesta, 0.0008)
            if canonical == "CRWV":
                # CRWV entra no meio da série (após 60 pregões)
                return _make_ohlcv_df(b_dates[60:], make_series(rate, offset=60))
            return _make_ohlcv_df(b_dates, make_series(rate))

        rep = ingest_prices(
            conn,
            start_date="2025-08-01",
            end_date="2026-12-18",
            include_benchmarks=True,
            run_stooq_validation=False,
            yfinance_fetcher=fetcher,
        )
        assert rep["status"] == "SUCESSO"
        assert rep["ativos_ok"] == 40
        assert rep["benchmarks_ok"] == 2
        assert rep["gaps"]["total_violacoes"] == 0

        b_rep = calculate_and_persist_baskets(conn)
        assert b_rep["total_cestas"] == 12

        rs_list = query_relative_strength(conn, as_of_date="2026-12-18")
        assert len(rs_list) == 12
        by_code = {r["cesta_codigo"]: r for r in rs_list}

        # Controles contra si mesmos têm rs_ratio = 1.0 e excesso = 0.0 em 1M, 3M e 12M
        for w in ("1m", "3m", "12m"):
            assert by_code[CTRL_SP500_EW][f"rs_vs_ctrl_sp500_ew_{w}"] == pytest.approx(1.0)
            assert by_code[CTRL_SP500_EW][f"spread_vs_ctrl_sp500_ew_{w}"] == pytest.approx(0.0)
            assert by_code[CTRL_SEMIS_EX_CESTA][f"rs_vs_ctrl_semis_{w}"] == pytest.approx(1.0)
            assert by_code[CTRL_SEMIS_EX_CESTA][f"spread_vs_ctrl_semis_{w}"] == pytest.approx(0.0)

        # COMPUTE_FOUNDRY (0.20%/dia) supera ambos os controles nas 3 janelas
        cf = by_code["COMPUTE_FOUNDRY"]
        for w in ("1m", "3m", "12m"):
            assert cf[f"rs_vs_ctrl_sp500_ew_{w}"] > 1.0
            assert cf[f"spread_vs_ctrl_sp500_ew_{w}"] > 0.0
            assert cf[f"rs_vs_ctrl_semis_{w}"] > 1.0
            assert cf[f"spread_vs_ctrl_semis_{w}"] > 0.0

        # ROBOTICA (0.02%/dia) fica abaixo de ambos os controles nas 3 janelas
        rob = by_code["ROBOTICA"]
        for w in ("1m", "3m", "12m"):
            assert rob[f"rs_vs_ctrl_sp500_ew_{w}"] < 1.0
            assert rob[f"spread_vs_ctrl_sp500_ew_{w}"] < 0.0
            assert rob[f"rs_vs_ctrl_semis_{w}"] < 1.0
            assert rob[f"spread_vs_ctrl_semis_{w}"] < 0.0

        # Valida consistência exata da fórmula RS = (1 + r_cesta) / (1 + r_ctrl) na janela 12M
        j12 = cf["janelas"]["12M"]["vs_ctrl_sp500_ew"]
        assert j12 is not None
        expected_ratio = (1.0 + j12["retorno_cesta"]) / (1.0 + j12["retorno_controle"])
        assert j12["rs_ratio"] == pytest.approx(expected_ratio, rel=1e-5)
    finally:
        conn.close()


def test_relative_strength_aligns_end_date_when_basket_is_one_day_ahead_of_control(tmp_path: Path) -> None:
    conn = init_db(db_path=tmp_path / "rs_align.db")
    try:
        # 14 meses de pregões; ABBNY tem 1 pregão extra no final (ex.: fechamento OTC antecipado)
        b_dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-10-01", "2026-12-18")]
        extra_day = ["2026-12-21"]

        def fetcher(symbol: str, start: str, end: str) -> pd.DataFrame:
            if symbol == "ABB":
                return pd.DataFrame()
            if symbol == "ABBNY":
                all_d = b_dates + extra_day
                return _make_ohlcv_df(all_d, [100.0 * (1.001**i) for i in range(len(all_d))])
            return _make_ohlcv_df(b_dates, [100.0 * (1.0005**i) for i in range(len(b_dates))])

        rep = ingest_prices(
            conn,
            start_date="2025-10-01",
            end_date="2026-12-21",
            tickers=["ROK", "ABB", "FANUY", "RSP", "TXN"],
            include_benchmarks=False,
            run_stooq_validation=False,
            yfinance_fetcher=fetcher,
        )
        assert rep["status"] == "SUCESSO"
        calculate_and_persist_baskets(conn)

        rs = {r["cesta_codigo"]: r for r in query_relative_strength(conn)}
        rob = rs["ROBOTICA"]
        assert rob["data_ref"] == "2026-12-21"
        for w in ("1m", "3m", "12m"):
            assert rob[f"rs_vs_ctrl_sp500_ew_{w}"] is not None
            assert rob[f"rs_vs_ctrl_semis_{w}"] is not None
        assert rob["janelas"]["12M"]["vs_ctrl_sp500_ew"]["data_fim"] == "2026-12-18"
    finally:
        conn.close()


def test_compute_ew_daily_index_handles_empty_input() -> None:
    empty_df = compute_ew_daily_index(pd.DataFrame(), ["NVDA", "AMD"])
    assert empty_df.empty


def test_incremental_prices_preserve_history_on_jitter_dividend_and_split(tmp_path: Path) -> None:
    """Regressão OOS: re-coleta com janela móvel não muta histórico em jitter, dividendo ou split."""
    conn = init_db(db_path=tmp_path / "prices_forward_anchor.db")
    try:
        # Carga inicial (3 pregões: d0, d1, d2)
        d_init = ["2025-08-12", "2025-08-13", "2026-12-18"]
        rsp_init = _make_ohlcv_df(
            d_init,
            closes=[184.899994, 187.539993, 215.039993],
            adj_closes=[181.202240, 183.789444, 215.039993],
            multiindex_symbol="RSP",
        )
        nvda_init = _make_ohlcv_df(
            d_init,
            closes=[100.0, 102.0, 200.0],
            adj_closes=[99.5, 101.49, 200.0],
            multiindex_symbol="NVDA",
        )

        def fetch_day1(symbol: str, start: str, end: str) -> pd.DataFrame:
            return rsp_init if symbol == "RSP" else nvda_init

        rep1 = ingest_prices(
            conn,
            start_date="2025-08-10",
            end_date="2026-12-19",
            tickers=["RSP", "NVDA"],
            include_benchmarks=False,
            run_stooq_validation=False,
            yfinance_fetcher=fetch_day1,
        )
        assert rep1["status"] == "SUCESSO"
        assert rep1["registros_inseridos"] == 6

        hist_before = {
            (str(r["ticker"]), str(r["data_pregao"])): (float(r["close_bruto"]), float(r["fator_ajuste"]), float(r["close_ajustado"]))
            for r in conn.execute(
                "SELECT ticker, data_pregao, close_bruto, fator_ajuste, close_ajustado FROM vw_precos_diarios_atuais"
            ).fetchall()
        }

        # Dia seguinte (2026-12-21) com janela móvel avançando para 2025-08-13 (sem 2025-08-12!):
        # - RSP entra ex-dividendo (~0.375%, k = 0.99624725), reescalando todo o Adj Close passado.
        # - NVDA faz split 2:1 (Yahoo divide Close e Adj Close passados por 2) + jitter de 1e-7.
        d_day2 = ["2025-08-13", "2026-12-18", "2026-12-21"]
        k_div = 0.99624725
        rsp_day2 = _make_ohlcv_df(
            d_day2,
            closes=[187.539993, 215.039993, 214.789993],
            adj_closes=[183.789444 * k_div, 215.039993 * k_div, 214.789993],
            multiindex_symbol="RSP",
        )
        nvda_day2 = _make_ohlcv_df(
            d_day2,
            closes=[51.0, 100.0, 102.0],
            adj_closes=[50.745005, 100.0, 102.0],
            multiindex_symbol="NVDA",
        )

        def fetch_day2(symbol: str, start: str, end: str) -> pd.DataFrame:
            return rsp_day2 if symbol == "RSP" else nvda_day2

        rep2 = ingest_prices(
            conn,
            start_date="2025-08-13",
            end_date="2026-12-22",
            tickers=["RSP", "NVDA"],
            include_benchmarks=False,
            run_stooq_validation=False,
            yfinance_fetcher=fetch_day2,
        )
        assert rep2["status"] == "SUCESSO"
        # Somente as 2 datas novas (2026-12-21) devem ser inseridas; 0 mutações históricas!
        assert rep2["registros_inseridos"] == 2
        assert rep2["registros_ignorados"] == 4

        hist_after = {
            (str(r["ticker"]), str(r["data_pregao"])): (float(r["close_bruto"]), float(r["fator_ajuste"]), float(r["close_ajustado"]))
            for r in conn.execute(
                "SELECT ticker, data_pregao, close_bruto, fator_ajuste, close_ajustado FROM vw_precos_diarios_atuais"
            ).fetchall()
        }

        # Todo histórico anterior permanece bit-a-bit idêntico (sem degrau em 2025-08-13)
        for key, vals in hist_before.items():
            assert hist_after[key] == vals, f"Histórico mutado para {key}: {vals} -> {hist_after[key]}"

        # RSP em 2026-12-21: retorno total exato com dividendo (+0.2600%)
        rsp_prev_adj = hist_after[("RSP", "2026-12-18")][2]
        rsp_new_close, rsp_new_fator, rsp_new_adj = hist_after[("RSP", "2026-12-21")]
        assert rsp_new_close == pytest.approx(214.789993)
        assert rsp_new_fator == pytest.approx(1.0 / k_div, rel=1e-7)
        expected_rsp_ret = (214.789993 / (215.039993 * k_div)) - 1.0
        actual_rsp_ret = (rsp_new_adj / rsp_prev_adj) - 1.0
        assert actual_rsp_ret == pytest.approx(expected_rsp_ret, abs=1e-7)

        # NVDA em 2026-12-21: split 2:1 preservado (+2.0% exato sem queda artificial de -49%)
        nvda_prev_adj = hist_after[("NVDA", "2026-12-18")][2]
        nvda_new_close, nvda_new_fator, nvda_new_adj = hist_after[("NVDA", "2026-12-21")]
        assert nvda_new_close == pytest.approx(102.0)
        assert nvda_new_fator == pytest.approx(2.0, rel=1e-7)
        assert (nvda_new_adj / nvda_prev_adj) - 1.0 == pytest.approx(0.02, abs=1e-7)

        # Dia 3 (2026-12-22, pregão normal sem novo evento): encadeamento segue contínuo
        d_day3 = ["2026-12-18", "2026-12-21", "2026-12-22"]
        rsp_day3 = _make_ohlcv_df(
            d_day3,
            closes=[215.039993, 214.789993, 216.937893],
            adj_closes=[215.039993 * k_div, 214.789993, 216.937893],
            multiindex_symbol="RSP",
        )
        nvda_day3 = _make_ohlcv_df(
            d_day3,
            closes=[100.0, 102.0, 104.04],
            adj_closes=[100.0, 102.0, 104.04],
            multiindex_symbol="NVDA",
        )

        rep3 = ingest_prices(
            conn,
            start_date="2026-12-18",
            end_date="2026-12-23",
            tickers=["RSP", "NVDA"],
            include_benchmarks=False,
            run_stooq_validation=False,
            yfinance_fetcher=lambda sym, s, e: rsp_day3 if sym == "RSP" else nvda_day3,
        )
        assert rep3["registros_inseridos"] == 2
        assert rep3["registros_ignorados"] == 4

        rows_d3 = {
            str(r["ticker"]): (float(r["close_bruto"]), float(r["fator_ajuste"]), float(r["close_ajustado"]))
            for r in conn.execute(
                "SELECT ticker, close_bruto, fator_ajuste, close_ajustado FROM vw_precos_diarios_atuais WHERE data_pregao = '2026-12-22'"
            ).fetchall()
        }
        assert (rows_d3["RSP"][2] / rsp_new_adj) - 1.0 == pytest.approx(0.01, abs=1e-7)
        assert (rows_d3["NVDA"][2] / nvda_new_adj) - 1.0 == pytest.approx(0.02, abs=1e-7)
    finally:
        conn.close()


def test_fallback_cascade_level1_ok_does_not_call_level2_or_level3(tmp_path: Path) -> None:
    """Nível 1 (yfinance) OK -> Níveis 2 e 3 nunca são chamados."""
    conn = init_db(db_path=tmp_path / "fb_l1_ok.db")
    try:
        dates = ["2026-12-18", "2026-12-21", "2026-12-22"]
        l2_calls: list[tuple[str, str, str]] = []
        fred_calls: list[tuple[str, str, str]] = []
        l3_calls: list[tuple[str, str, str]] = []

        def yf_ok(symbol: str, start: str, end: str) -> pd.DataFrame:
            if symbol == "^GSPC":
                return _make_ohlcv_df(dates, [7301.33, 7349.16, 7318.07], multiindex_symbol=symbol)
            if symbol == "^NDX":
                return _make_ohlcv_df(dates, [27826.76, 27897.92, 27528.26], multiindex_symbol=symbol)
            return _make_ohlcv_df(dates, [141.22, 141.44, 134.93], multiindex_symbol=symbol)

        def tiingo_fail_if_called(sym: str, s: str, e: str) -> pd.DataFrame:
            l2_calls.append((sym, s, e))
            raise AssertionError("Tiingo não deveria ser chamado quando Nível 1 está OK")

        def fred_fail_if_called(code: str, s: str, e: str) -> pd.DataFrame:
            fred_calls.append((code, s, e))
            raise AssertionError("FRED não deveria ser chamado quando Nível 1 está OK")

        def td_fail_if_called(sym: str, s: str, e: str) -> pd.DataFrame:
            l3_calls.append((sym, s, e))
            raise AssertionError("Twelve Data não deveria ser chamado quando Nível 1 está OK")

        rep = ingest_prices(
            conn,
            start_date="2026-12-01",
            end_date="2026-12-22",
            tickers=["NVDA"],
            include_benchmarks=True,
            run_stooq_validation=False,
            yfinance_fetcher=yf_ok,
            tiingo_fetcher=tiingo_fail_if_called,
            fred_benchmark_fetcher=fred_fail_if_called,
            twelvedata_fetcher=td_fail_if_called,
            enable_fallback=True,
            now_utc=datetime(2026, 12, 22, 22, 30, tzinfo=timezone.utc),
        )
        assert rep["status"] == "SUCESSO"
        assert rep["ativos_ok"] == 1
        assert rep["benchmarks_ok"] == 2
        assert l2_calls == []
        assert fred_calls == []
        assert l3_calls == []
        assert rep["fallback_resumo"]["contagem_por_nivel"]["yfinance"] == 3
        assert rep["fallback_resumo"]["contagem_por_nivel"]["tiingo"] == 0
        assert rep["fallback_resumo"]["contagem_por_nivel"]["fred"] == 0
        assert rep["fallback_resumo"]["contagem_por_nivel"]["twelvedata"] == 0
        assert rep["fallback_resumo"]["tickers_com_fallback"] == []
        assert rep["fonte_por_ticker"] == {"NVDA": "YFINANCE", "SPX": "YFINANCE", "NDX": "YFINANCE"}
    finally:
        conn.close()


def test_fallback_cascade_level1_nan_triggers_level2_tiingo_and_fred_with_forward_chaining(
    tmp_path: Path,
) -> None:
    """Caso real 2026-12-22: Close=NaN no Nível 1 aciona Tiingo (ativo + ABB->ABBNY) e FRED (SPX/NDX)
    com janela >= 30 dias, preservando histórico e encadeamento prospectivo sem degrau."""
    conn = init_db(db_path=tmp_path / "fb_l2_nan.db")
    try:
        # Carga inicial até 2026-12-21 com histórico de dividendo em NVDA (close_ajustado = 200.0 em 2026-12-21)
        init_dates = ["2026-12-18", "2026-12-21"]

        def yf_day1(symbol: str, start: str, end: str) -> pd.DataFrame:
            if symbol == "ABB":
                return pd.DataFrame()
            if symbol == "ABBNY":
                return _make_ohlcv_df(init_dates, [79.69, 80.17], multiindex_symbol="ABBNY")
            if symbol == "NVDA":
                return _make_ohlcv_df(init_dates, [100.0, 200.0], adj_closes=[100.0, 200.0], multiindex_symbol="NVDA")
            if symbol == "^GSPC":
                return _make_ohlcv_df(init_dates, [7301.33, 7349.16], multiindex_symbol="^GSPC")
            if symbol == "^NDX":
                return _make_ohlcv_df(init_dates, [27826.76, 27897.92], multiindex_symbol="^NDX")
            raise ValueError(symbol)

        rep1 = ingest_prices(
            conn,
            start_date="2026-11-01",
            end_date="2026-12-21",
            tickers=["NVDA", "ABB"],
            include_benchmarks=True,
            run_stooq_validation=False,
            yfinance_fetcher=yf_day1,
            enable_fallback=False,
            now_utc=datetime(2026, 12, 21, 22, 30, tzinfo=timezone.utc),
        )
        assert rep1["status"] == "SUCESSO"
        hist_before = {
            (str(r["ticker"]), str(r["data_pregao"])): (
                float(r["close_bruto"]),
                float(r["fator_ajuste"]),
                float(r["close_ajustado"]),
            )
            for r in conn.execute(
                "SELECT ticker, data_pregao, close_bruto, fator_ajuste, close_ajustado FROM vw_precos_diarios_atuais"
            ).fetchall()
        }

        # Dia 2 (2026-12-23 manhã, pregão de 2026-12-23 ainda aberto):
        # - yfinance devolve Close=NaN em 2026-12-22 para todos
        # - ABBNY ainda tem barra intraday parcial em 2026-12-23 (deve ser descartada!)
        def yf_day2_nan(symbol: str, start: str, end: str) -> pd.DataFrame:
            if symbol == "ABB":
                return pd.DataFrame()
            if symbol == "ABBNY":
                return _make_ohlcv_df(
                    ["2026-12-18", "2026-12-21", "2026-12-22", "2026-12-23"],
                    [79.69, 80.17, np.nan, 80.17],
                    adj_closes=[79.69, 80.17, np.nan, 80.17],
                    multiindex_symbol="ABBNY",
                )
            if symbol == "NVDA":
                return _make_ohlcv_df(
                    ["2026-12-18", "2026-12-21", "2026-12-22"],
                    [100.0, 200.0, np.nan],
                    adj_closes=[100.0, 200.0, np.nan],
                    multiindex_symbol="NVDA",
                )
            if symbol == "^GSPC":
                return _make_ohlcv_df(
                    ["2026-12-18", "2026-12-21", "2026-12-22"],
                    [7301.33, 7349.16, np.nan],
                    adj_closes=[7301.33, 7349.16, np.nan],
                    multiindex_symbol="^GSPC",
                )
            if symbol == "^NDX":
                return _make_ohlcv_df(
                    ["2026-12-18", "2026-12-21", "2026-12-22"],
                    [27826.76, 27897.92, np.nan],
                    adj_closes=[27826.76, 27897.92, np.nan],
                    multiindex_symbol="^NDX",
                )
            raise ValueError(symbol)

        tiingo_calls: list[tuple[str, str, str]] = []
        fred_calls: list[tuple[str, str, str]] = []
        td_calls: list[tuple[str, str, str]] = []

        # NVDA ex-dividendo de 1% em 2026-12-22 (k = 0.99): Tiingo reescala adjClose passado
        k_div = 0.99

        def tiingo_stub(sym: str, s: str, e: str) -> pd.DataFrame:
            tiingo_calls.append((sym, s, e))
            assert (date.fromisoformat(e) - date.fromisoformat(s)).days >= 30
            if sym == "NVDA":
                return pd.DataFrame(
                    {
                        "Date": ["2026-12-18", "2026-12-21", "2026-12-22"],
                        "Open": [100.0, 200.0, 198.0],
                        "High": [101.0, 201.0, 202.0],
                        "Low": [99.0, 199.0, 197.0],
                        "Close": [100.0, 200.0, 201.96],
                        "Adj Close": [100.0 * k_div, 200.0 * k_div, 201.96],
                        "Volume": [1_000_000.0] * 3,
                    }
                )
            if sym == "ABBNY":
                # Inclui também uma barra intraday em 2026-12-23 para testar filtro intraday
                return pd.DataFrame(
                    {
                        "Date": ["2026-12-18", "2026-12-21", "2026-12-22", "2026-12-23"],
                        "Open": [79.35, 80.31, 79.68, 80.50],
                        "High": [79.81, 80.38, 80.37, 80.60],
                        "Low": [79.29, 79.75, 79.57, 80.40],
                        "Close": [79.69, 80.17, 80.36, 80.55],
                        "Adj Close": [79.69, 80.17, 80.36, 80.55],
                        "Volume": [421900.0, 462610.0, 270577.0, 100.0],
                    }
                )
            raise AssertionError(f"Símbolo Tiingo inesperado: {sym}")

        def fred_stub(code: str, s: str, e: str) -> pd.DataFrame:
            fred_calls.append((code, s, e))
            assert (date.fromisoformat(e) - date.fromisoformat(s)).days >= 30
            if code == "SPX":
                return pd.DataFrame(
                    {
                        "Date": ["2026-12-18", "2026-12-21", "2026-12-22"],
                        "Open": [None, None, None],
                        "High": [None, None, None],
                        "Low": [None, None, None],
                        "Close": [7301.33, 7349.16, 7318.07],
                        "Adj Close": [7301.33, 7349.16, 7318.07],
                        "Volume": [None, None, None],
                    }
                )
            if code == "NDX":
                return pd.DataFrame(
                    {
                        "Date": ["2026-12-18", "2026-12-21", "2026-12-22"],
                        "Open": [None, None, None],
                        "High": [None, None, None],
                        "Low": [None, None, None],
                        "Close": [27826.76, 27897.92, 27528.26],
                        "Adj Close": [27826.76, 27897.92, 27528.26],
                        "Volume": [None, None, None],
                    }
                )
            raise AssertionError(f"Benchmark FRED inesperado: {code}")

        def td_unused(sym: str, s: str, e: str) -> pd.DataFrame:
            td_calls.append((sym, s, e))
            raise AssertionError("Twelve Data não deveria ser chamada quando Nível 2 resolveu")

        # 2026-12-23 14:30 UTC = 09:30 EST (pregão aberto em NY -> 2026-12-23 intraday deve ser filtrada)
        rep2 = ingest_prices(
            conn,
            start_date="2026-11-01",
            end_date="2026-12-23",
            tickers=["NVDA", "ABB"],
            include_benchmarks=True,
            run_stooq_validation=False,
            yfinance_fetcher=yf_day2_nan,
            tiingo_fetcher=tiingo_stub,
            fred_benchmark_fetcher=fred_stub,
            twelvedata_fetcher=td_unused,
            enable_fallback=True,
            now_utc=datetime(2026, 12, 23, 14, 30, tzinfo=timezone.utc),
        )

        assert rep2["status"] == "SUCESSO"
        assert rep2["registros_inseridos"] == 4  # NVDA, ABB, SPX, NDX em 2026-12-22
        assert td_calls == []
        assert {c[0] for c in tiingo_calls} == {"NVDA", "ABBNY"}  # ABB passou o símbolo resolvido ABBNY!
        assert {c[0] for c in fred_calls} == {"SPX", "NDX"}
        assert rep2["fallback_resumo"]["contagem_por_nivel"]["tiingo"] == 2
        assert rep2["fallback_resumo"]["contagem_por_nivel"]["fred"] == 2
        assert rep2["fonte_por_ticker"] == {"NVDA": "TIINGO", "ABB": "TIINGO", "SPX": "FRED", "NDX": "FRED"}

        # Histórico anterior permanece bit-a-bit imutável
        hist_after = {
            (str(r["ticker"]), str(r["data_pregao"])): (
                float(r["close_bruto"]),
                float(r["fator_ajuste"]),
                float(r["close_ajustado"]),
            )
            for r in conn.execute(
                "SELECT ticker, data_pregao, close_bruto, fator_ajuste, close_ajustado FROM vw_precos_diarios_atuais"
            ).fetchall()
        }
        for key, vals in hist_before.items():
            assert hist_after[key] == vals

        # Proteção intraday: nenhuma barra gravada para 2026-12-23
        n_intraday = conn.execute(
            "SELECT COUNT(*) FROM vw_precos_diarios_atuais WHERE data_pregao = '2026-12-23'"
        ).fetchone()[0]
        assert n_intraday == 0

        # Encadeamento prospectivo em NVDA: retorno total exato com dividendo = (201.96 / (200 * 0.99)) - 1 = +2%
        nvda_prev_adj = hist_after[("NVDA", "2026-12-21")][2]
        nvda_new_close, nvda_new_fator, nvda_new_adj = hist_after[("NVDA", "2026-12-22")]
        assert nvda_new_close == pytest.approx(201.96)
        assert nvda_new_fator == pytest.approx(1.0 / k_div, rel=1e-7)
        assert (nvda_new_adj / nvda_prev_adj) - 1.0 == pytest.approx(0.02, abs=1e-6)

        # SPX via FRED gravado no slot canônico YFINANCE com OHLV=None e fator=1.0
        spx_row = conn.execute(
            """
            SELECT fonte, open_bruto, high_bruto, low_bruto, close_bruto, fator_ajuste, volume
            FROM precos_diarios
            WHERE ticker = 'SPX' AND data_pregao = '2026-12-22'
            """
        ).fetchone()
        assert spx_row is not None
        assert spx_row["fonte"] == "YFINANCE"
        assert spx_row["open_bruto"] is None
        assert spx_row["high_bruto"] is None
        assert spx_row["low_bruto"] is None
        assert spx_row["volume"] is None
        assert spx_row["close_bruto"] == pytest.approx(7318.07)
        assert spx_row["fator_ajuste"] == pytest.approx(1.0)

        # Proveniência real registrada em qualidade_dados_log
        q_rows = conn.execute(
            """
            SELECT chave_entidade, detalhes
            FROM qualidade_dados_log
            WHERE regra = 'PRECO_FALLBACK_APLICADO'
            ORDER BY chave_entidade ASC
            """
        ).fetchall()
        prov_logged = {str(r["chave_entidade"]): json.loads(r["detalhes"])["fonte_real"] for r in q_rows}
        assert prov_logged == {"ABB": "TIINGO", "NDX": "FRED", "NVDA": "TIINGO", "SPX": "FRED"}
    finally:
        conn.close()


def test_fallback_cascade_level1_and_level2_fail_falls_through_to_level3_twelvedata(
    tmp_path: Path,
) -> None:
    """Nível 1 falha e Nível 2 falha/sem chave -> Nível 3 (Twelve Data) assume e insere."""
    conn = init_db(db_path=tmp_path / "fb_l3.db")
    try:
        def yf_error(symbol: str, start: str, end: str) -> pd.DataFrame:
            raise RuntimeError(f"yfinance indisponível para {symbol}")

        def tiingo_err(sym: str, s: str, e: str) -> pd.DataFrame:
            raise TiingoFetchError("Tiingo HTTP 503 simulado")

        def fred_missing_key(code: str, s: str, e: str) -> pd.DataFrame:
            raise FallbackKeyMissingError("FRED_API_KEY ausente")

        td_calls: list[tuple[str, str, str]] = []

        def td_ok(sym: str, s: str, e: str) -> pd.DataFrame:
            td_calls.append((sym, s, e))
            vals = [140.0, 141.0, 142.0] if sym == "NVDA" else [7300.0, 7349.0, 7318.0]
            return pd.DataFrame(
                {
                    "Date": ["2026-12-18", "2026-12-21", "2026-12-22"],
                    "Open": vals,
                    "High": vals,
                    "Low": vals,
                    "Close": vals,
                    "Volume": [1000.0] * 3,
                }
            )

        rep = ingest_prices(
            conn,
            start_date="2026-11-01",
            end_date="2026-12-22",
            tickers=["NVDA"],
            include_benchmarks=True,
            run_stooq_validation=False,
            yfinance_fetcher=yf_error,
            tiingo_fetcher=tiingo_err,
            fred_benchmark_fetcher=fred_missing_key,
            twelvedata_fetcher=td_ok,
            enable_fallback=True,
            now_utc=datetime(2026, 12, 22, 22, 30, tzinfo=timezone.utc),
        )

        assert rep["status"] == "SUCESSO"
        assert rep["ativos_ok"] == 1
        assert rep["benchmarks_ok"] == 2
        assert {c[0] for c in td_calls} == {"NVDA", "SPX", "NDX"}
        assert rep["fallback_resumo"]["contagem_por_nivel"]["twelvedata"] == 3
        assert "FRED" in rep["fallback_resumo"]["provedores_pulados_sem_chave"]
        assert rep["fonte_por_ticker"] == {"NVDA": "TWELVEDATA", "SPX": "TWELVEDATA", "NDX": "TWELVEDATA"}

        n_rows = conn.execute(
            "SELECT COUNT(*) FROM vw_precos_diarios_atuais WHERE fonte = 'YFINANCE' AND data_pregao = '2026-12-22'"
        ).fetchone()[0]
        assert n_rows == 3
    finally:
        conn.close()


def test_fallback_cascade_all_missing_keys_preserves_behavior_without_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sem chaves configuradas nos fallbacks -> degradação limpa, sem crash e comportamento preservado."""
    monkeypatch.delenv("TIINGO_API_KEY", raising=False)
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    monkeypatch.delenv("TWELVEDATA_API_KEY", raising=False)

    conn = init_db(db_path=tmp_path / "fb_no_keys.db")
    try:
        def yf_partial_nan(symbol: str, start: str, end: str) -> pd.DataFrame:
            return _make_ohlcv_df(
                ["2026-12-18", "2026-12-21", "2026-12-22"],
                [100.0, 101.0, np.nan],
                adj_closes=[100.0, 101.0, np.nan],
                multiindex_symbol=symbol,
            )

        rep = ingest_prices(
            conn,
            start_date="2026-11-01",
            end_date="2026-12-22",
            tickers=["NVDA"],
            include_benchmarks=True,
            run_stooq_validation=False,
            yfinance_fetcher=yf_partial_nan,
            enable_fallback=True,
            now_utc=datetime(2026, 12, 22, 22, 30, tzinfo=timezone.utc),
        )

        # Não quebra; insere as barras válidas do Nível 1 e registra skip por chaves ausentes
        assert rep["status"] == "SUCESSO"
        assert rep["ativos_ok"] == 1
        assert rep["benchmarks_ok"] == 2
        assert rep["registros_inseridos"] == 6  # 2 datas válidas x 3 tickers
        assert set(rep["fallback_resumo"]["provedores_pulados_sem_chave"]) == {
            "FRED",
            "TIINGO",
            "TWELVEDATA",
        }
        assert rep["fallback_resumo"]["contagem_por_nivel"]["yfinance"] == 3
        assert rep["fallback_resumo"]["tickers_com_fallback"] == []

        # Log de chaves ausentes registrado uma vez por provedor
        skip_rows = conn.execute(
            "SELECT chave_entidade FROM qualidade_dados_log WHERE regra = 'FALLBACK_CHAVE_AUSENTE'"
        ).fetchall()
        assert {str(r["chave_entidade"]) for r in skip_rows} == {"FRED", "TIINGO", "TWELVEDATA"}
    finally:
        conn.close()
