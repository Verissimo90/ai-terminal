"""Testes 100% offline do Bloco 2B (SEC EDGAR, calendarização, YTD/Q4, CAPEX total, TTM e CLI)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from terminal.cli import build_parser
from terminal.db import init_db
from terminal.ingest.edgar import (
    format_cik10,
    ingest_hyperscalers_edgar,
    summarize_hyperscalers_edgar,
)
from terminal.normalize.calendar import (
    CalendarizationError,
    classify_period_duration,
    map_end_date_to_calendar_quarter,
    previous_quarters,
)
from terminal.normalize.fundamentals import (
    TagSpec,
    build_derived_issuer_facts,
    compute_big4_consolidated_ttm,
    compute_issuer_ttm_dataframe,
    load_hyperscaler_ttm_from_db,
    normalize_concept_from_companyfacts,
)


def _fact(
    start: str,
    end: str,
    val: float,
    *,
    form: str = "10-Q",
    filed: str = "2024-05-01",
    accn: str = "0000000001-24-000001",
) -> dict[str, Any]:
    return {
        "start": start,
        "end": end,
        "val": val,
        "form": form,
        "filed": filed,
        "accn": accn,
    }


def _make_companyfacts(entity: str, us_gaap_tags: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    return {
        "entityName": entity,
        "facts": {
            "us-gaap": {
                tag: {"units": {"USD": items}}
                for tag, items in us_gaap_tags.items()
            }
        },
    }


def _build_synthetic_calendar_issuer_facts(
    name: str,
    *,
    scale: float = 1.0,
    include_finance_lease: bool = True,
    include_direct_gross_profit: bool = True,
) -> dict[str, Any]:
    """Cria fixture sintética de 2 anos (2020 e 2021) em ano calendário Jan-Dez com fluxos YTD."""
    rev: list[dict[str, Any]] = []
    gp: list[dict[str, Any]] = []
    cogs: list[dict[str, Any]] = []
    opinc: list[dict[str, Any]] = []
    cfo: list[dict[str, Any]] = []
    capex: list[dict[str, Any]] = []
    lease: list[dict[str, Any]] = []
    da: list[dict[str, Any]] = []

    for year_idx, yr in enumerate((2020, 2021)):
        base = (1.0 + 0.1 * year_idx) * scale
        q_dates = [
            (f"{yr}-01-01", f"{yr}-03-31", f"{yr}-04-28", "10-Q", f"acc-{yr}-q1"),
            (f"{yr}-04-01", f"{yr}-06-30", f"{yr}-07-28", "10-Q", f"acc-{yr}-q2"),
            (f"{yr}-07-01", f"{yr}-09-30", f"{yr}-10-28", "10-Q", f"acc-{yr}-q3"),
            (f"{yr}-10-01", f"{yr}-12-31", f"{yr + 1}-02-05", "10-K", f"acc-{yr}-fy"),
        ]

        # Valores trimestrais alvo (em USD)
        q_rev = [100e9 * base, 110e9 * base, 120e9 * base, 130e9 * base]
        q_cogs = [40e9 * base, 44e9 * base, 48e9 * base, 52e9 * base]
        q_gp = [r - c for r, c in zip(q_rev, q_cogs)]
        q_opinc = [30e9 * base, 33e9 * base, 36e9 * base, 39e9 * base]
        q_cfo = [25e9 * base, 27e9 * base, 30e9 * base, 38e9 * base]
        q_capex = [10e9 * base, 12e9 * base, 14e9 * base, 16e9 * base]
        q_lease = [2e9 * base, 3e9 * base, 4e9 * base, 5e9 * base]
        q_da = [5e9 * base, 5.5e9 * base, 6e9 * base, 6.5e9 * base]

        # Income statement: Q1, Q2, Q3 reportados como 3M + FY anual (Q4 derivado via FY - (Q1+Q2+Q3))
        for qi in range(3):
            s, e, filed, form, accn = q_dates[qi]
            rev.append(_fact(s, e, q_rev[qi], form=form, filed=filed, accn=accn))
            cogs.append(_fact(s, e, q_cogs[qi], form=form, filed=filed, accn=accn))
            if include_direct_gross_profit:
                gp.append(_fact(s, e, q_gp[qi], form=form, filed=filed, accn=accn))
            opinc.append(_fact(s, e, q_opinc[qi], form=form, filed=filed, accn=accn))

        fy_s, fy_e, fy_filed, fy_form, fy_accn = f"{yr}-01-01", f"{yr}-12-31", f"{yr + 1}-02-05", "10-K", f"acc-{yr}-fy"
        rev.append(_fact(fy_s, fy_e, sum(q_rev), form=fy_form, filed=fy_filed, accn=fy_accn))
        cogs.append(_fact(fy_s, fy_e, sum(q_cogs), form=fy_form, filed=fy_filed, accn=fy_accn))
        if include_direct_gross_profit:
            gp.append(_fact(fy_s, fy_e, sum(q_gp), form=fy_form, filed=fy_filed, accn=fy_accn))
        opinc.append(_fact(fy_s, fy_e, sum(q_opinc), form=fy_form, filed=fy_filed, accn=fy_accn))

        # Cash Flow (FLUXO_YTD): Q1 (3M), 6M YTD, 9M YTD, FY (12M)
        ytd_specs = [
            (f"{yr}-01-01", f"{yr}-03-31", 1, f"{yr}-04-28", "10-Q", f"acc-{yr}-q1"),
            (f"{yr}-01-01", f"{yr}-06-30", 2, f"{yr}-07-28", "10-Q", f"acc-{yr}-q2"),
            (f"{yr}-01-01", f"{yr}-09-30", 3, f"{yr}-10-28", "10-Q", f"acc-{yr}-q3"),
            (f"{yr}-01-01", f"{yr}-12-31", 4, f"{yr + 1}-02-05", "10-K", f"acc-{yr}-fy"),
        ]
        for s, e, k, filed, form, accn in ytd_specs:
            cfo.append(_fact(s, e, sum(q_cfo[:k]), form=form, filed=filed, accn=accn))
            capex.append(_fact(s, e, sum(q_capex[:k]), form=form, filed=filed, accn=accn))
            da.append(_fact(s, e, sum(q_da[:k]), form=form, filed=filed, accn=accn))
            if include_finance_lease:
                lease.append(_fact(s, e, sum(q_lease[:k]), form=form, filed=filed, accn=accn))

    tags: dict[str, list[dict[str, Any]]] = {
        "Revenues": rev,
        "CostOfRevenue": cogs,
        "OperatingIncomeLoss": opinc,
        "NetCashProvidedByUsedInOperatingActivities": cfo,
        "PaymentsToAcquirePropertyPlantAndEquipment": capex,
        "DepreciationDepletionAndAmortization": da,
    }
    if include_direct_gross_profit:
        tags["GrossProfit"] = gp
    if include_finance_lease:
        tags["RightOfUseAssetObtainedInExchangeForFinanceLeaseLiability"] = lease
    return _make_companyfacts(name, tags)


def test_calendarization_msft_june_and_deviation_bounds() -> None:
    # MSFT FY2024 termina em 30/06/2024 -> trimestre calendário 2024Q2
    cq_msft_q4 = map_end_date_to_calendar_quarter("2024-06-30")
    assert (cq_msft_q4.ano, cq_msft_q4.trimestre) == (2024, 2)
    assert cq_msft_q4.periodo == "2024Q2"
    assert cq_msft_q4.frame_calendario == "CY2024Q2"
    assert cq_msft_q4.desvio_dias == 0

    # MSFT FY2025 Q1 (30/09/2024) -> 2024Q3
    cq_msft_q1 = map_end_date_to_calendar_quarter(date(2024, 9, 30))
    assert cq_msft_q1.periodo == "2024Q3"
    assert cq_msft_q1.desvio_dias == 0

    # Calendário 52/53 semanas terminando em 26/01/2025 -> 2024Q4 (desvio 26 <= 45)
    cq_retail = map_end_date_to_calendar_quarter("2025-01-26")
    assert cq_retail.periodo == "2024Q4"
    assert cq_retail.desvio_dias == 26

    # Data exatamente equidistante (46 dias de 30/06 e 30/09) excede desvio_dias <= 45
    with pytest.raises(CalendarizationError, match="excede desvio máximo"):
        map_end_date_to_calendar_quarter("2024-08-15", max_desvio_dias=45)

    # Classificação de duração de fluxos
    assert classify_period_duration("2024-01-01", "2024-03-31") == "Q"
    assert classify_period_duration("2024-01-01", "2024-06-30") == "YTD_6M"
    assert classify_period_duration("2024-01-01", "2024-09-30") == "YTD_9M"
    assert classify_period_duration("2023-07-01", "2024-06-30") == "FY"
    assert classify_period_duration("2022-01-01", "2024-12-31") is None
    assert previous_quarters("2021Q1", 4) == ["2020Q2", "2020Q3", "2020Q4", "2021Q1"]


def test_ytd_deaccumulation_and_q4_derivation_for_msft_june_fy() -> None:
    # MSFT FY2024: 2023-07-01 a 2024-06-30
    # Q1 fiscal (2023Q3) = 10B; 6M YTD (2023Q4) = 23B -> Q2 = 13B
    # 9M YTD (2024Q1) = 38B -> Q3 = 15B; FY (2024Q2) = 58B -> Q4 = 20B
    # Inclui ainda repetição comparativa do Q1 em 2024-10-30 com mesmo valor: deve preservar filed original!
    cf = _make_companyfacts(
        "Microsoft Corporation",
        {
            "PaymentsToAcquirePropertyPlantAndEquipment": [
                _fact("2023-07-01", "2023-09-30", 10e9, form="10-Q", filed="2023-10-24", accn="msft-q1-orig"),
                _fact("2023-07-01", "2023-09-30", 10e9, form="10-Q", filed="2024-10-30", accn="msft-q1-comp"),
                _fact("2023-07-01", "2023-12-31", 23e9, form="10-Q", filed="2024-01-30", accn="msft-q2"),
                _fact("2023-07-01", "2024-03-31", 38e9, form="10-Q", filed="2024-04-25", accn="msft-q3"),
                _fact("2023-07-01", "2024-06-30", 58e9, form="10-K", filed="2024-07-30", accn="msft-fy"),
            ]
        },
    )

    specs = [TagSpec(1, "us-gaap", "PaymentsToAcquirePropertyPlantAndEquipment", "USD")]
    q_map, audit = normalize_concept_from_companyfacts(
        cf,
        ticker="MSFT",
        cik="0000789019",
        conceito="capex_caixa",
        tag_specs=specs,
        tipo_fluxo="FLUXO_YTD",
        derivar_q4=True,
        min_periodo="2020Q1",
    )

    assert sorted(q_map.keys()) == ["2023Q3", "2023Q4", "2024Q1", "2024Q2"]

    # Q1 fiscal (2023Q3): direto, preserva data de publicação original (2023-10-24)
    assert q_map["2023Q3"].valor == pytest.approx(10e9)
    assert q_map["2023Q3"].derivado == 0
    assert q_map["2023Q3"].classe_dado == "A"
    assert q_map["2023Q3"].filed_at == "2023-10-24"

    # Q2 fiscal (2023Q4) = 6M - Q1 = 13B
    assert q_map["2023Q4"].valor == pytest.approx(13e9)
    assert q_map["2023Q4"].derivado == 1
    assert q_map["2023Q4"].classe_dado == "B"
    assert q_map["2023Q4"].formula_derivacao == "YTD_6M - Q1"
    assert q_map["2023Q4"].filed_at == "2024-01-30"

    # Q3 fiscal (2024Q1) = 9M - 6M = 15B
    assert q_map["2024Q1"].valor == pytest.approx(15e9)
    assert q_map["2024Q1"].derivado == 1
    assert q_map["2024Q1"].classe_dado == "B"
    assert q_map["2024Q1"].formula_derivacao == "YTD_9M - YTD_6M"

    # Q4 fiscal da MSFT -> calendário 2024Q2 = FY - 9M = 20B, derivado=1, classe='B'
    assert q_map["2024Q2"].valor == pytest.approx(20e9)
    assert q_map["2024Q2"].derivado == 1
    assert q_map["2024Q2"].classe_dado == "B"
    assert q_map["2024Q2"].formula_derivacao == "FY - YTD_9M"
    assert q_map["2024Q2"].filed_at == "2024-07-30"
    assert q_map["2024Q2"].frame_calendario == "CY2024Q2"

    # Auditoria contém 6M YTD, 9M YTD e FY
    assert {a.tipo_periodo for a in audit} == {"YTD", "FY"}


def test_capex_total_missing_lease_zero_and_ttm_metrics() -> None:
    cf_with_lease = _build_synthetic_calendar_issuer_facts("AMZN", scale=1.0, include_finance_lease=True)
    cf_no_lease = _build_synthetic_calendar_issuer_facts(
        "GOOGL", scale=0.8, include_finance_lease=False, include_direct_gross_profit=False
    )

    all_records: list[dict[str, Any]] = []
    for ticker, cik, cf in [
        ("AMZN", "0001018724", cf_with_lease),
        ("GOOGL", "0001652044", cf_no_lease),
    ]:
        concepts_q = {}
        tag_map = {
            "receita_total": ("Revenues", "FLUXO_TRIMESTRAL"),
            "lucro_bruto": ("GrossProfit", "FLUXO_TRIMESTRAL"),
            "custo_mercadoria_vendida": ("CostOfRevenue", "FLUXO_TRIMESTRAL"),
            "lucro_operacional": ("OperatingIncomeLoss", "FLUXO_TRIMESTRAL"),
            "cfo": ("NetCashProvidedByUsedInOperatingActivities", "FLUXO_YTD"),
            "capex_caixa": ("PaymentsToAcquirePropertyPlantAndEquipment", "FLUXO_YTD"),
            "capex_arrendamento_financeiro": (
                "RightOfUseAssetObtainedInExchangeForFinanceLeaseLiability",
                "FLUXO_YTD",
            ),
            "depreciacao_amortizacao": ("DepreciationDepletionAndAmortization", "FLUXO_YTD"),
        }
        for conceito, (tag, tf) in tag_map.items():
            q_map, _ = normalize_concept_from_companyfacts(
                cf,
                ticker=ticker,
                cik=cik,
                conceito=conceito,
                tag_specs=[TagSpec(1, "us-gaap", tag, "USD")],
                tipo_fluxo=tf,
                min_periodo="2020Q1",
            )
            concepts_q[conceito] = q_map

        enriched, notes = build_derived_issuer_facts(ticker=ticker, cik=cik, concepts_q=concepts_q)
        if ticker == "GOOGL":
            # Lease ausente assumido 0 + GrossProfit derivado de Revenue - COGS
            regras = {n["regra"] for n in notes}
            assert "CAPEX_ARREND_FIN_ASSUMIDO_ZERO" in regras
            assert "GROSS_PROFIT_DERIVADO_COGS" in regras
            assert enriched["capex_arrendamento_financeiro"]["2021Q4"].valor == 0.0
            assert enriched["capex_arrendamento_financeiro"]["2021Q4"].derivado == 1
            assert enriched["capex_total"]["2021Q4"].valor == pytest.approx(enriched["capex_caixa"]["2021Q4"].valor)
            assert enriched["lucro_bruto"]["2021Q4"].derivado == 1
            assert enriched["lucro_bruto"]["2021Q4"].valor == pytest.approx(
                enriched["receita_total"]["2021Q4"].valor - enriched["custo_mercadoria_vendida"]["2021Q4"].valor
            )
        else:
            assert enriched["capex_total"]["2021Q4"].derivado == 1
            assert enriched["capex_total"]["2021Q4"].classe_dado == "B"
            assert enriched["capex_total"]["2021Q4"].valor == pytest.approx(
                enriched["capex_caixa"]["2021Q4"].valor + enriched["capex_arrendamento_financeiro"]["2021Q4"].valor
            )

        for q_map in enriched.values():
            for f in q_map.values():
                all_records.append(
                    {
                        "ticker": f.ticker,
                        "conceito": f.conceito,
                        "frame_calendario": f.frame_calendario,
                        "valor": f.valor,
                        "filed_at": f.filed_at,
                        "derivado": f.derivado,
                        "formula_derivacao": f.formula_derivacao,
                    }
                )

    ttm_df = compute_issuer_ttm_dataframe(all_records, min_periodo="2021Q1")
    amzn_2021q4 = ttm_df[(ttm_df["entidade"] == "AMZN") & (ttm_df["periodo"] == "2021Q4")].iloc[0]

    # Para AMZN em 2021 (base=1.1):
    # Revenue_TTM = (100+110+120+130)*1.1 = 506B
    # CFO_TTM = (25+27+30+38)*1.1 = 132B
    # CAPEX_caixa_TTM = (10+12+14+16)*1.1 = 57.2B; Lease_TTM = (2+3+4+5)*1.1 = 15.4B; CAPEX_total_TTM = 72.6B
    # DA_TTM = (5+5.5+6+6.5)*1.1 = 25.3B
    assert amzn_2021q4["Revenue_TTM"] == pytest.approx(506e9)
    assert amzn_2021q4["CFO_TTM"] == pytest.approx(132e9)
    assert amzn_2021q4["CAPEX_total_TTM"] == pytest.approx(72.6e9)
    assert amzn_2021q4["DA_TTM"] == pytest.approx(25.3e9)
    assert amzn_2021q4["CAPEX_sobre_CFO"] == pytest.approx(72.6e9 / 132e9, rel=1e-5)
    assert amzn_2021q4["DA_sobre_Receita"] == pytest.approx(25.3e9 / 506e9, rel=1e-5)
    assert amzn_2021q4["FCF_Margin_Exibicao"] == pytest.approx((132e9 - 72.6e9) / 506e9, rel=1e-5)
    assert amzn_2021q4["cobertura_ok"] == 1

    # Consolidação agregada de 2 emissores
    agg_df = compute_big4_consolidated_ttm(ttm_df, tickers=("AMZN", "GOOGL"), require_full_coverage=True)
    agg_q4 = agg_df[agg_df["periodo"] == "2021Q4"].iloc[0]
    googl_2021q4 = ttm_df[(ttm_df["entidade"] == "GOOGL") & (ttm_df["periodo"] == "2021Q4")].iloc[0]
    assert agg_q4["CAPEX_total_TTM"] == pytest.approx(amzn_2021q4["CAPEX_total_TTM"] + googl_2021q4["CAPEX_total_TTM"])
    assert agg_q4["CFO_TTM"] == pytest.approx(amzn_2021q4["CFO_TTM"] + googl_2021q4["CFO_TTM"])
    assert agg_q4["cobertura_ok"] == 1

    # Janela com trimestre faltante (ex.: removendo 2021Q2 de AMZN) não pode somar 3 trimestres silenciosamente
    broken = [r for r in all_records if not (r["ticker"] == "AMZN" and r["frame_calendario"] == "CY2021Q2")]
    broken_df = compute_issuer_ttm_dataframe(broken, min_periodo="2021Q1")
    amzn_broken_q4 = broken_df[(broken_df["entidade"] == "AMZN") & (broken_df["periodo"] == "2021Q4")].iloc[0]
    assert amzn_broken_q4["CAPEX_total_TTM"] is None or str(amzn_broken_q4["CAPEX_total_TTM"]) == "nan"
    assert amzn_broken_q4["cobertura_ok"] == 0


def test_edgar_ingestion_idempotency_cache_and_kpis(tmp_path: Path) -> None:
    db_file = tmp_path / "edgar_idemp.db"
    cache_dir = tmp_path / "cache_edgar"
    conn = init_db(db_path=db_file)

    fixtures_by_cik = {
        format_cik10("0000789019"): _build_synthetic_calendar_issuer_facts("MSFT", scale=1.2),
        format_cik10("0001018724"): _build_synthetic_calendar_issuer_facts("AMZN", scale=1.5),
        format_cik10("0001652044"): _build_synthetic_calendar_issuer_facts("GOOGL", scale=1.0, include_finance_lease=False),
        format_cik10("0001326801"): _build_synthetic_calendar_issuer_facts("META", scale=0.7),
    }

    def fake_fetcher(cik10: str) -> dict[str, Any]:
        return fixtures_by_cik[cik10]

    try:
        rep1 = ingest_hyperscalers_edgar(
            conn,
            cache_dir=cache_dir,
            facts_fetcher=fake_fetcher,
            min_extract_periodo="2020Q1",
            min_display_periodo="2021Q1",
        )
        assert rep1["status"] == "SUCESSO"
        assert set(rep1["emissores_ok"]) == {"MSFT", "AMZN", "GOOGL", "META"}
        assert rep1["registros_inseridos"] > 0
        assert rep1["registros_ignorados"] == 0
        assert rep1["kpis_inseridos"] > 0

        # Verifica cache local criado para os 4 CIKs
        for cik10 in fixtures_by_cik:
            p = cache_dir / f"CIK{cik10}.json"
            assert p.exists()
            parsed = json.loads(p.read_text(encoding="utf-8"))
            assert "facts" in parsed

        # Segunda execução idêntica: 100% idempotente em fatos_edgar e kpi_valores
        rep2 = ingest_hyperscalers_edgar(
            conn,
            cache_dir=cache_dir,
            facts_fetcher=fake_fetcher,
            min_extract_periodo="2020Q1",
            min_display_periodo="2021Q1",
        )
        assert rep2["status"] == "SUCESSO"
        assert rep2["registros_inseridos"] == 0
        assert rep2["registros_ignorados"] == rep1["registros_inseridos"]
        assert rep2["kpis_inseridos"] == 0
        assert rep2["kpis_ignorados"] == rep1["kpis_inseridos"]

        # Garante que FCF_MARGIN foi gravado com apenas_exibicao = 1
        fcf_rows = conn.execute(
            "SELECT entidade, periodo, apenas_exibicao FROM kpi_valores WHERE kpi_id = 'FCF_MARGIN'"
        ).fetchall()
        assert len(fcf_rows) > 0
        assert all(int(r["apenas_exibicao"]) == 1 for r in fcf_rows)

        # Garante que todos os fatos derivados são Classe B e possuem filed_at
        bad_derived = conn.execute(
            "SELECT COUNT(*) FROM fatos_edgar WHERE derivado = 1 AND classe_dado != 'B'"
        ).fetchone()[0]
        assert bad_derived == 0
        missing_filed = conn.execute(
            "SELECT COUNT(*) FROM fatos_edgar WHERE filed_at IS NULL OR filed_at = ''"
        ).fetchone()[0]
        assert missing_filed == 0

        # Verifica resumo consolidado + 4 hyperscalers
        summary = summarize_hyperscalers_edgar(conn, min_periodo="2021Q1")
        assert [s["entidade"] for s in summary] == ["MSFT", "AMZN", "GOOGL", "META", "BIG4"]
        assert all(s["n_trimestres"] == 4 for s in summary)

        # Auditoria em ingestao_runs
        runs = conn.execute(
            "SELECT fonte, status, registros_inseridos, registros_ignorados FROM ingestao_runs WHERE fonte = 'SEC_EDGAR' ORDER BY run_id"
        ).fetchall()
        assert len(runs) == 2
        assert runs[0]["status"] == "SUCESSO"
        assert runs[1]["registros_inseridos"] == 0
    finally:
        conn.close()


def test_cli_parser_update_mvp1() -> None:
    parser = build_parser()
    args = parser.parse_args(["update-mvp1", "--db", "data/ai_terminal.db", "--skip-stooq"])
    assert args.command == "update-mvp1"
    assert args.db == Path("data/ai_terminal.db")
    assert args.skip_stooq is True
    assert args.skip_prices is False
    assert args.skip_edgar is False


def test_b1_3_pit_restatements_edgar_and_manual_inputs(tmp_path: Path) -> None:
    """B1_3_PIT_RESTATEMENTS (F-04): preserva vintages distintos e respeita data_publicacao em PIT."""
    from terminal.db import pit_select_financeiro
    from terminal.ingest.edgar import insert_edgar_facts
    from terminal.ingest.manual import sync_manual_inputs_with_fx

    cf = _make_companyfacts(
        "Microsoft Corporation",
        {
            "Revenues": [
                _fact("2023-07-01", "2023-09-30", 56.5e9, form="10-Q", filed="2023-10-24", accn="msft-2023q3-orig"),
                # Comparativo repetido com mesmo valor não deve gerar novo vintage
                _fact("2023-07-01", "2023-09-30", 56.5e9, form="10-Q", filed="2024-01-30", accn="msft-2023q3-rep"),
                # Restatement posterior com valor diferente além de tol deve ser preservado como novo vintage
                _fact("2023-07-01", "2023-09-30", 57.0e9, form="10-Q/A", filed="2024-10-30", accn="msft-2023q3-rest"),
                # Comparativo repetido do valor revisado preserva filed do restatement
                _fact("2023-07-01", "2023-09-30", 57.0e9, form="10-Q", filed="2025-10-30", accn="msft-2023q3-rest-rep"),
            ]
        },
    )
    specs = [TagSpec(1, "us-gaap", "Revenues", "USD")]
    q_map, audit_list = normalize_concept_from_companyfacts(
        cf,
        ticker="MSFT",
        cik="0000789019",
        conceito="receita_total",
        tag_specs=specs,
        tipo_fluxo="FLUXO_TRIMESTRAL",
        derivar_q4=False,
        min_periodo="2020Q1",
    )

    # Autoritativo em q_map é o restatement mais recente com o filed mais antigo desse valor
    assert q_map["2023Q3"].valor == pytest.approx(57.0e9)
    assert q_map["2023Q3"].filed_at == "2024-10-30"

    # Vintage pré-restatement precisa ser preservado para persistência em fatos_edgar
    q_vintages = [f for f in audit_list if f.tipo_periodo == "Q" and f.periodo == "2023Q3"]
    assert len(q_vintages) == 1
    assert q_vintages[0].valor == pytest.approx(56.5e9)
    assert q_vintages[0].filed_at == "2023-10-24"

    db_file = tmp_path / "b1_3_pit.db"
    conn = init_db(db_path=db_file)
    try:
        all_facts = list(q_map.values()) + list(audit_list)
        ins, _ = insert_edgar_facts(conn, all_facts)
        assert ins == 2

        # Antes do filing original: nada visível
        pre = pit_select_financeiro(conn, "2023-10-23", tickers=["MSFT"], conceitos=["receita_total"])
        assert pre == []

        # Entre filing original e restatement: retorna valor original
        mid = pit_select_financeiro(conn, "2024-05-01", tickers=["MSFT"], conceitos=["receita_total"])
        assert len(mid) == 1
        assert mid[0]["valor"] == pytest.approx(56.5e9)
        assert mid[0]["data_publicacao"] == "2023-10-24"

        # Após restatement: retorna valor revisado
        post = pit_select_financeiro(conn, "2024-11-01", tickers=["MSFT"], conceitos=["receita_total"])
        assert len(post) == 1
        assert post[0]["valor"] == pytest.approx(57.0e9)
        assert post[0]["data_publicacao"] == "2024-10-30"

        # View atual deve refletir o valor revisado mais recente
        atual = conn.execute(
            "SELECT valor, filed_at FROM vw_fatos_edgar_atuais WHERE ticker='MSFT' AND conceito='receita_total' AND frame_calendario='CY2023Q3'"
        ).fetchone()
        assert atual is not None
        assert float(atual["valor"]) == pytest.approx(57.0e9)

        # Recoletar filing antigo com coletado_em mais novo NÃO pode sobrescrever revisão posterior em PIT
        conn.execute(
            """
            INSERT INTO fatos_edgar (
                ticker, cik, conceito, frame_calendario, ano_calendario, trimestre_calendario,
                tipo_periodo, data_inicio, data_fim, valor, unidade, moeda, taxonomia, tag_xbrl,
                form_sec, accession_number, filed_at, derivado, formula_derivacao,
                classe_dado, in_sample, run_id, coletado_em
            ) VALUES (
                'MSFT', '0000789019', 'receita_total', 'CY2023Q3', 2023, 3,
                'Q', '2023-07-01', '2023-09-30', 56500000000.0, 'USD', 'USD', 'us-gaap', 'Revenues',
                '10-Q', 'msft-2023q3-orig-recollected', '2023-10-24', 0, NULL,
                'A', 1, NULL, '2026-12-31T23:59:59Z'
            )
            """
        )
        conn.commit()
        post_after_recollect = pit_select_financeiro(conn, "2024-11-01", tickers=["MSFT"], conceitos=["receita_total"])
        assert len(post_after_recollect) == 1
        assert post_after_recollect[0]["valor"] == pytest.approx(57.0e9)
        assert post_after_recollect[0]["data_publicacao"] == "2024-10-30"

        # Parte 2: manual_inputs.yaml MSFT 2023Q3 / 2024Q1 / 2024Q2 original vs recast (2024-10-30)
        sync_manual_inputs_with_fx(conn, log_missing_fx=False)
        pre_recast = {
            r["periodo"]: r
            for r in pit_select_financeiro(conn, "2024-08-15", tickers=["MSFT"], conceitos=["receita_nuvem"])
        }
        assert pre_recast["2023Q3"]["valor"] == pytest.approx(31.8e9)
        assert pre_recast["2023Q3"]["data_publicacao"] == "2023-10-24"
        assert pre_recast["2024Q1"]["valor"] == pytest.approx(35.1e9)
        assert pre_recast["2024Q1"]["data_publicacao"] == "2024-04-25"
        assert pre_recast["2024Q2"]["valor"] == pytest.approx(36.8e9)
        assert pre_recast["2024Q2"]["data_publicacao"] == "2024-07-30"

        post_recast = {
            r["periodo"]: r
            for r in pit_select_financeiro(conn, "2024-11-01", tickers=["MSFT"], conceitos=["receita_nuvem"])
        }
        assert post_recast["2023Q3"]["valor"] == pytest.approx(31.9e9)
        assert post_recast["2023Q3"]["data_publicacao"] == "2024-10-30"
        assert post_recast["2024Q1"]["valor"] == pytest.approx(35.2e9)
        assert post_recast["2024Q1"]["data_publicacao"] == "2024-10-30"
        assert post_recast["2024Q2"]["valor"] == pytest.approx(36.9e9)
        assert post_recast["2024Q2"]["data_publicacao"] == "2024-10-30"
    finally:
        conn.close()
