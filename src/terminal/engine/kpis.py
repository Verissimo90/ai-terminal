"""Cálculo determinístico Point-in-Time dos KPIs derivados por pilar e ponte Share_jusante (Bloco 3B).

Regras inegociáveis:
- Todas as leituras financeiras passam por ``pit_select_financeiro(conn, data_ref)`` (``data_publicacao <= data_ref``
  e precedência ``EDGAR > MANUAL``).
- ``FCF_MARGIN`` nunca é usado em nenhum cálculo.
- Falta de série manual ou histórica nunca assume 0 nem interpola: grava ``valor_is_na = 1``,
  ``cobertura_ok = 0`` e motivo explícito.
- ``in_sample = 1`` para ``data_ref <= '2026-12-19'``; ``0`` para datas posteriores.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Mapping, Sequence

from terminal.engine.common import (
    BIG4_TICKERS,
    CIBER_TICKERS,
    ENGINE_IN_SAMPLE_CUTOFF,
    F1_CLOUD_TICKERS,
    F2_RPO_TICKERS,
    FOREIGN_MANUAL_TICKERS,
    PPI_SERIES_CANDIDATES,
    SEMIS_DIO_TICKERS,
    SHARE_EXCLUDED_BASKETS,
    SHARE_EXCLUDED_TICKERS,
    SHARE_JUSANTE_BASKETS,
    SHARE_MONTANTE_BASKETS,
    SW_INCUMBENTES_TICKERS,
    SW_USAGE_BASED_TICKERS,
    compute_pit_ttm,
    get_pit_quarter_value,
    is_in_sample_date,
    load_pit_financial_bundle,
    normalize_data_ref,
    persist_kpi_rows_idempotent,
    resolve_reference_quarter,
    safe_float,
    safe_median,
    safe_yoy,
    shift_month,
    sort_quarters,
)
from terminal.normalize.calendar import previous_quarters, shift_quarter


def _get_capex_total_q(
    quarterly: Mapping[str, Mapping[str, Mapping[str, Mapping[str, Any]]]],
    ticker: str,
    periodo: str,
) -> float | None:
    """Obtém ``capex_total`` trimestral ou soma ``capex_caixa + capex_arrendamento_financeiro`` (se caixa existir)."""
    direct = get_pit_quarter_value(quarterly, ticker, periodo, "capex_total")
    if direct is not None:
        return direct
    caixa = get_pit_quarter_value(quarterly, ticker, periodo, "capex_caixa")
    if caixa is None:
        return None
    lease = get_pit_quarter_value(quarterly, ticker, periodo, "capex_arrendamento_financeiro")
    return round(caixa + (lease or 0.0), 6)


def _compute_capex_total_ttm(
    quarterly: Mapping[str, Mapping[str, Mapping[str, Mapping[str, Any]]]],
    ticker: str,
    periodo: str,
) -> float | None:
    vals: list[float] = []
    for q in previous_quarters(periodo, count=4):
        v = _get_capex_total_q(quarterly, ticker, q)
        if v is None:
            return None
        vals.append(v)
    return round(sum(vals), 6)


def _get_cogs_q(
    quarterly: Mapping[str, Mapping[str, Mapping[str, Mapping[str, Any]]]],
    ticker: str,
    periodo: str,
) -> float | None:
    direct = get_pit_quarter_value(quarterly, ticker, periodo, "custo_mercadoria_vendida")
    if direct is not None:
        return direct
    rev = get_pit_quarter_value(quarterly, ticker, periodo, "receita_total")
    gp = get_pit_quarter_value(quarterly, ticker, periodo, "lucro_bruto")
    if rev is not None and gp is not None:
        return round(rev - gp, 6)
    return None


def _compute_cogs_ttm(
    quarterly: Mapping[str, Mapping[str, Mapping[str, Mapping[str, Any]]]],
    ticker: str,
    periodo: str,
) -> float | None:
    vals: list[float] = []
    for q in previous_quarters(periodo, count=4):
        v = _get_cogs_q(quarterly, ticker, q)
        if v is None:
            return None
        vals.append(v)
    return round(sum(vals), 6)


def _compute_p2_4_dio(
    quarterly: Mapping[str, Mapping[str, Mapping[str, Mapping[str, Any]]]],
    in_sample: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Calcula P2.4 (DIO_TTM, DIO_TTM_YoY) para NVDA/AMD/MU/AVGO + contagem de crescentes."""
    dio_by_ticker: dict[str, dict[str, float]] = {}
    yoy_by_ticker: dict[str, dict[str, float]] = {}
    yoy_dias_by_ticker: dict[str, dict[str, float]] = {}
    kpi_rows: list[dict[str, Any]] = []

    all_quarters: set[str] = set()
    for ticker in SEMIS_DIO_TICKERS:
        t_periods = sort_quarters(list(quarterly.get(ticker, {}).keys()))
        dio_map: dict[str, float] = {}
        for p in t_periods:
            inv = get_pit_quarter_value(quarterly, ticker, p, "estoques")
            cogs_ttm = _compute_cogs_ttm(quarterly, ticker, p)
            if inv is not None and cogs_ttm is not None and cogs_ttm > 0:
                dio = round((inv / cogs_ttm) * 365.0, 6)
                dio_map[p] = dio
                all_quarters.add(p)

        yoy_map: dict[str, float] = {}
        dias_map: dict[str, float] = {}
        for p, dio in dio_map.items():
            prev_dio = dio_map.get(shift_quarter(p, -4))
            yoy = safe_yoy(dio, prev_dio)
            dias = round(dio - prev_dio, 6) if prev_dio is not None else None
            if yoy is not None:
                yoy_map[p] = yoy
            if dias is not None:
                dias_map[p] = dias

            inv = get_pit_quarter_value(quarterly, ticker, p, "estoques")
            cogs_ttm = _compute_cogs_ttm(quarterly, ticker, p)
            meta = {
                "inventory": inv,
                "cogs_ttm": cogs_ttm,
                "dio_ttm_yoy": yoy,
                "dio_ttm_yoy_dias": dias,
            }
            kpi_rows.append(
                {
                    "kpi_id": "P2.4",
                    "entidade": ticker,
                    "periodo": p,
                    "valor": dio,
                    "classe_dado": "B",
                    "cobertura_ok": 1,
                    "n_observacoes": 4,
                    "in_sample": in_sample,
                    "metadados": meta,
                }
            )
            if yoy is not None:
                kpi_rows.append(
                    {
                        "kpi_id": "P2.4_YOY",
                        "entidade": ticker,
                        "periodo": p,
                        "valor": yoy,
                        "classe_dado": "B",
                        "cobertura_ok": 1,
                        "n_observacoes": 4,
                        "in_sample": in_sample,
                        "metadados": meta,
                    }
                )

        dio_by_ticker[ticker] = dio_map
        yoy_by_ticker[ticker] = yoy_map
        yoy_dias_by_ticker[ticker] = dias_map

    # Contagem por trimestre de quantos entre NVDA, AMD, MU, AVGO têm DIO_TTM_YoY > 0
    count_by_quarter: dict[str, dict[str, Any]] = {}
    for p in sort_quarters(list(all_quarters)):
        disponiveis: dict[str, float] = {}
        crescentes: list[str] = []
        ausentes: list[str] = []
        for ticker in SEMIS_DIO_TICKERS:
            y = yoy_by_ticker.get(ticker, {}).get(p)
            if y is None:
                ausentes.append(ticker)
            else:
                disponiveis[ticker] = y
                if y > 0:
                    crescentes.append(ticker)
        if not disponiveis:
            continue
        cov_ok = 1 if len(disponiveis) == len(SEMIS_DIO_TICKERS) else 0
        rec = {
            "periodo": p,
            "n_crescentes": len(crescentes),
            "n_disponiveis": len(disponiveis),
            "total_emissores": len(SEMIS_DIO_TICKERS),
            "emissores_crescentes": crescentes,
            "emissores_ausentes": ausentes,
            "yoy_por_emissor": disponiveis,
            "cobertura_ok": cov_ok,
        }
        count_by_quarter[p] = rec
        kpi_rows.append(
            {
                "kpi_id": "P2.4_CRESCENTE_COUNT",
                "entidade": "SEMIS_DIO",
                "periodo": p,
                "valor": float(len(crescentes)),
                "classe_dado": "B",
                "cobertura_ok": cov_ok,
                "n_observacoes": len(disponiveis),
                "in_sample": in_sample,
                "metadados": rec,
            }
        )

    return {
        "dio": dio_by_ticker,
        "yoy": yoy_by_ticker,
        "yoy_dias": yoy_dias_by_ticker,
        "count_by_quarter": count_by_quarter,
    }, kpi_rows


