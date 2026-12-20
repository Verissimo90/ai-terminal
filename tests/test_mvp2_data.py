"""Testes 100% offline do Bloco 3A do MVP 2 (FRED FX/PPI, EDGAR cadeia, DIO_TTM, P4.4, calendários deslocados e manual_inputs)."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from terminal.cli import build_parser
from terminal.db import init_db, pit_select_financeiro
from terminal.ingest.edgar import (
    format_cik10,
    ingest_all_edgar_issuers,
    summarize_hyperscalers_edgar,
    summarize_semis_dio,
)
from terminal.ingest.fred import (
    convert_period_value_to_usd,
    ingest_fred_data,
    parse_fred_csv_observations,
    parse_fred_json_observations,
    summarize_fred_series,
)
from terminal.ingest.manual import ingest_manual_inputs, validate_manual_inputs_payload
from terminal.normalize.calendar import (
    CalendarizationError,
    detect_quarter_sequence_gaps,
    map_end_date_to_calendar_quarter,
    validate_shifted_fiscal_end,
)
from terminal.normalize.fundamentals import (
    compute_big4_consolidated_ttm,
    compute_issuer_ttm_dataframe,
)


def _fact(
    start: str | None,
    end: str,
    val: float,
    *,
    form: str = "10-Q",
    filed: str = "2024-05-01",
    accn: str = "0000000001-24-000001",
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "end": end,
        "val": val,
        "form": form,
        "filed": filed,
        "accn": accn,
    }
    if start is not None:
        item["start"] = start
    return item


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


def _build_semi_companyfacts(
    name: str,
    *,
    cogs_2020_q: list[float],
    cogs_2021_q: list[float],
    inv_2020_q4: float,
    inv_2021_q4: float,
    inv_other: float = 400e6,
) -> dict[str, Any]:
    """Cria fixture sintética de 2 anos (2020-2021) para semicondutores com COGS + InventoryNet."""
    rev: list[dict[str, Any]] = []
    cogs: list[dict[str, Any]] = []
    gp: list[dict[str, Any]] = []
    opinc: list[dict[str, Any]] = []
    cfo: list[dict[str, Any]] = []
    capex: list[dict[str, Any]] = []
    inv: list[dict[str, Any]] = []

    for yr, q_cogs, inv_q4 in ((2020, cogs_2020_q, inv_2020_q4), (2021, cogs_2021_q, inv_2021_q4)):
        q_dates = [
            (f"{yr}-01-01", f"{yr}-03-31", f"{yr}-04-28", "10-Q", f"acc-{yr}-q1"),
            (f"{yr}-04-01", f"{yr}-06-30", f"{yr}-07-28", "10-Q", f"acc-{yr}-q2"),
            (f"{yr}-07-01", f"{yr}-09-30", f"{yr}-10-28", "10-Q", f"acc-{yr}-q3"),
            (f"{yr}-10-01", f"{yr}-12-31", f"{yr + 1}-02-15", "10-K", f"acc-{yr}-fy"),
        ]
        q_rev = [c * 2.5 for c in q_cogs]
        q_gp = [r - c for r, c in zip(q_rev, q_cogs)]
        q_op = [g * 0.6 for g in q_gp]
        q_cfo = [r * 0.35 for r in q_rev]
        q_capex = [r * 0.08 for r in q_rev]
        q_inv = [inv_other, inv_other, inv_other, inv_q4]

        for qi in range(4):
            s, e, filed, form, accn = q_dates[qi]
            inv.append(_fact(None, e, q_inv[qi], form=form, filed=filed, accn=accn))
            if qi < 3:
                rev.append(_fact(s, e, q_rev[qi], form=form, filed=filed, accn=accn))
                cogs.append(_fact(s, e, q_cogs[qi], form=form, filed=filed, accn=accn))
                gp.append(_fact(s, e, q_gp[qi], form=form, filed=filed, accn=accn))
                opinc.append(_fact(s, e, q_op[qi], form=form, filed=filed, accn=accn))

        fy_s, fy_e, fy_filed, fy_form, fy_accn = f"{yr}-01-01", f"{yr}-12-31", f"{yr + 1}-02-15", "10-K", f"acc-{yr}-fy"
        rev.append(_fact(fy_s, fy_e, sum(q_rev), form=fy_form, filed=fy_filed, accn=fy_accn))
        cogs.append(_fact(fy_s, fy_e, sum(q_cogs), form=fy_form, filed=fy_filed, accn=fy_accn))
        gp.append(_fact(fy_s, fy_e, sum(q_gp), form=fy_form, filed=fy_filed, accn=fy_accn))
        opinc.append(_fact(fy_s, fy_e, sum(q_op), form=fy_form, filed=fy_filed, accn=fy_accn))

        ytd_specs = [
            (f"{yr}-01-01", f"{yr}-03-31", 1, f"{yr}-04-28", "10-Q", f"acc-{yr}-q1"),
            (f"{yr}-01-01", f"{yr}-06-30", 2, f"{yr}-07-28", "10-Q", f"acc-{yr}-q2"),
            (f"{yr}-01-01", f"{yr}-09-30", 3, f"{yr}-10-28", "10-Q", f"acc-{yr}-q3"),
            (f"{yr}-01-01", f"{yr}-12-31", 4, f"{yr + 1}-02-15", "10-K", f"acc-{yr}-fy"),
        ]
        for s, e, k, filed, form, accn in ytd_specs:
            cfo.append(_fact(s, e, sum(q_cfo[:k]), form=form, filed=filed, accn=accn))
            capex.append(_fact(s, e, sum(q_capex[:k]), form=form, filed=filed, accn=accn))

    return _make_companyfacts(
        name,
        {
            "Revenues": rev,
            "CostOfRevenue": cogs,
            "GrossProfit": gp,
            "OperatingIncomeLoss": opinc,
            "NetCashProvidedByUsedInOperatingActivities": cfo,
            "PaymentsToAcquirePropertyPlantAndEquipment": capex,
            "InventoryNet": inv,
        },
    )


def _build_big4_debt_companyfacts(
    name: str,
    *,
    capex_q: float,
    lease_q: float,
    debt_iss_q: list[float] | None,
    debt_rep_q: list[float] | None,
    omit_q1_debt_iss: bool = False,
) -> dict[str, Any]:
    """Cria fixture Big4 de 2020-2021 com emissão e pagamento de dívida para testar P4.4."""
    rev: list[dict[str, Any]] = []
    gp: list[dict[str, Any]] = []
    opinc: list[dict[str, Any]] = []
    cfo: list[dict[str, Any]] = []
    capex: list[dict[str, Any]] = []
    lease: list[dict[str, Any]] = []
    da: list[dict[str, Any]] = []
    iss: list[dict[str, Any]] = []
    rep: list[dict[str, Any]] = []

    for yr in (2020, 2021):
        ytd_specs = [
            (f"{yr}-01-01", f"{yr}-03-31", 1, f"{yr}-04-28", "10-Q", f"acc-{yr}-q1"),
            (f"{yr}-01-01", f"{yr}-06-30", 2, f"{yr}-07-28", "10-Q", f"acc-{yr}-q2"),
            (f"{yr}-01-01", f"{yr}-09-30", 3, f"{yr}-10-28", "10-Q", f"acc-{yr}-q3"),
            (f"{yr}-01-01", f"{yr}-12-31", 4, f"{yr + 1}-02-05", "10-K", f"acc-{yr}-fy"),
        ]
        q_dates = [
            (f"{yr}-01-01", f"{yr}-03-31", f"{yr}-04-28", "10-Q", f"acc-{yr}-q1"),
            (f"{yr}-04-01", f"{yr}-06-30", f"{yr}-07-28", "10-Q", f"acc-{yr}-q2"),
            (f"{yr}-07-01", f"{yr}-09-30", f"{yr}-10-28", "10-Q", f"acc-{yr}-q3"),
        ]
        for s, e, filed, form, accn in q_dates:
            rev.append(_fact(s, e, 50e9, form=form, filed=filed, accn=accn))
            gp.append(_fact(s, e, 30e9, form=form, filed=filed, accn=accn))
            opinc.append(_fact(s, e, 20e9, form=form, filed=filed, accn=accn))
        rev.append(_fact(f"{yr}-01-01", f"{yr}-12-31", 200e9, form="10-K", filed=f"{yr + 1}-02-05", accn=f"acc-{yr}-fy"))
        gp.append(_fact(f"{yr}-01-01", f"{yr}-12-31", 120e9, form="10-K", filed=f"{yr + 1}-02-05", accn=f"acc-{yr}-fy"))
        opinc.append(_fact(f"{yr}-01-01", f"{yr}-12-31", 80e9, form="10-K", filed=f"{yr + 1}-02-05", accn=f"acc-{yr}-fy"))

        for s, e, k, filed, form, accn in ytd_specs:
            cfo.append(_fact(s, e, 15e9 * k, form=form, filed=filed, accn=accn))
            capex.append(_fact(s, e, capex_q * k, form=form, filed=filed, accn=accn))
            if lease_q > 0:
                lease.append(_fact(s, e, lease_q * k, form=form, filed=filed, accn=accn))
            da.append(_fact(s, e, 4e9 * k, form=form, filed=filed, accn=accn))
            if debt_iss_q is not None:
                if not (omit_q1_debt_iss and k == 1):
                    iss.append(_fact(s, e, sum(debt_iss_q[:k]), form=form, filed=filed, accn=accn))
            if debt_rep_q is not None:
                rep.append(_fact(s, e, sum(debt_rep_q[:k]), form=form, filed=filed, accn=accn))

    tags: dict[str, list[dict[str, Any]]] = {
        "Revenues": rev,
        "GrossProfit": gp,
        "OperatingIncomeLoss": opinc,
        "NetCashProvidedByUsedInOperatingActivities": cfo,
        "PaymentsToAcquirePropertyPlantAndEquipment": capex,
        "DepreciationDepletionAndAmortization": da,
    }
    if lease_q > 0:
        tags["RightOfUseAssetObtainedInExchangeForFinanceLeaseLiability"] = lease
    if debt_iss_q is not None:
        tags["ProceedsFromIssuanceOfLongTermDebt"] = iss
    if debt_rep_q is not None:
        tags["RepaymentsOfLongTermDebt"] = rep
    return _make_companyfacts(name, tags)


def test_1_fred_fx_conversion_media_fluxo_fim_saldo_and_idempotency(tmp_path: Path) -> None:
    """Testa ingestão FRED, parsers CSV/JSON, conversão FX TWD/EUR (fluxo=média, saldo=fim) e idempotência."""
    # Valida parsers bruto CSV e JSON (ignorando '.' e datas anteriores a start_date)
    sample_csv = "observation_date,DEXTAUS\n2019-12-31,30.10\n2025-10-01,31.0\n2025-11-15,.\n2025-12-31,33.0\n"
    parsed_csv = parse_fred_csv_observations(sample_csv, start_date="2020-01-01")
    assert parsed_csv == [("2025-10-01", 31.0), ("2025-12-31", 33.0)]

    sample_json = {
        "observations": [
            {"date": "2019-12-31", "value": "1.12"},
            {"date": "2025-10-01", "value": "1.08"},
            {"date": "2025-11-01", "value": "."},
            {"date": "2025-12-31", "value": "1.12"},
        ]
    }
    parsed_json = parse_fred_json_observations(sample_json, start_date="2020-01-01")
    assert parsed_json == [("2025-10-01", 1.08), ("2025-12-31", 1.12)]

    conn = init_db(db_path=tmp_path / "fred_fx.db")
    cache_dir = tmp_path / "cache_fred"
    fixtures = {
        # Q4 2025 TWD: média = (31.0 + 32.0 + 33.0) / 3 = 32.0; fim de período = 33.0
        # Dez 2025 TWD: média = (32.5 + 33.5) / 2 = 33.0; fim de período = 33.5
        "DEXTAUS": [
            ("2025-10-15", 31.0),
            ("2025-11-15", 32.0),
            ("2025-12-10", 32.5),
            ("2025-12-31", 33.5),
        ],
        # Q4 2025 EUR: média = (1.06 + 1.10 + 1.14) / 3 = 1.10; fim de período = 1.14
        "DEXUSEU": [
            ("2025-10-15", 1.06),
            ("2025-11-15", 1.10),
            ("2025-12-31", 1.14),
        ],
        "PCU335311335311": [
            ("2020-01-01", 230.0),
            ("2025-11-01", 395.2),
            ("2025-12-01", 398.4),
        ],
    }

    def fake_fetcher(series_id: str, start_date: str) -> list[tuple[str, float]]:
        if series_id not in fixtures:
            raise RuntimeError(f"Série indisponível: {series_id}")
        return [(d, v) for d, v in fixtures[series_id] if d >= start_date]

    try:
        rep1 = ingest_fred_data(
            conn,
            start_date="2020-01-01",
            cache_dir=cache_dir,
            series_fetcher=fake_fetcher,
            tipo_execucao="TESTE",
        )
        assert rep1["status"] == "SUCESSO"
        assert rep1["registros_inseridos"] == 10
        assert rep1["registros_ignorados"] == 0
        # Fallback da candidata primária PCU3353113353111 -> PCU335311335311 funcionou
        assert rep1["macro_ppi"]["serie_id"] == "PCU335311335311"
        assert rep1["macro_ppi"]["fallback_usado"] is True

        # Cache bruto gravado em cache/fred/
        assert (cache_dir / "DEXTAUS.csv").exists()
        assert (cache_dir / "DEXUSEU.csv").exists()
        assert (cache_dir / "PCU335311335311.csv").exists()

        # Segunda execução é 100% idempotente
        rep2 = ingest_fred_data(
            conn,
            start_date="2020-01-01",
            cache_dir=cache_dir,
            series_fetcher=fake_fetcher,
            tipo_execucao="TESTE",
        )
        assert rep2["status"] == "SUCESSO"
        assert rep2["registros_inseridos"] == 0
        assert rep2["registros_ignorados"] == 10

        # TWD Fluxo (2025Q4): divide pela média do trimestre ((31 + 32 + 32.5 + 33.5)/4 = 32.25)
        twd_fluxo = convert_period_value_to_usd(conn, 322_500.0, "TWD", "2025Q4", tipo_valor="FLUXO")
        assert twd_fluxo is not None
        assert twd_fluxo.fx_serie == "DEXTAUS"
        assert twd_fluxo.fx_operacao == "DIVIDIR"
        assert twd_fluxo.fx_agregacao == "MEDIA_PERIODO"
        assert twd_fluxo.fx_taxa == pytest.approx(32.25)
        assert twd_fluxo.valor_usd == pytest.approx(10_000.0)

        # TWD Saldo (2025Q4): divide pelo fim do período (33.5)
        twd_saldo = convert_period_value_to_usd(conn, 335_000.0, "TWD", "2025Q4", tipo_valor="SALDO")
        assert twd_saldo is not None
        assert twd_saldo.fx_serie == "DEXTAUS"
        assert twd_saldo.fx_operacao == "DIVIDIR"
        assert twd_saldo.fx_agregacao == "FIM_PERIODO"
        assert twd_saldo.fx_taxa == pytest.approx(33.5)
        assert twd_saldo.valor_usd == pytest.approx(10_000.0)

        # TSMC receita mensal TWD (2025-12): divide pela média mensal ((32.5 + 33.5)/2 = 33.0)
        tsmc_m = convert_period_value_to_usd(conn, 330_000.0, "TWD", "2025-12", tipo_valor="FLUXO")
        assert tsmc_m is not None
        assert tsmc_m.fx_taxa == pytest.approx(33.0)
        assert tsmc_m.valor_usd == pytest.approx(10_000.0)

        # EUR Fluxo (2025Q4): multiplica pela média (1.10)
        eur_fluxo = convert_period_value_to_usd(conn, 10_000.0, "EUR", "2025Q4", tipo_valor="FLUXO")
        assert eur_fluxo is not None
        assert eur_fluxo.fx_serie == "DEXUSEU"
        assert eur_fluxo.fx_operacao == "MULTIPLICAR"
        assert eur_fluxo.fx_agregacao == "MEDIA_PERIODO"
        assert eur_fluxo.fx_taxa == pytest.approx(1.10)
        assert eur_fluxo.valor_usd == pytest.approx(11_000.0)

        # EUR Saldo (2025Q4): multiplica pelo fim de período (1.14)
        eur_saldo = convert_period_value_to_usd(conn, 10_000.0, "EUR", "2025Q4", tipo_valor="SALDO")
        assert eur_saldo is not None
        assert eur_saldo.fx_agregacao == "FIM_PERIODO"
        assert eur_saldo.fx_taxa == pytest.approx(1.14)
        assert eur_saldo.valor_usd == pytest.approx(11_400.0)

        # Resumo FRED cobre DEXTAUS, DEXUSEU e PPI
        resumo = summarize_fred_series(conn)
        assert {r["serie"] for r in resumo} == {"DEXTAUS", "DEXUSEU", "PCU335311335311"}
    finally:
        conn.close()


def test_2_p2_4_dio_ttm_and_dio_ttm_yoy(tmp_path: Path) -> None:
    """Testa P2.4 (DIO_TTM) = (Inventory / COGS_TTM) * 365 e DIO_TTM_YoY para NVDA, AMD, MU e AVGO."""
    conn = init_db(db_path=tmp_path / "semis_dio.db")
    cache_dir = tmp_path / "cache_edgar"

    # NVDA: 2020 COGS_TTM = 3650M, Inv_2020Q4 = 800M -> DIO_2020Q4 = 80.0 dias
    #       2021 COGS_TTM = 7300M, Inv_2021Q4 = 2000M -> DIO_2021Q4 = 100.0 dias
    #       DIO_TTM_YoY = (100 / 80) - 1 = +0.25 (+25.0%), delta = +20.0 dias
    fixtures = {
        format_cik10("0001045810"): _build_semi_companyfacts(
            "NVDA",
            cogs_2020_q=[912.5e6, 912.5e6, 912.5e6, 912.5e6],
            cogs_2021_q=[1825e6, 1825e6, 1825e6, 1825e6],
            inv_2020_q4=800e6,
            inv_2021_q4=2000e6,
        ),
        # AMD: 2020 DIO = 100 dias, 2021 DIO = 90 dias -> YoY = -10% (-10 dias)
        format_cik10("0000002488"): _build_semi_companyfacts(
            "AMD",
            cogs_2020_q=[912.5e6] * 4,
            cogs_2021_q=[912.5e6] * 4,
            inv_2020_q4=1000e6,
            inv_2021_q4=900e6,
        ),
        format_cik10("0000723125"): _build_semi_companyfacts(
            "MU",
            cogs_2020_q=[1825e6] * 4,
            cogs_2021_q=[1825e6] * 4,
            inv_2020_q4=2400e6,
            inv_2021_q4=3000e6,
        ),
        format_cik10("0001730168"): _build_semi_companyfacts(
            "AVGO",
            cogs_2020_q=[912.5e6] * 4,
            cogs_2021_q=[912.5e6] * 4,
            inv_2020_q4=600e6,
            inv_2021_q4=720e6,
        ),
    }

    try:
        rep = ingest_all_edgar_issuers(
            conn,
            tickers=("NVDA", "AMD", "MU", "AVGO"),
            cache_dir=cache_dir,
            facts_fetcher=lambda cik10: fixtures[cik10],
            min_extract_periodo="2020Q1",
            min_display_periodo="2021Q1",
        )
        assert rep["status"] == "SUCESSO"
        assert set(rep["emissores_ok"]) == {"NVDA", "AMD", "MU", "AVGO"}

        semis = {r["ticker"]: r for r in summarize_semis_dio(conn, min_periodo="2021Q1")}
        assert semis["NVDA"]["ultimo_trimestre"] == "2021Q4"
        assert semis["NVDA"]["DIO_TTM_dias"] == pytest.approx(100.0, rel=1e-4)
        assert semis["NVDA"]["DIO_TTM_YoY_pct"] == pytest.approx(25.0, rel=1e-4)
        assert semis["NVDA"]["DIO_TTM_YoY_dias"] == pytest.approx(20.0, rel=1e-4)

        assert semis["AMD"]["DIO_TTM_dias"] == pytest.approx(90.0, rel=1e-4)
        assert semis["AMD"]["DIO_TTM_YoY_pct"] == pytest.approx(-10.0, rel=1e-4)
        assert semis["AMD"]["DIO_TTM_YoY_dias"] == pytest.approx(-10.0, rel=1e-4)

        assert semis["MU"]["DIO_TTM_dias"] == pytest.approx(150.0, rel=1e-4)
        assert semis["AVGO"]["DIO_TTM_dias"] == pytest.approx(72.0, rel=1e-4)

        # KPIs P2.4 e P2.4_YOY persistidos em kpi_valores
        p24_nvda = conn.execute(
            "SELECT valor FROM kpi_valores WHERE kpi_id = 'P2.4' AND entidade = 'NVDA' AND periodo = '2021Q4'"
        ).fetchone()
        p24_yoy_nvda = conn.execute(
            "SELECT valor FROM kpi_valores WHERE kpi_id = 'P2.4_YOY' AND entidade = 'NVDA' AND periodo = '2021Q4'"
        ).fetchone()
        assert p24_nvda is not None and p24_nvda["valor"] == pytest.approx(100.0)
        assert p24_yoy_nvda is not None and p24_yoy_nvda["valor"] == pytest.approx(0.25)

        # Segunda execução é 100% idempotente
        rep2 = ingest_all_edgar_issuers(
            conn,
            tickers=("NVDA", "AMD", "MU", "AVGO"),
            cache_dir=cache_dir,
            facts_fetcher=lambda cik10: fixtures[cik10],
            min_extract_periodo="2020Q1",
            min_display_periodo="2021Q1",
        )
        assert rep2["registros_inseridos"] == 0
        assert rep2["kpis_inseridos"] == 0
    finally:
        conn.close()


def test_3_p4_4_net_debt_issuance_over_capex_and_missing_component_logging(tmp_path: Path) -> None:
    """Testa P4.4 = (Divida_emissao_TTM - Divida_pagamento_TTM) / CAPEX_total_TTM nos Big4 + BIG4."""
    conn = init_db(db_path=tmp_path / "big4_p44.db")
    cache_dir = tmp_path / "cache_edgar"

    # MSFT: CAPEX_total_TTM = 4*(10+2)=48B; Iss_TTM = 4B; Rep_TTM = 10B -> Net = -6B -> P4.4 = -6/48 = -0.125
    # AMZN: CAPEX_total_TTM = 4*(20+5)=100B; Iss_TTM = 40B; Rep_TTM = 10B -> Net = +30B -> P4.4 = +0.30
    # GOOGL: CAPEX_total_TTM = 4*(15+0)=60B; Iss_TTM = 24B; Rep_TTM = 6B -> Net = +18B -> P4.4 = +0.30
    # META: CAPEX_total_TTM = 4*(10+0)=40B; Q1 iss omitido (0), Q2=8B, Q3=0, Q4=4B -> Iss_TTM=12B; Rep ausente (0) -> Net=+12B -> P4.4=+0.30
    # BIG4: CAPEX_total_TTM = 248B; Net_TTM = -6 + 30 + 18 + 12 = +54B -> P4.4 = 54/248
    fixtures = {
        format_cik10("0000789019"): _build_big4_debt_companyfacts(
            "MSFT", capex_q=10e9, lease_q=2e9, debt_iss_q=[1e9, 1e9, 1e9, 1e9], debt_rep_q=[2.5e9] * 4
        ),
        format_cik10("0001018724"): _build_big4_debt_companyfacts(
            "AMZN", capex_q=20e9, lease_q=5e9, debt_iss_q=[10e9] * 4, debt_rep_q=[2.5e9] * 4
        ),
        format_cik10("0001652044"): _build_big4_debt_companyfacts(
            "GOOGL", capex_q=15e9, lease_q=0.0, debt_iss_q=[6e9] * 4, debt_rep_q=[1.5e9] * 4
        ),
        format_cik10("0001326801"): _build_big4_debt_companyfacts(
            "META",
            capex_q=10e9,
            lease_q=0.0,
            debt_iss_q=[0.0, 8e9, 0.0, 4e9],
            debt_rep_q=None,
            omit_q1_debt_iss=True,
        ),
    }

    try:
        rep = ingest_all_edgar_issuers(
            conn,
            tickers=("MSFT", "AMZN", "GOOGL", "META"),
            cache_dir=cache_dir,
            facts_fetcher=lambda cik10: fixtures[cik10],
            min_extract_periodo="2020Q1",
            min_display_periodo="2021Q1",
        )
        assert rep["status"] == "SUCESSO"

        resumo = {r["entidade"]: r for r in summarize_hyperscalers_edgar(conn, min_periodo="2021Q1")}
        assert resumo["MSFT"]["P4_4"] == pytest.approx(-6.0 / 48.0, abs=1e-4)
        assert resumo["AMZN"]["P4_4"] == pytest.approx(30.0 / 100.0, abs=1e-4)
        assert resumo["GOOGL"]["P4_4"] == pytest.approx(18.0 / 60.0, abs=1e-4)
        assert resumo["META"]["Divida_emissao_TTM_usd_bi"] == pytest.approx(12.0, abs=1e-2)
        assert resumo["META"]["Divida_pagamento_TTM_usd_bi"] == pytest.approx(0.0, abs=1e-2)
        assert resumo["META"]["P4_4"] == pytest.approx(12.0 / 40.0, abs=1e-4)
        assert resumo["BIG4"]["Divida_liquida_TTM_usd_bi"] == pytest.approx(54.0, abs=1e-2)
        assert resumo["BIG4"]["P4_4"] == pytest.approx(54.0 / 248.0, abs=1e-4)

        # Componente ausente em META (amortizacao_divida e Q1 de emissao_divida) documentado em qualidade_dados_log
        meta_notes = conn.execute(
            "SELECT regra, severidade FROM qualidade_dados_log WHERE chave_entidade = 'META'"
        ).fetchall()
        regras = {r["regra"]: r["severidade"] for r in meta_notes}
        assert regras.get("DIVIDA_PAGAMENTO_AUSENTE_ASSUMIDO_ZERO") == "ALERTA"
        assert "DIVIDA_EMISSAO_AUSENTE_ASSUMIDO_ZERO" in regras

        # KPI P4.4 gravado em kpi_valores para BIG4
        p44_big4 = conn.execute(
            "SELECT valor FROM kpi_valores WHERE kpi_id = 'P4.4' AND entidade = 'BIG4' AND periodo = '2021Q4'"
        ).fetchone()
        assert p44_big4 is not None
        assert p44_big4["valor"] == pytest.approx(54.0 / 248.0, rel=1e-5)
    finally:
        conn.close()


def test_4_shifted_fiscal_years_calendarization_and_gap_detection() -> None:
    """Valida calendarização (desvio_dias <= 45) para NVDA, CRM, SNOW, CRWD, ORCL, MSFT, PANW, MU e AVGO."""
    cases = [
        # Janeiro -> Q4 do ano anterior
        ("NVDA", "2025-01-26", "2024Q4", 26),
        ("CRM", "2025-01-31", "2024Q4", 31),
        ("SNOW", "2025-01-31", "2024Q4", 31),
        ("CRWD", "2025-01-31", "2024Q4", 31),
        # Maio -> Q2
        ("ORCL", "2025-05-31", "2025Q2", 30),
        # Junho -> Q2
        ("MSFT", "2025-06-30", "2025Q2", 0),
        # Julho -> Q2
        ("PANW", "2025-07-31", "2025Q2", 31),
        # Agosto/início set (52/53 semanas) -> Q3
        ("MU", "2024-08-29", "2024Q3", 32),
        ("MU", "2025-08-28", "2025Q3", 33),
        # Outubro/Novembro (52/53 semanas) -> Q3
        ("AVGO", "2024-11-03", "2024Q3", 34),
        ("AVGO", "2025-11-02", "2025Q3", 33),
    ]
    for ticker, end_str, expected_q, expected_dev in cases:
        cq = validate_shifted_fiscal_end(ticker, end_str, is_fiscal_year_end=True, max_desvio_dias=45)
        assert cq.periodo == expected_q, f"{ticker} {end_str}: esperado {expected_q}, obtido {cq.periodo}"
        assert cq.desvio_dias == expected_dev
        assert cq.desvio_dias <= 45

    # Trimestres intermediários de ORCL (ago->Q3, nov->Q4, fev->Q1, mai->Q2) e AVGO (fev->Q4, mai->Q1, ago->Q2, nov->Q3)
    assert map_end_date_to_calendar_quarter("2025-08-31").periodo == "2025Q3"
    assert map_end_date_to_calendar_quarter("2025-11-30").periodo == "2025Q4"
    assert map_end_date_to_calendar_quarter("2026-02-28").periodo == "2026Q1"
    assert map_end_date_to_calendar_quarter("2025-02-02").periodo == "2024Q4"
    assert map_end_date_to_calendar_quarter("2025-05-04").periodo == "2025Q1"
    assert map_end_date_to_calendar_quarter("2025-08-03").periodo == "2025Q2"

    # Data fora de tolerância (> 45 dias) deve falhar explicitamente
    with pytest.raises(CalendarizationError):
        map_end_date_to_calendar_quarter(date(2025, 8, 15), max_desvio_dias=45)

    # Detecção de lacunas internas (nunca interpolar)
    assert detect_quarter_sequence_gaps(["2023Q1", "2023Q2", "2023Q4", "2024Q2"]) == ["2023Q3", "2024Q1"]
    assert detect_quarter_sequence_gaps(["2024Q1", "2024Q2", "2024Q3"]) == []


def test_5_manual_inputs_fx_audit_empty_yaml_idempotency_and_edgar_precedence(tmp_path: Path) -> None:
    """Testa manual_inputs.yaml vazio, conversão FX auditável, idempotência e precedência EDGAR > MANUAL."""
    conn = init_db(db_path=tmp_path / "manual_mvp2.db")
    try:
        # 1. Execução limpa com manual_inputs.yaml totalmente vazio (0 linhas, sem erro)
        empty_yaml = tmp_path / "manual_empty.yaml"
        empty_yaml.write_text(
            yaml.safe_dump(
                {
                    "versao": "1.1",
                    "receita_nuvem_trimestral": [],
                    "rpo_backlog_trimestral": [],
                    "emissores_estrangeiros_3_campos": [],
                    "tsmc_receita_mensal": [],
                    "arr_ciberseguranca": [],
                    "arr_privados": [],
                    "vida_util_servidores": [],
                    "flags_circularidade": [],
                    "p1_benchmarks": [],
                    "p2_leiloes_pjm": [],
                    "p6_ifr_robotica": [],
                }
            ),
            encoding="utf-8",
        )
        rep_empty = ingest_manual_inputs(conn, manual_inputs_path=empty_yaml, tipo_execucao="TESTE")
        assert rep_empty["status"] == "SUCESSO"
        assert rep_empty["registros_inseridos"] == 0

        # 2. Popula fx_series via FRED sintético para conversão automática
        fx_fixtures = {
            "DEXTAUS": [
                ("2025-10-15", 31.0),
                ("2025-11-15", 32.0),
                ("2025-12-15", 32.5),
                ("2025-12-31", 33.5),
            ],
            "DEXUSEU": [
                ("2025-10-15", 1.06),
                ("2025-11-15", 1.10),
                ("2025-12-31", 1.14),
            ],
            "PCU335311335311": [("2025-12-01", 398.0)],
        }
        ingest_fred_data(
            conn,
            cache_dir=tmp_path / "cache_fred",
            series_fetcher=lambda sid, _sd: fx_fixtures[sid],
            ppi_series_candidates=("PCU335311335311",),
            tipo_execucao="TESTE",
        )

        # 3. manual_inputs.yaml com TSM (TWD fluxo + saldo), ASML (EUR fluxo), TSMC mensal (TWD) e MSFT RPO (USD)
        filled_yaml = tmp_path / "manual_filled.yaml"
        filled_yaml.write_text(
            yaml.safe_dump(
                {
                    "versao": "1.1",
                    "emissores_estrangeiros_3_campos": [
                        {
                            "ticker": "TSM",
                            "periodo": "2025Q4",
                            "moeda": "TWD",
                            "receita": 322_500_000_000,
                            "GrossProfit": 161_250_000_000,
                            "estoques": 33_500_000_000,
                            "classe_dado": "A",
                            "in_sample": True,
                            "fonte": "TSMC Q4 Release",
                            "data_publicacao": "2026-01-16",
                        },
                        {
                            "ticker": "ASML",
                            "periodo": "2025Q4",
                            "moeda": "EUR",
                            "receita": 10_000_000_000,
                            "GrossProfit": 5_000_000_000,
                            "classe_dado": "A",
                            "in_sample": True,
                            "fonte": "ASML Q4 Release",
                            "data_publicacao": "2026-01-29",
                        },
                    ],
                    "tsmc_receita_mensal": [
                        {
                            "periodo": "2025-12",
                            "valor_twd": 330_000_000_000,
                            "classe_dado": "A",
                            "in_sample": True,
                            "fonte": "TSMC Monthly IR",
                            "data_publicacao": "2026-01-10",
                        }
                    ],
                    "rpo_backlog_trimestral": [
                        {
                            "ticker": "MSFT",
                            "metrica": "RPO_TOTAL",
                            "periodo": "2025Q4",
                            "valor_usd": 295_000_000_000,
                            "classe_dado": "A",
                            "in_sample": True,
                            "fonte": "MSFT Release",
                            "data_publicacao": "2026-01-28",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        rep1 = ingest_manual_inputs(conn, manual_inputs_path=filled_yaml, tipo_execucao="TESTE")
        assert rep1["status"] == "SUCESSO"
        assert rep1["inputs_manuais"] == 7  # TSM(3) + ASML(2) + TSMC mensal(1) + MSFT RPO(1)
        assert rep1["fx_convertidos"] == 6
        assert rep1["fx_pendentes"] == 0

        # Idempotência na segunda execução
        rep2 = ingest_manual_inputs(conn, manual_inputs_path=filled_yaml, tipo_execucao="TESTE")
        assert rep2["inputs_manuais"] == 0
        assert rep2["inputs_manuais_ignorados"] == 7

        # Verifica colunas auditáveis fx_serie, fx_operacao, fx_taxa e fx_agregacao
        tsm_rev = conn.execute(
            "SELECT valor_usd, fx_serie, fx_operacao, fx_taxa, fx_agregacao FROM inputs_manuais "
            "WHERE entidade = 'TSM' AND metrica = 'RECEITA' AND periodo = '2025Q4'"
        ).fetchone()
        assert tsm_rev["valor_usd"] == pytest.approx(10e9)
        assert tsm_rev["fx_serie"] == "DEXTAUS"
        assert tsm_rev["fx_operacao"] == "DIVIDIR"
        assert tsm_rev["fx_taxa"] == pytest.approx(32.25)
        assert tsm_rev["fx_agregacao"] == "MEDIA_PERIODO"

        tsm_inv = conn.execute(
            "SELECT valor_usd, fx_serie, fx_operacao, fx_taxa, fx_agregacao FROM inputs_manuais "
            "WHERE entidade = 'TSM' AND metrica = 'ESTOQUES' AND periodo = '2025Q4'"
        ).fetchone()
        assert tsm_inv["valor_usd"] == pytest.approx(1e9)
        assert tsm_inv["fx_taxa"] == pytest.approx(33.5)
        assert tsm_inv["fx_agregacao"] == "FIM_PERIODO"

        asml_gp = conn.execute(
            "SELECT valor_usd, fx_serie, fx_operacao, fx_taxa, fx_agregacao FROM inputs_manuais "
            "WHERE entidade = 'ASML' AND metrica = 'GrossProfit' AND periodo = '2025Q4'"
        ).fetchone()
        assert asml_gp["valor_usd"] == pytest.approx(5.5e9)
        assert asml_gp["fx_serie"] == "DEXUSEU"
        assert asml_gp["fx_operacao"] == "MULTIPLICAR"
        assert asml_gp["fx_taxa"] == pytest.approx(1.10)
        assert asml_gp["fx_agregacao"] == "MEDIA_PERIODO"

        tsmc_m = conn.execute(
            "SELECT valor_usd, fx_serie, fx_operacao, fx_taxa, fx_agregacao FROM inputs_manuais "
            "WHERE categoria = 'TSMC_RECEITA_MENSAL' AND periodo = '2025-12'"
        ).fetchone()
        assert tsmc_m["valor_usd"] == pytest.approx(10e9)
        assert tsmc_m["fx_taxa"] == pytest.approx(33.0)
        assert tsmc_m["fx_agregacao"] == "MEDIA_PERIODO"

        # 4. Precedência estrita EDGAR > MANUAL (mesmo com MANUAL registrado depois)
        conn.execute(
            """
            INSERT INTO fatos_edgar (
                ticker, cik, conceito, frame_calendario, ano_calendario, trimestre_calendario,
                tipo_periodo, data_fim, valor, accession_number, filed_at,
                derivado, classe_dado, coletado_em
            ) VALUES (
                'MSFT', '0000789019', 'rpo_total', 'CY2025Q4', 2025, 4,
                'Q', '2025-12-31', 300000000000, 'msft-acc-rpo', '2026-01-30',
                0, 'A', '2026-01-30T10:00:00Z'
            )
            """
        )
        conn.commit()
        pit_res = pit_select_financeiro(
            conn, "2026-02-15", tickers=["MSFT"], conceitos=["rpo_total"], periodos=["2025Q4"]
        )
        assert len(pit_res) == 1
        assert pit_res[0]["origem"] == "EDGAR"
        assert pit_res[0]["valor"] == pytest.approx(300e9)

        # Validação rejeita entrada malformada sem fonte
        with pytest.raises(ValueError, match="fonte"):
            validate_manual_inputs_payload(
                {"tsmc_receita_mensal": [{"periodo": "2025-12", "valor_twd": 100}]}
            )
    finally:
        conn.close()


def test_6_cli_parser_update_mvp2_data() -> None:
    parser = build_parser()
    args = parser.parse_args(["update-mvp2-data", "--db", "data/ai_terminal.db", "--skip-manual"])
    assert args.command == "update-mvp2-data"
    assert args.db == Path("data/ai_terminal.db")
    assert args.skip_fred is False
    assert args.skip_edgar is False
    assert args.skip_manual is True


def test_7_f09_manual_inputs_quarterly_coherence_and_panw_ma_note() -> None:
    """F-09: garante data_publicacao >= period_end para blocos trimestrais e nota de M&A em PANW 2026Q1."""
    import re
    from datetime import date

    from terminal.db import DEFAULT_MANUAL_INPUTS_PATH, load_yaml

    # 1. manual_inputs.yaml real passa integralmente na validação (incl. P1.3 corrigido)
    real_data = load_yaml(DEFAULT_MANUAL_INPUTS_PATH)
    validate_manual_inputs_payload(real_data)

    quarter_end_md = {"1": (3, 31), "2": (6, 30), "3": (9, 30), "4": (12, 31)}
    quarterly_checked = 0
    for sec, entries in real_data.items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            p = str(entry.get("periodo", "") or "").strip()
            dp = str(entry.get("data_publicacao", "") or "").strip()
            m_q = re.fullmatch(r"(\d{4})Q([1-4])", p)
            if m_q and re.fullmatch(r"\d{4}-\d{2}-\d{2}", dp):
                mm, dd = quarter_end_md[m_q.group(2)]
                pe = date(int(m_q.group(1)), mm, dd).isoformat()
                assert dp >= pe, f"Violação em {sec}: {p} ({pe}) vs data_publicacao={dp}"
                quarterly_checked += 1
    assert quarterly_checked > 0

    # P1.3 usa data de publicação ISO (não mais trimestre futuro em relação a data_publicacao)
    p13_rows = [
        e for e in (real_data.get("p1_benchmarks") or [])
        if str(e.get("metrica", "")).upper() == "P1.3"
    ]
    assert len(p13_rows) == 3
    for row in p13_rows:
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(row["periodo"]))
        assert str(row["periodo"]) == str(row["data_publicacao"])

    # 2. Validador rejeita entrada trimestral com data_publicacao < period_end
    with pytest.raises(ValueError, match="period_end"):
        validate_manual_inputs_payload(
            {
                "p1_benchmarks": [
                    {
                        "entidade": "SWE_BENCH_VERIFIED",
                        "metrica": "P1.3",
                        "periodo": "2025Q3",
                        "valor": 0.43,
                        "fonte": "SWE-bench",
                        "data_publicacao": "2025-08-07",
                    }
                ]
            }
        )

    # 3. Nota explícita de M&A em PANW 2026Q1 preservando valor oficial SEC
    panw_26q1 = [
        e
        for e in (real_data.get("arr_ciberseguranca") or [])
        if str(e.get("ticker", "")).upper() == "PANW" and str(e.get("periodo", "")) == "2026Q1"
    ]
    assert len(panw_26q1) == 1
    assert float(panw_26q1[0]["valor_usd"]) == pytest.approx(8_100_000_000.0)
    obs = str(panw_26q1[0].get("observacao", ""))
    assert "inorgânico" in obs.lower()
    assert "CyberArk" in obs and "Chronosphere" in obs and "1,6 bi" in obs