def _compute_ppi_transformadores(
    conn: sqlite3.Connection,
    data_ref: str,
    ref_quarter: str | None,
    in_sample: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Calcula ``PPI_TRANSFORMADORES_YoY`` a partir de ``macro_series`` (``PCU335311335311``)."""
    chosen_serie: str | None = None
    series_obs: dict[str, float] = {}

    for cand in PPI_SERIES_CANDIDATES:
        rows = conn.execute(
            """
            SELECT SUBSTR(data_obs, 1, 7) AS ym, valor, data_obs
            FROM macro_series
            WHERE UPPER(serie_id) = ?
              AND SUBSTR(data_obs, 1, 10) <= ?
            ORDER BY data_obs ASC, coletado_em DESC, id DESC
            """,
            (cand, data_ref),
        ).fetchall()
        if rows:
            chosen_serie = cand
            for r in rows:
                ym = str(r["ym"])
                if ym not in series_obs:
                    v = safe_float(r["valor"])
                    if v is not None:
                        series_obs[ym] = v
            break

    kpi_rows: list[dict[str, Any]] = []
    yoy_by_month: dict[str, float] = {}
    sorted_months = sorted(series_obs.keys())

    if chosen_serie is None or not sorted_months:
        periodo_na = ref_quarter or data_ref[:7]
        kpi_rows.append(
            {
                "kpi_id": "PPI_TRANSFORMADORES_YoY",
                "entidade": "PCU335311335311",
                "periodo": periodo_na,
                "valor": None,
                "valor_is_na": 1,
                "motivo_na": "Série FRED PCU335311335311 ausente em macro_series até data_ref.",
                "classe_dado": "A",
                "cobertura_ok": 0,
                "n_observacoes": 0,
                "in_sample": in_sample,
                "metadados": {"data_ref": data_ref, "candidatas": list(PPI_SERIES_CANDIDATES)},
            }
        )
        return {"serie_id": None, "obs": {}, "yoy_by_month": {}, "latest_month": None, "latest_yoy": None}, kpi_rows

    for ym in sorted_months:
        prev_ym = shift_month(ym, -12)
        yoy = safe_yoy(series_obs.get(ym), series_obs.get(prev_ym))
        if yoy is not None:
            yoy_by_month[ym] = yoy
            kpi_rows.append(
                {
                    "kpi_id": "PPI_TRANSFORMADORES_YoY",
                    "entidade": chosen_serie,
                    "periodo": ym,
                    "valor": yoy,
                    "classe_dado": "A",
                    "cobertura_ok": 1,
                    "n_observacoes": len(sorted_months),
                    "in_sample": in_sample,
                    "metadados": {
                        "serie_id": chosen_serie,
                        "valor_atual": series_obs[ym],
                        "valor_12m_antes": series_obs[prev_ym],
                        "mes_12m_antes": prev_ym,
                    },
                }
            )

    if not yoy_by_month:
        periodo_na = sorted_months[-1]
        kpi_rows.append(
            {
                "kpi_id": "PPI_TRANSFORMADORES_YoY",
                "entidade": chosen_serie,
                "periodo": periodo_na,
                "valor": None,
                "valor_is_na": 1,
                "motivo_na": f"Histórico insuficiente (< 13 meses) para YoY da série {chosen_serie}.",
                "classe_dado": "A",
                "cobertura_ok": 0,
                "n_observacoes": len(sorted_months),
                "in_sample": in_sample,
                "metadados": {"serie_id": chosen_serie, "n_meses": len(sorted_months)},
            }
        )

    latest_month = sorted(yoy_by_month.keys())[-1] if yoy_by_month else None
    return {
        "serie_id": chosen_serie,
        "obs": series_obs,
        "yoy_by_month": yoy_by_month,
        "latest_month": latest_month,
        "latest_yoy": yoy_by_month.get(latest_month) if latest_month else None,
    }, kpi_rows


def _compute_p2_2_tsmc_monthly(
    monthly: Mapping[str, Mapping[str, Mapping[str, Mapping[str, Any]]]],
    ref_quarter: str | None,
    data_ref: str,
    in_sample: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Calcula P2.2 (receita mensal TSMC em USD via NTD / DEXTAUS, YoY e média móvel 3M)."""
    tsm_months = monthly.get("TSM", {})
    usd_by_month: dict[str, float] = {}
    meta_by_month: dict[str, dict[str, Any]] = {}

    for ym, cmap in sorted(tsm_months.items()):
        rec = cmap.get("receita_mensal_twd") or cmap.get("receita_total")
        if rec is None:
            continue
        val_usd = safe_float(rec.get("valor_usd_resolvido"))
        if val_usd is None:
            continue
        usd_by_month[ym] = val_usd
        meta_by_month[ym] = {
            "valor_twd": safe_float(rec.get("valor")),
            "valor_usd": val_usd,
            "fx": rec.get("fx_resolvido"),
            "fonte": rec.get("fonte"),
            "data_publicacao": rec.get("data_publicacao"),
        }

    kpi_rows: list[dict[str, Any]] = []
    yoy_by_month: dict[str, float] = {}
    sorted_months = sorted(usd_by_month.keys())

    if not sorted_months:
        kpi_rows.append(
            {
                "kpi_id": "P2.2",
                "entidade": "TSM",
                "periodo": ref_quarter or data_ref[:7],
                "valor": None,
                "valor_is_na": 1,
                "motivo_na": "Receita mensal TSMC (tsmc_receita_mensal) ausente em manual_inputs.yaml.",
                "classe_dado": "B",
                "cobertura_ok": 0,
                "n_observacoes": 0,
                "in_sample": in_sample,
                "metadados": {"data_ref": data_ref, "input_faltante": "tsmc_receita_mensal"},
            }
        )
        return {"usd_by_month": {}, "yoy_by_month": {}, "sorted_months": []}, kpi_rows

    for ym in sorted_months:
        prev_ym = shift_month(ym, -12)
        yoy = safe_yoy(usd_by_month.get(ym), usd_by_month.get(prev_ym))
        # Média móvel de 3 meses consecutivos
        m3_keys = [shift_month(ym, -2), shift_month(ym, -1), ym]
        mm3 = (
            round(sum(usd_by_month[k] for k in m3_keys) / 3.0, 6)
            if all(k in usd_by_month for k in m3_keys)
            else None
        )
        meta = {
            **meta_by_month[ym],
            "mm3_usd": mm3,
            "yoy": yoy,
            "mes_12m_antes": prev_ym,
        }
        kpi_rows.append(
            {
                "kpi_id": "P2.2",
                "entidade": "TSM",
                "periodo": ym,
                "valor": usd_by_month[ym],
                "classe_dado": "B",
                "cobertura_ok": 1,
                "n_observacoes": len(sorted_months),
                "in_sample": in_sample,
                "metadados": meta,
            }
        )
        if yoy is not None:
            yoy_by_month[ym] = yoy
            kpi_rows.append(
                {
                    "kpi_id": "P2.2_YOY",
                    "entidade": "TSM",
                    "periodo": ym,
                    "valor": yoy,
                    "classe_dado": "B",
                    "cobertura_ok": 1,
                    "n_observacoes": len(sorted_months),
                    "in_sample": in_sample,
                    "metadados": meta,
                }
            )

    return {
        "usd_by_month": usd_by_month,
        "yoy_by_month": yoy_by_month,
        "sorted_months": sorted_months,
    }, kpi_rows


def _compute_p3_1_cloud_rpo(
    quarterly: Mapping[str, Mapping[str, Mapping[str, Mapping[str, Any]]]],
    ref_quarter: str | None,
    in_sample: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Calcula P3.1 (YoY e desaceleração de RPO de nuvem para MSFT, AMZN, GOOGL, ORCL)."""
    kpi_rows: list[dict[str, Any]] = []
    by_ticker: dict[str, dict[str, dict[str, Any]]] = {}

    for ticker in F2_RPO_TICKERS:
        t_periods = sort_quarters(list(quarterly.get(ticker, {}).keys()))
        rpo_vals: dict[str, float] = {}
        rpo_origin: dict[str, str] = {}
        for p in t_periods:
            rec = quarterly.get(ticker, {}).get(p, {}).get("rpo_total")
            if rec is not None and safe_float(rec.get("valor_usd_resolvido")) is not None:
                rpo_vals[p] = float(rec["valor_usd_resolvido"])
                rpo_origin[p] = str(rec.get("origem") or "EDGAR")

        yoy_map: dict[str, float] = {}
        for p, v in rpo_vals.items():
            y = safe_yoy(v, rpo_vals.get(shift_quarter(p, -4)))
            if y is not None:
                yoy_map[p] = y

        ticker_out: dict[str, dict[str, Any]] = {}
        for p, y in yoy_map.items():
            prev_y = yoy_map.get(shift_quarter(p, -1))
            delta = round(y - prev_y, 6) if prev_y is not None else None
            desacelerou = (delta < 0) if delta is not None else None
            info = {
                "rpo_usd": rpo_vals[p],
                "rpo_t_minus_4_usd": rpo_vals.get(shift_quarter(p, -4)),
                "rpo_yoy": y,
                "rpo_yoy_prev": prev_y,
                "delta_yoy": delta,
                "desacelerou": desacelerou,
                "origem": rpo_origin.get(p),
            }
            ticker_out[p] = info
            kpi_rows.append(
                {
                    "kpi_id": "P3.1",
                    "entidade": ticker,
                    "periodo": p,
                    "valor": y,
                    "classe_dado": "A" if rpo_origin.get(p) == "EDGAR" else "B",
                    "cobertura_ok": 1,
                    "n_observacoes": 4,
                    "in_sample": in_sample,
                    "metadados": info,
                }
            )

        if ref_quarter and ref_quarter not in ticker_out:
            kpi_rows.append(
                {
                    "kpi_id": "P3.1",
                    "entidade": ticker,
                    "periodo": ref_quarter,
                    "valor": None,
                    "valor_is_na": 1,
                    "motivo_na": f"RPO trimestral de {ticker} ausente em EDGAR e manual_inputs.yaml em {ref_quarter}.",
                    "classe_dado": "B",
                    "cobertura_ok": 0,
                    "n_observacoes": 0,
                    "in_sample": in_sample,
                    "metadados": {"ticker": ticker, "periodo": ref_quarter, "input_faltante": "rpo_backlog_trimestral"},
                }
            )
        by_ticker[ticker] = ticker_out

    return by_ticker, kpi_rows


def _compute_p3_2_usage_based(
    quarterly: Mapping[str, Mapping[str, Mapping[str, Mapping[str, Any]]]],
    ref_quarter: str | None,
    in_sample: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Calcula P3.2: aceleração a(t) = YoY(t) - YoY(t-1) da mediana YoY de SNOW, DDOG, MDB, NET."""
    kpi_rows: list[dict[str, Any]] = []
    issuer_yoy_q: dict[str, dict[str, float]] = {}
    issuer_yoy_ttm: dict[str, dict[str, float]] = {}
    all_quarters: set[str] = set()

    for ticker in SW_USAGE_BASED_TICKERS:
        t_periods = sort_quarters(list(quarterly.get(ticker, {}).keys()))
        y_q: dict[str, float] = {}
        y_ttm: dict[str, float] = {}
        for p in t_periods:
            rev = get_pit_quarter_value(quarterly, ticker, p, "receita_total")
            rev_prev = get_pit_quarter_value(quarterly, ticker, shift_quarter(p, -4), "receita_total")
            yoy = safe_yoy(rev, rev_prev)
            if yoy is not None:
                y_q[p] = yoy
                all_quarters.add(p)

            ttm = compute_pit_ttm(quarterly, ticker, p, "receita_total")
            ttm_prev = compute_pit_ttm(quarterly, ticker, shift_quarter(p, -4), "receita_total")
            tyoy = safe_yoy(ttm, ttm_prev)
            if tyoy is not None:
                y_ttm[p] = tyoy
        issuer_yoy_q[ticker] = y_q
        issuer_yoy_ttm[ticker] = y_ttm

    g_med_by_q: dict[str, float] = {}
    g_detail_by_q: dict[str, dict[str, Any]] = {}
    for p in sort_quarters(list(all_quarters)):
        vals = {t: issuer_yoy_q[t][p] for t in SW_USAGE_BASED_TICKERS if p in issuer_yoy_q[t]}
        ttm_vals = {t: issuer_yoy_ttm[t][p] for t in SW_USAGE_BASED_TICKERS if p in issuer_yoy_ttm[t]}
        ausentes = [t for t in SW_USAGE_BASED_TICKERS if t not in vals]
        if not vals:
            continue
        med = safe_median(list(vals.values()))
        if med is None:
            continue
        g_med_by_q[p] = med
        g_detail_by_q[p] = {
            "g_yoy_mediana": med,
            "g_yoy_ttm_mediana": safe_median(list(ttm_vals.values())),
            "g_yoy_por_emissor": vals,
            "emissores_ausentes": ausentes,
            "n_emissores": len(vals),
            "cobertura_completa": len(vals) == len(SW_USAGE_BASED_TICKERS),
        }

    accel_by_q: dict[str, dict[str, Any]] = {}
    for p in sort_quarters(list(g_med_by_q.keys())):
        prev_p = shift_quarter(p, -1)
        cur_det = g_detail_by_q[p]
        prev_det = g_detail_by_q.get(prev_p)
        cov_g = 1 if cur_det["cobertura_completa"] else 0

        kpi_rows.append(
            {
                "kpi_id": "P3.2_G_YOY",
                "entidade": "SW_USAGE_BASED",
                "periodo": p,
                "valor": cur_det["g_yoy_mediana"],
                "classe_dado": "B",
                "cobertura_ok": cov_g,
                "n_observacoes": cur_det["n_emissores"],
                "in_sample": in_sample,
                "metadados": cur_det,
            }
        )

        if prev_det is None:
            continue
        accel = round(cur_det["g_yoy_mediana"] - prev_det["g_yoy_mediana"], 6)
        cov_a = 1 if (cur_det["cobertura_completa"] and prev_det["cobertura_completa"]) else 0
        rec = {
            "periodo": p,
            "g_yoy_atual": cur_det["g_yoy_mediana"],
            "g_yoy_anterior": prev_det["g_yoy_mediana"],
            "aceleracao_a_t": accel,
            "aceleracao_pp": round(accel * 100.0, 4),
            "g_yoy_ttm_mediana": cur_det["g_yoy_ttm_mediana"],
            "g_yoy_por_emissor": cur_det["g_yoy_por_emissor"],
            "emissores_ausentes_atual": cur_det["emissores_ausentes"],
            "emissores_ausentes_anterior": prev_det["emissores_ausentes"],
            "cobertura_ok": cov_a,
        }
        accel_by_q[p] = rec
        kpi_rows.append(
            {
                "kpi_id": "P3.2",
                "entidade": "SW_USAGE_BASED",
                "periodo": p,
                "valor": accel,
                "classe_dado": "B",
                "cobertura_ok": cov_a,
                "n_observacoes": cur_det["n_emissores"],
                "in_sample": in_sample,
                "metadados": rec,
            }
        )

    if ref_quarter and ref_quarter not in accel_by_q:
        kpi_rows.append(
            {
                "kpi_id": "P3.2",
                "entidade": "SW_USAGE_BASED",
                "periodo": ref_quarter,
                "valor": None,
                "valor_is_na": 1,
                "motivo_na": f"Histórico insuficiente para calcular aceleração P3.2 em {ref_quarter}.",
                "classe_dado": "B",
                "cobertura_ok": 0,
                "n_observacoes": 0,
                "in_sample": in_sample,
                "metadados": {"periodo": ref_quarter},
            }
        )

    return {
        "issuer_yoy_q": issuer_yoy_q,
        "g_med_by_q": g_med_by_q,
        "accel_by_q": accel_by_q,
    }, kpi_rows


def _compute_p3_4_incumbent_rpo(
    quarterly: Mapping[str, Mapping[str, Mapping[str, Mapping[str, Any]]]],
    ref_quarter: str | None,
    in_sample: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Calcula P3.4: YoY e desaceleração de cRPO/RPO de NOW e CRM (EDGAR + fallback manual)."""
    kpi_rows: list[dict[str, Any]] = []
    by_ticker: dict[str, dict[str, dict[str, Any]]] = {}

    for ticker in SW_INCUMBENTES_TICKERS:
        t_periods = sort_quarters(list(quarterly.get(ticker, {}).keys()))
        # Constrói séries separadas para crpo e rpo_total; prefere crpo se presente em t e t-4 (e t-1/t-5)
        series_by_metric: dict[str, dict[str, tuple[float, str]]] = {"crpo": {}, "rpo_total": {}}
        for p in t_periods:
            cmap = quarterly.get(ticker, {}).get(p, {})
            for metric in ("crpo", "rpo_total"):
                rec = cmap.get(metric)
                if rec is not None and safe_float(rec.get("valor_usd_resolvido")) is not None:
                    series_by_metric[metric][p] = (float(rec["valor_usd_resolvido"]), str(rec.get("origem") or "EDGAR"))

        yoy_by_metric: dict[str, dict[str, float]] = {"crpo": {}, "rpo_total": {}}
        for metric in ("crpo", "rpo_total"):
            smap = series_by_metric[metric]
            for p, (val, _orig) in smap.items():
                prev = smap.get(shift_quarter(p, -4))
                if prev is not None:
                    y = safe_yoy(val, prev[0])
                    if y is not None:
                        yoy_by_metric[metric][p] = y

        ticker_out: dict[str, dict[str, Any]] = {}
        all_p = sort_quarters(list(set(yoy_by_metric["crpo"].keys()) | set(yoy_by_metric["rpo_total"].keys())))
        for p in all_p:
            prev_p = shift_quarter(p, -1)
            chosen_metric: str | None = None
            if p in yoy_by_metric["crpo"] and prev_p in yoy_by_metric["crpo"]:
                chosen_metric = "crpo"
            elif p in yoy_by_metric["rpo_total"] and prev_p in yoy_by_metric["rpo_total"]:
                chosen_metric = "rpo_total"
            elif p in yoy_by_metric["crpo"]:
                chosen_metric = "crpo"
            elif p in yoy_by_metric["rpo_total"]:
                chosen_metric = "rpo_total"

            if chosen_metric is None:
                continue

            y_cur = yoy_by_metric[chosen_metric][p]
            y_prev = yoy_by_metric[chosen_metric].get(prev_p)
            delta = round(y_cur - y_prev, 6) if y_prev is not None else None
            desacelerou = (delta < 0) if delta is not None else None
            val_cur, orig_cur = series_by_metric[chosen_metric][p]
            info = {
                "metrica_usada": chosen_metric,
                "origem": orig_cur,
                "valor_usd": val_cur,
                "yoy": y_cur,
                "yoy_prev": y_prev,
                "delta_yoy": delta,
                "desacelerou": desacelerou,
            }
            ticker_out[p] = info
            kpi_rows.append(
                {
                    "kpi_id": "P3.4",
                    "entidade": ticker,
                    "periodo": p,
                    "valor": y_cur,
                    "classe_dado": "A" if orig_cur == "EDGAR" else "B",
                    "cobertura_ok": 1,
                    "n_observacoes": 4,
                    "in_sample": in_sample,
                    "metadados": info,
                }
            )
            if delta is not None:
                kpi_rows.append(
                    {
                        "kpi_id": "P3.4_ACCEL",
                        "entidade": ticker,
                        "periodo": p,
                        "valor": delta,
                        "classe_dado": "A" if orig_cur == "EDGAR" else "B",
                        "cobertura_ok": 1,
                        "n_observacoes": 4,
                        "in_sample": in_sample,
                        "metadados": info,
                    }
                )

        if ref_quarter and ref_quarter not in ticker_out:
            kpi_rows.append(
                {
                    "kpi_id": "P3.4",
                    "entidade": ticker,
                    "periodo": ref_quarter,
                    "valor": None,
                    "valor_is_na": 1,
                    "motivo_na": f"cRPO/RPO de {ticker} ausente em EDGAR e manual_inputs.yaml em {ref_quarter}.",
                    "classe_dado": "A",
                    "cobertura_ok": 0,
                    "n_observacoes": 0,
                    "in_sample": in_sample,
                    "metadados": {"ticker": ticker, "periodo": ref_quarter},
                }
            )
        by_ticker[ticker] = ticker_out

    return by_ticker, kpi_rows


def _compute_p4_big4_and_cloud_efficiency(
    quarterly: Mapping[str, Mapping[str, Mapping[str, Mapping[str, Any]]]],
    ref_quarter: str | None,
    in_sample: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Calcula P2.1, P4.1, P4.2 (E_L) e P4.4 estritamente via recorte PiT (sem usar FCF_MARGIN)."""
    kpi_rows: list[dict[str, Any]] = []
    issuer_metrics: dict[str, dict[str, dict[str, Any]]] = {}
    all_quarters: set[str] = set()

    for ticker in BIG4_TICKERS:
        t_periods = sort_quarters(list(quarterly.get(ticker, {}).keys()))
        t_map: dict[str, dict[str, Any]] = {}
        for p in t_periods:
            rev_ttm = compute_pit_ttm(quarterly, ticker, p, "receita_total")
            cfo_ttm = compute_pit_ttm(quarterly, ticker, p, "cfo")
            capex_ttm = _compute_capex_total_ttm(quarterly, ticker, p)
            iss_ttm = compute_pit_ttm(quarterly, ticker, p, "emissao_divida")
            rep_ttm = compute_pit_ttm(quarterly, ticker, p, "amortizacao_divida")
            cloud_ttm = compute_pit_ttm(quarterly, ticker, p, "receita_nuvem")

            if all(v is None for v in (rev_ttm, cfo_ttm, capex_ttm, cloud_ttm)):
                continue
            all_quarters.add(p)

            p2_1 = round(capex_ttm / rev_ttm, 6) if (capex_ttm is not None and rev_ttm is not None and rev_ttm > 0) else None
            p4_1 = round(capex_ttm / cfo_ttm, 6) if (capex_ttm is not None and cfo_ttm is not None and cfo_ttm > 0) else None
            div_liq = round(iss_ttm - rep_ttm, 6) if (iss_ttm is not None and rep_ttm is not None) else None
            p4_4 = round(div_liq / capex_ttm, 6) if (div_liq is not None and capex_ttm is not None and capex_ttm > 0) else None

            t_map[p] = {
                "rev_ttm": rev_ttm,
                "cfo_ttm": cfo_ttm,
                "capex_ttm": capex_ttm,
                "div_iss_ttm": iss_ttm,
                "div_rep_ttm": rep_ttm,
                "div_liq_ttm": div_liq,
                "cloud_ttm": cloud_ttm,
                "p2_1": p2_1,
                "p4_1": p4_1,
                "p4_4": p4_4,
            }

        # Segunda passagem: CAPEX_TTM_YoY e P4.2 (E_L para L=4 padrão, mais L=3 e L=5 em metadados)
        for p in sort_quarters(list(t_map.keys())):
            cur = t_map[p]
            prev4 = t_map.get(shift_quarter(p, -4))
            cur["capex_ttm_yoy"] = safe_yoy(cur["capex_ttm"], prev4["capex_ttm"] if prev4 else None)

            if cur["p2_1"] is not None:
                kpi_rows.append(
                    {
                        "kpi_id": "P2.1",
                        "entidade": ticker,
                        "periodo": p,
                        "valor": cur["p2_1"],
                        "classe_dado": "B",
                        "cobertura_ok": 1,
                        "n_observacoes": 4,
                        "in_sample": in_sample,
                        "metadados": {
                            "capex_total_ttm": cur["capex_ttm"],
                            "revenue_ttm": cur["rev_ttm"],
                            "capex_ttm_yoy": cur["capex_ttm_yoy"],
                        },
                    }
                )
            if cur["p4_1"] is not None:
                kpi_rows.append(
                    {
                        "kpi_id": "P4.1",
                        "entidade": ticker,
                        "periodo": p,
                        "valor": cur["p4_1"],
                        "classe_dado": "B",
                        "cobertura_ok": 1,
                        "n_observacoes": 4,
                        "in_sample": in_sample,
                        "metadados": {
                            "capex_total_ttm": cur["capex_ttm"],
                            "cfo_ttm": cur["cfo_ttm"],
                            "acima_1x": cur["p4_1"] > 1.0,
                        },
                    }
                )
            if cur["p4_4"] is not None:
                kpi_rows.append(
                    {
                        "kpi_id": "P4.4",
                        "entidade": ticker,
                        "periodo": p,
                        "valor": cur["p4_4"],
                        "classe_dado": "B",
                        "cobertura_ok": 1,
                        "n_observacoes": 4,
                        "in_sample": in_sample,
                        "metadados": {
                            "divida_emissao_ttm": cur["div_iss_ttm"],
                            "divida_pagamento_ttm": cur["div_rep_ttm"],
                            "divida_liquida_ttm": cur["div_liq_ttm"],
                            "capex_total_ttm": cur["capex_ttm"],
                        },
                    }
                )

            # P4.2 (E_L)
            if ticker == "META":
                cur["p4_2_e4"] = None
                cur["p4_2_lags"] = {}
                cur["p4_2_status"] = "NA_CONTRATO"
            else:
                cloud_now = cur["cloud_ttm"]
                cloud_prev4 = prev4["cloud_ttm"] if prev4 else None
                delta_cloud = (
                    round(cloud_now - cloud_prev4, 6)
                    if (cloud_now is not None and cloud_prev4 is not None)
                    else None
                )
                e_lags: dict[str, float | None] = {}
                for lag in (3, 4, 5):
                    lag_rec = t_map.get(shift_quarter(p, -lag))
                    cap_lag = lag_rec["capex_ttm"] if lag_rec else None
                    if delta_cloud is not None and cap_lag is not None and cap_lag > 0:
                        e_lags[f"E_{lag}"] = round(delta_cloud / cap_lag, 6)
                    else:
                        e_lags[f"E_{lag}"] = None

                cur["p4_2_e4"] = e_lags["E_4"]
                cur["p4_2_lags"] = e_lags
                cur["delta_cloud_ttm"] = delta_cloud
                is_proxy = ticker in ("MSFT", "GOOGL")
                classe_p42 = "C" if is_proxy else "B"

                if e_lags["E_4"] is not None:
                    cur["p4_2_status"] = "OK"
                    kpi_rows.append(
                        {
                            "kpi_id": "P4.2",
                            "entidade": ticker,
                            "periodo": p,
                            "valor": e_lags["E_4"],
                            "classe_dado": classe_p42,
                            "cobertura_ok": 1,
                            "n_observacoes": 4,
                            "in_sample": in_sample,
                            "metadados": {
                                "lag_padrao": 4,
                                "is_proxy": is_proxy,
                                "rec_nuvem_ttm": cloud_now,
                                "rec_nuvem_ttm_t_minus_4": cloud_prev4,
                                "delta_rec_nuvem_ttm": delta_cloud,
                                "capex_ttm_t_minus_4": t_map.get(shift_quarter(p, -4), {}).get("capex_ttm"),
                                "lags": e_lags,
                            },
                        }
                    )
                else:
                    cur["p4_2_status"] = "INCOMPLETO"

        issuer_metrics[ticker] = t_map

    # Persiste explicitamente estado P4.2 no trimestre de referência (META = N/A; AMZN/MSFT/GOOGL = INCOMPLETO se faltar Rec_nuvem)
    if ref_quarter:
        kpi_rows.append(
            {
                "kpi_id": "P4.2",
                "entidade": "META",
                "periodo": ref_quarter,
                "valor": None,
                "valor_is_na": 1,
                "motivo_na": "N/A por contrato: META não reporta receita de nuvem pública.",
                "classe_dado": "B",
                "cobertura_ok": 1,
                "n_observacoes": 0,
                "status_calibracao": "FIXO_CONTRATO",
                "in_sample": in_sample,
                "metadados": {"na_contrato": True},
            }
        )
        for ticker in F1_CLOUD_TICKERS:
            rec_ref = issuer_metrics.get(ticker, {}).get(ref_quarter)
            if rec_ref is None or rec_ref.get("p4_2_e4") is None:
                is_proxy = ticker in ("MSFT", "GOOGL")
                has_any_cloud = any(
                    "receita_nuvem" in cmap for cmap in quarterly.get(ticker, {}).values()
                )
                motivo = (
                    f"Rec_nuvem de {ticker} ausente em manual_inputs.yaml."
                    if not has_any_cloud
                    else f"Histórico de Rec_nuvem ou CAPEX_TTM(t-4) insuficiente para E_4 de {ticker} em {ref_quarter}."
                )
                kpi_rows.append(
                    {
                        "kpi_id": "P4.2",
                        "entidade": ticker,
                        "periodo": ref_quarter,
                        "valor": None,
                        "valor_is_na": 1,
                        "motivo_na": motivo,
                        "classe_dado": "C" if is_proxy else "B",
                        "cobertura_ok": 0,
                        "n_observacoes": 0,
                        "in_sample": in_sample,
                        "metadados": {
                            "ticker": ticker,
                            "periodo": ref_quarter,
                            "is_proxy": is_proxy,
                            "estado": "INCOMPLETO",
                            "input_faltante": "receita_nuvem_trimestral",
                        },
                    }
                )

    # Consolidado BIG4 por trimestre (exige os 4 hyperscalers presentes no trimestre)
    big4_by_q: dict[str, dict[str, Any]] = {}
    for p in sort_quarters(list(all_quarters)):
        present = [issuer_metrics[t][p] for t in BIG4_TICKERS if p in issuer_metrics.get(t, {})]
        if len(present) != len(BIG4_TICKERS):
            continue
        capex_vals = [r["capex_ttm"] for r in present if r["capex_ttm"] is not None]
        cfo_vals = [r["cfo_ttm"] for r in present if r["cfo_ttm"] is not None]
        rev_vals = [r["rev_ttm"] for r in present if r["rev_ttm"] is not None]
        iss_vals = [r["div_iss_ttm"] for r in present if r["div_iss_ttm"] is not None]
        rep_vals = [r["div_rep_ttm"] for r in present if r["div_rep_ttm"] is not None]

        capex_sum = round(sum(capex_vals), 6) if len(capex_vals) == 4 else None
        cfo_sum = round(sum(cfo_vals), 6) if len(cfo_vals) == 4 else None
        rev_sum = round(sum(rev_vals), 6) if len(rev_vals) == 4 else None
        div_iss_sum = round(sum(iss_vals), 6) if len(iss_vals) == 4 else None
        div_rep_sum = round(sum(rep_vals), 6) if len(rep_vals) == 4 else None
        div_liq_sum = (
            round(div_iss_sum - div_rep_sum, 6)
            if (div_iss_sum is not None and div_rep_sum is not None)
            else None
        )

        p2_1 = round(capex_sum / rev_sum, 6) if (capex_sum is not None and rev_sum is not None and rev_sum > 0) else None
        p4_1 = round(capex_sum / cfo_sum, 6) if (capex_sum is not None and cfo_sum is not None and cfo_sum > 0) else None
        p4_4 = round(div_liq_sum / capex_sum, 6) if (div_liq_sum is not None and capex_sum is not None and capex_sum > 0) else None

        big4_by_q[p] = {
            "capex_ttm": capex_sum,
            "cfo_ttm": cfo_sum,
            "rev_ttm": rev_sum,
            "div_iss_ttm": div_iss_sum,
            "div_rep_ttm": div_rep_sum,
            "div_liq_ttm": div_liq_sum,
            "p2_1": p2_1,
            "p4_1": p4_1,
            "p4_4": p4_4,
            "n_emissores": 4,
        }

    for p in sort_quarters(list(big4_by_q.keys())):
        cur = big4_by_q[p]
        prev1 = big4_by_q.get(shift_quarter(p, -1))
        prev4 = big4_by_q.get(shift_quarter(p, -4))
        cur["capex_ttm_yoy"] = safe_yoy(cur["capex_ttm"], prev4["capex_ttm"] if prev4 else None)
        cur["capex_ttm_qoq"] = (
            round(cur["capex_ttm"] - prev1["capex_ttm"], 6)
            if (cur["capex_ttm"] is not None and prev1 is not None and prev1["capex_ttm"] is not None)
            else None
        )

        if cur["p2_1"] is not None:
            kpi_rows.append(
                {
                    "kpi_id": "P2.1",
                    "entidade": "BIG4",
                    "periodo": p,
                    "valor": cur["p2_1"],
                    "classe_dado": "B",
                    "cobertura_ok": 1,
                    "n_observacoes": 4,
                    "in_sample": in_sample,
                    "metadados": {
                        "capex_total_ttm": cur["capex_ttm"],
                        "revenue_ttm": cur["rev_ttm"],
                        "capex_ttm_yoy": cur["capex_ttm_yoy"],
                        "n_emissores": 4,
                    },
                }
            )
        if cur["p4_1"] is not None:
            kpi_rows.append(
                {
                    "kpi_id": "P4.1",
                    "entidade": "BIG4",
                    "periodo": p,
                    "valor": cur["p4_1"],
                    "classe_dado": "B",
                    "cobertura_ok": 1,
                    "n_observacoes": 4,
                    "in_sample": in_sample,
                    "metadados": {
                        "capex_total_ttm": cur["capex_ttm"],
                        "cfo_ttm": cur["cfo_ttm"],
                        "n_emissores": 4,
                    },
                }
            )
        if cur["p4_4"] is not None:
            kpi_rows.append(
                {
                    "kpi_id": "P4.4",
                    "entidade": "BIG4",
                    "periodo": p,
                    "valor": cur["p4_4"],
                    "classe_dado": "B",
                    "cobertura_ok": 1,
                    "n_observacoes": 4,
                    "in_sample": in_sample,
                    "metadados": {
                        "divida_emissao_ttm": cur["div_iss_ttm"],
                        "divida_pagamento_ttm": cur["div_rep_ttm"],
                        "divida_liquida_ttm": cur["div_liq_ttm"],
                        "capex_total_ttm": cur["capex_ttm"],
                        "n_emissores": 4,
                    },
                }
            )

    return {"issuers": issuer_metrics, "big4": big4_by_q}, kpi_rows


def _compute_p5_cyber(
    quarterly: Mapping[str, Mapping[str, Mapping[str, Mapping[str, Any]]]],
    ref_quarter: str | None,
    in_sample: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Calcula P5.1 (RPO YoY e Receita YoY de CRWD e PANW) e P5.2 (ARR manual se presente)."""
    kpi_rows: list[dict[str, Any]] = []
    by_ticker: dict[str, dict[str, dict[str, Any]]] = {}

    for ticker in CIBER_TICKERS:
        t_periods = sort_quarters(list(quarterly.get(ticker, {}).keys()))
        rpo_yoy_map: dict[str, float] = {}
        rev_yoy_map: dict[str, float] = {}
        arr_yoy_map: dict[str, float] = {}
        t_out: dict[str, dict[str, Any]] = {}

        for p in t_periods:
            rpo = get_pit_quarter_value(quarterly, ticker, p, "rpo_total")
            rpo_prev = get_pit_quarter_value(quarterly, ticker, shift_quarter(p, -4), "rpo_total")
            rpo_yoy = safe_yoy(rpo, rpo_prev)

            rev = get_pit_quarter_value(quarterly, ticker, p, "receita_total")
            rev_prev = get_pit_quarter_value(quarterly, ticker, shift_quarter(p, -4), "receita_total")
            rev_yoy = safe_yoy(rev, rev_prev)
            rev_ttm = compute_pit_ttm(quarterly, ticker, p, "receita_total")
            rev_ttm_prev = compute_pit_ttm(quarterly, ticker, shift_quarter(p, -4), "receita_total")
            rev_ttm_yoy = safe_yoy(rev_ttm, rev_ttm_prev)

            arr_cur = get_pit_quarter_value(quarterly, ticker, p, "arr") or get_pit_quarter_value(
                quarterly, ticker, p, "ngs_arr"
            )
            arr_prev = get_pit_quarter_value(
                quarterly, ticker, shift_quarter(p, -4), "arr"
            ) or get_pit_quarter_value(quarterly, ticker, shift_quarter(p, -4), "ngs_arr")
            arr_yoy = safe_yoy(arr_cur, arr_prev)

            if rpo_yoy is not None:
                rpo_yoy_map[p] = rpo_yoy
            if rev_yoy is not None:
                rev_yoy_map[p] = rev_yoy
            if arr_yoy is not None:
                arr_yoy_map[p] = arr_yoy

            if rpo_yoy is None and rev_yoy is None and arr_yoy is None:
                continue
            t_out[p] = {
                "rpo_usd": rpo,
                "rpo_yoy": rpo_yoy,
                "rev_usd": rev,
                "rev_yoy": rev_yoy,
                "rev_ttm_yoy": rev_ttm_yoy,
                "arr_usd": arr_cur,
                "arr_yoy": arr_yoy,
            }

        for p, rec in t_out.items():
            prev_p = shift_quarter(p, -1)
            rec["rpo_delta_yoy"] = (
                round(rec["rpo_yoy"] - rpo_yoy_map[prev_p], 6)
                if (rec["rpo_yoy"] is not None and prev_p in rpo_yoy_map)
                else None
            )
            rec["rev_delta_yoy"] = (
                round(rec["rev_yoy"] - rev_yoy_map[prev_p], 6)
                if (rec["rev_yoy"] is not None and prev_p in rev_yoy_map)
                else None
            )
            if rec["rpo_yoy"] is not None:
                kpi_rows.append(
                    {
                        "kpi_id": "P5.1",
                        "entidade": ticker,
                        "periodo": p,
                        "valor": rec["rpo_yoy"],
                        "classe_dado": "B",
                        "cobertura_ok": 1,
                        "n_observacoes": 4,
                        "in_sample": in_sample,
                        "metadados": rec,
                    }
                )
            if rec["rev_yoy"] is not None:
                kpi_rows.append(
                    {
                        "kpi_id": "P5.1_REV_YOY",
                        "entidade": ticker,
                        "periodo": p,
                        "valor": rec["rev_yoy"],
                        "classe_dado": "B",
                        "cobertura_ok": 1,
                        "n_observacoes": 4,
                        "in_sample": in_sample,
                        "metadados": rec,
                    }
                )
            if rec["arr_yoy"] is not None:
                kpi_rows.append(
                    {
                        "kpi_id": "P5.2",
                        "entidade": ticker,
                        "periodo": p,
                        "valor": rec["arr_yoy"],
                        "classe_dado": "A",
                        "cobertura_ok": 1,
                        "n_observacoes": 4,
                        "in_sample": in_sample,
                        "metadados": rec,
                    }
                )

        if ref_quarter and (ref_quarter not in t_out or t_out[ref_quarter].get("arr_yoy") is None):
            kpi_rows.append(
                {
                    "kpi_id": "P5.2",
                    "entidade": ticker,
                    "periodo": ref_quarter,
                    "valor": None,
                    "valor_is_na": 1,
                    "motivo_na": f"ARR de plataforma de {ticker} (arr_ciberseguranca) ausente em manual_inputs.yaml.",
                    "classe_dado": "A",
                    "cobertura_ok": 0,
                    "n_observacoes": 0,
                    "in_sample": in_sample,
                    "metadados": {"ticker": ticker, "periodo": ref_quarter, "input_faltante": "arr_ciberseguranca"},
                }
            )
        by_ticker[ticker] = t_out

    return by_ticker, kpi_rows


def _compute_share_jusante(
    conn: sqlite3.Connection,
    quarterly: Mapping[str, Mapping[str, Mapping[str, Mapping[str, Any]]]],
    in_sample: int,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Calcula ponte ``Share_jusante`` via ``GrossProfit_TTM`` com universo constante entre t e t-1.

    Regras:
    - Numerador: cestas jusante (``SW_INCUMBENTES``, ``SW_USAGE_BASED``, ``CIBERSEGURANCA``, ``ROBOTICA`` EDGAR).
    - Denominador: cadeia completa excluindo ``HYPERSCALERS``, ``ESTENDIDA_CREDITO`` e ``CONTROLE``.
    - Exclui ``VST`` de forma consistente (não reporta GrossProfit GAAP) e ADRs Camada A (``ABB``, ``FANUY``).
    - Documenta explicitamente nos metadados se ``TSM``, ``ASML`` ou ``ASX`` ainda não estiverem em ``manual_inputs``.
    """
    ativos_rows = conn.execute(
        """
        SELECT ticker, cesta_codigo, cobertura_edgar, emissor_estrangeiro, camada_a_apenas
        FROM cfg_ativos
        WHERE ativo = 1
        ORDER BY ticker ASC
        """
    ).fetchall()

    jusante_tickers: set[str] = set()
    montante_tickers: set[str] = set()
    for r in ativos_rows:
        ticker = str(r["ticker"]).upper()
        cesta = str(r["cesta_codigo"]).upper()
        if cesta in SHARE_EXCLUDED_BASKETS or ticker in SHARE_EXCLUDED_TICKERS or int(r["camada_a_apenas"]) == 1:
            continue
        if cesta in SHARE_JUSANTE_BASKETS:
            jusante_tickers.add(ticker)
        elif cesta in SHARE_MONTANTE_BASKETS:
            montante_tickers.add(ticker)

    eligible_tickers = sorted(jusante_tickers | montante_tickers)
    gp_ttm_by_q: dict[str, dict[str, float]] = {}

    for ticker in eligible_tickers:
        for p in sort_quarters(list(quarterly.get(ticker, {}).keys())):
            gp_ttm = compute_pit_ttm(quarterly, ticker, p, "lucro_bruto")
            if gp_ttm is not None:
                gp_ttm_by_q.setdefault(p, {})[ticker] = gp_ttm

    kpi_rows: list[dict[str, Any]] = []
    share_by_q: dict[str, dict[str, Any]] = {}

    for p in sort_quarters(list(gp_ttm_by_q.keys())):
        cur_map = gp_ttm_by_q[p]
        prev_p = shift_quarter(p, -1)
        prev_map = gp_ttm_by_q.get(prev_p, {})

        # Universo disponível em t
        jus_t = [t for t in sorted(cur_map) if t in jusante_tickers]
        mon_t = [t for t in sorted(cur_map) if t in montante_tickers]
        gp_jus_t = sum(cur_map[t] for t in jus_t)
        gp_mon_t = sum(cur_map[t] for t in mon_t)
        gp_tot_t = gp_jus_t + gp_mon_t
        if not jus_t or not mon_t or gp_tot_t <= 0:
            continue

        share_t = round(gp_jus_t / gp_tot_t, 6)

        # Universo estritamente constante entre t e t-1
        common_tickers = sorted(set(cur_map.keys()) & set(prev_map.keys()))
        common_jus = [t for t in common_tickers if t in jusante_tickers]
        common_mon = [t for t in common_tickers if t in montante_tickers]

        share_t_const: float | None = None
        share_t1_const: float | None = None
        delta_qoq: float | None = None
        if common_jus and common_mon:
            c_jus_t = sum(cur_map[t] for t in common_jus)
            c_tot_t = sum(cur_map[t] for t in common_tickers)
            c_jus_t1 = sum(prev_map[t] for t in common_jus)
            c_tot_t1 = sum(prev_map[t] for t in common_tickers)
            if c_tot_t > 0 and c_tot_t1 > 0:
                share_t_const = round(c_jus_t / c_tot_t, 6)
                share_t1_const = round(c_jus_t1 / c_tot_t1, 6)
                delta_qoq = round(share_t_const - share_t1_const, 6)

        estrangeiros_incluidos = [t for t in FOREIGN_MANUAL_TICKERS if t in cur_map]
        estrangeiros_ausentes = [t for t in FOREIGN_MANUAL_TICKERS if t not in cur_map]
        nota_estrangeiros = (
            f"Emissores estrangeiros ausentes de manual_inputs.yaml em {p}: {', '.join(estrangeiros_ausentes)}."
            if estrangeiros_ausentes
            else "Todos os emissores estrangeiros (TSM, ASML, ASX) incluídos."
        )

        rec = {
            "periodo": p,
            "periodo_anterior": prev_p,
            "share_jusante": share_t,
            "share_jusante_constante_t": share_t_const,
            "share_jusante_constante_t1": share_t1_const,
            "delta_share_qoq": delta_qoq,
            "subindo_qoq": (delta_qoq > 0) if delta_qoq is not None else None,
            "gp_jusante_ttm": round(gp_jus_t, 6),
            "gp_montante_ttm": round(gp_mon_t, 6),
            "gp_total_ttm": round(gp_tot_t, 6),
            "n_jusante_t": len(jus_t),
            "n_montante_t": len(mon_t),
            "universo_jusante_t": jus_t,
            "universo_montante_t": mon_t,
            "universo_constante_t_t1": common_tickers,
            "n_universo_constante": len(common_tickers),
            "cestas_excluidas": list(SHARE_EXCLUDED_BASKETS),
            "excluidos_fixos": sorted(SHARE_EXCLUDED_TICKERS),
            "motivo_exclusao_vst": "VST não reporta GrossProfit GAAP no EDGAR; excluída de forma consistente.",
            "estrangeiros_incluidos": estrangeiros_incluidos,
            "estrangeiros_ausentes": estrangeiros_ausentes,
            "nota_estrangeiros": nota_estrangeiros,
            "metrica_base": "GrossProfit_TTM",
        }
        share_by_q[p] = rec
        kpi_rows.append(
            {
                "kpi_id": "SHARE_JUSANTE",
                "entidade": "CADEIA_EX_HYPERSCALERS",
                "periodo": p,
                "valor": share_t,
                "classe_dado": "B",
                "cobertura_ok": 1 if delta_qoq is not None else 0,
                "n_observacoes": len(common_tickers) if common_tickers else len(cur_map),
                "in_sample": in_sample,
                "metadados": rec,
            }
        )

    return share_by_q, kpi_rows


def compute_and_persist_engine_kpis(
    conn: sqlite3.Connection,
    *,
    data_ref: str | None = None,
    periodo_referencia: str | None = None,
    in_sample_cutoff: str = ENGINE_IN_SAMPLE_CUTOFF,
    run_id: int | None = None,
) -> dict[str, Any]:
    """Calcula e persiste de forma idempotente todos os KPIs derivados do Bloco 3B em ``kpi_valores``."""
    ref_iso = normalize_data_ref(data_ref)
    in_sample = is_in_sample_date(ref_iso, cutoff=in_sample_cutoff)
    bundle = load_pit_financial_bundle(conn, ref_iso)
    quarterly = bundle["quarterly"]
    monthly = bundle["monthly"]
    ref_quarter = resolve_reference_quarter(quarterly, explicit_quarter=periodo_referencia)

    p2_4_ctx, rows_p2_4 = _compute_p2_4_dio(quarterly, in_sample)
    ppi_ctx, rows_ppi = _compute_ppi_transformadores(conn, ref_iso, ref_quarter, in_sample)
    p2_2_ctx, rows_p2_2 = _compute_p2_2_tsmc_monthly(monthly, ref_quarter, ref_iso, in_sample)
    p3_1_ctx, rows_p3_1 = _compute_p3_1_cloud_rpo(quarterly, ref_quarter, in_sample)
    p3_2_ctx, rows_p3_2 = _compute_p3_2_usage_based(quarterly, ref_quarter, in_sample)
    p3_4_ctx, rows_p3_4 = _compute_p3_4_incumbent_rpo(quarterly, ref_quarter, in_sample)
    p4_ctx, rows_p4 = _compute_p4_big4_and_cloud_efficiency(quarterly, ref_quarter, in_sample)
    p5_ctx, rows_p5 = _compute_p5_cyber(quarterly, ref_quarter, in_sample)
    share_ctx, rows_share = _compute_share_jusante(conn, quarterly, in_sample)

    all_rows = [
        *rows_p2_4,
        *rows_ppi,
        *rows_p2_2,
        *rows_p3_1,
        *rows_p3_2,
        *rows_p3_4,
        *rows_p4,
        *rows_p5,
        *rows_share,
    ]
    inserted, ignored = persist_kpi_rows_idempotent(conn, all_rows, run_id=run_id)

    context = {
        "data_ref": ref_iso,
        "periodo_referencia": ref_quarter,
        "in_sample": in_sample,
        "bundle": bundle,
        "p2_2": p2_2_ctx,
        "p2_4": p2_4_ctx,
        "ppi": ppi_ctx,
        "p3_1": p3_1_ctx,
        "p3_2": p3_2_ctx,
        "p3_4": p3_4_ctx,
        "p4": p4_ctx,
        "p5": p5_ctx,
        "share_jusante": share_ctx,
    }

    resumo = {
        "periodo_referencia": ref_quarter,
        "ppi_serie": ppi_ctx.get("serie_id"),
        "ppi_ultimo_mes": ppi_ctx.get("latest_month"),
        "ppi_ultimo_yoy": ppi_ctx.get("latest_yoy"),
        "p2_4_count_ref": p2_4_ctx["count_by_quarter"].get(ref_quarter) if ref_quarter else None,
        "p3_2_ref": p3_2_ctx["accel_by_q"].get(ref_quarter) if ref_quarter else None,
        "p4_big4_ref": p4_ctx["big4"].get(ref_quarter) if ref_quarter else None,
        "share_jusante_ref": share_ctx.get(ref_quarter) if ref_quarter else None,
        "tsmc_meses_disponiveis": len(p2_2_ctx["sorted_months"]),
    }

    return {
        "data_ref": ref_iso,
        "periodo_referencia": ref_quarter,
        "in_sample": in_sample,
        "kpis_inseridos": inserted,
        "kpis_ignorados": ignored,
        "resumo": resumo,
        "context": context,
    }
