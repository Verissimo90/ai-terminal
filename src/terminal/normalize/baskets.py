"""Camada A — Cálculo das 12 cestas em EW_DIARIO_V1 e força relativa contra os controles.

Regras do contrato v1.1:
- Método ``EW_DIARIO_V1``: média aritmética dos retornos diários simples (usando ``close_ajustado =
  close_bruto * fator_ajuste`` de ``vw_precos_diarios_atuais``), rebalanceamento diário, base 100.
- Entrada de IPOs no meio da série (ex.: ``CRWV``): cada ativo entra no cálculo a partir do seu
  primeiro pregão com dado — no primeiro pregão entra na base de acompanhamento sem diluir o retorno
  do dia com 0%, e a partir do pregão seguinte contribui com seu retorno simples igualitário.
- Persistência idempotente em ``cestas_indice_diario`` com ``rs_vs_spx``, ``rs_vs_ndx``,
  ``rs_vs_ctrl_sp500_ew`` e ``rs_vs_ctrl_semis`` (fórmula ``Base100_cesta / Base100_ref``).
- Consulta pronta de força relativa contra ``CTRL_SP500_EW`` (``RSP``) e ``CTRL_SEMIS_EX_CESTA``
  nas janelas ``1M``, ``3M`` e ``12M``.
"""

from __future__ import annotations

import argparse
import calendar
import json
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any, Sequence

import pandas as pd

from terminal.db import (
    PROJECT_ROOT,
    finish_ingestion_run,
    init_db,
    start_ingestion_run,
    transaction,
    utc_now_iso,
)

METODO_PADRAO = "EW_DIARIO_V1"
BASE_INDICE = 100.0
CTRL_SP500_EW = "CTRL_SP500_EW"
CTRL_SEMIS_EX_CESTA = "CTRL_SEMIS_EX_CESTA"
DEFAULT_WINDOWS: tuple[tuple[str, int], ...] = (("1M", 1), ("3M", 3), ("12M", 12))
DEFAULT_LIVE_DB_PATH = PROJECT_ROOT / "data" / "ai_terminal.db"

_GROUP_ORDER = {"CENTRAL": 0, "SATELITE": 1, "ESTENDIDA": 2, "CONTROLE": 3}


def _subtract_calendar_months(ref_date: date, months: int) -> date:
    """Subtrai ``months`` meses calendário preservando último dia válido do mês."""
    total_months = (ref_date.year * 12 + (ref_date.month - 1)) - months
    target_year = total_months // 12
    target_month = (total_months % 12) + 1
    last_day = calendar.monthrange(target_year, target_month)[1]
    return date(target_year, target_month, min(ref_date.day, last_day))


def _load_adjusted_prices(
    conn: sqlite3.Connection,
    tickers: Sequence[str],
    *,
    fonte: str = "YFINANCE",
) -> pd.DataFrame:
    """Carrega matriz de ``close_ajustado`` (linhas = ``data_pregao``, colunas = ``ticker``)."""
    if not tickers:
        return pd.DataFrame()

    placeholders = ",".join("?" for _ in tickers)
    rows = conn.execute(
        f"""
        SELECT ticker, data_pregao, close_ajustado
        FROM vw_precos_diarios_atuais
        WHERE fonte = ? AND ticker IN ({placeholders})
        ORDER BY data_pregao ASC, ticker ASC
        """,
        [fonte, *tickers],
    ).fetchall()
    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame(rows, columns=["ticker", "data_pregao", "close_ajustado"])
    pivot = df.pivot(index="data_pregao", columns="ticker", values="close_ajustado")
    pivot = pivot.sort_index()
    return pivot


def compute_ew_daily_index(
    prices_df: pd.DataFrame,
    member_tickers: Sequence[str],
    *,
    base: float = BASE_INDICE,
) -> pd.DataFrame:
    """Calcula série diária ``EW_DIARIO_V1`` a partir de uma matriz de preços ajustados.

    Comportamento para IPOs no meio da série (ex.: ``CRWV``):
    - Na primeira data da cesta (``t = 0``), ``indice_base100 = base`` (100.0), ``retorno_diario = None``
      e ``n_ativos_validos`` = número de membros com preço válido nesse pregão.
    - Para cada ativo, seus retornos simples são calculados sobre seus próprios pregões observados
      (``s.dropna().pct_change()``). Assim, um ativo que faz IPO em ``t = k`` não possui retorno em
      ``t = k`` (não injeta 0% artificial) e passa a compor a média igualitária já em ``t = k + 1``
      a partir de seu primeiro pregão com dado.
    """
    cols_out = [
        "data_pregao",
        "retorno_diario",
        "indice_base100",
        "n_ativos_validos",
        "n_ativos_esperados",
        "cobertura_ok",
    ]
    n_esperados = len(member_tickers)
    if n_esperados == 0 or prices_df.empty:
        return pd.DataFrame(columns=cols_out)

    present_cols = [t for t in member_tickers if t in prices_df.columns]
    if not present_cols:
        return pd.DataFrame(columns=cols_out)

    sub = prices_df[present_cols].dropna(how="all").sort_index()
    if sub.empty:
        return pd.DataFrame(columns=cols_out)

    # Retorno diário simples por ativo sobre seus pregões observados
    returns_by_ticker: dict[str, pd.Series] = {}
    for col in present_cols:
        s = sub[col].dropna()
        if not s.empty:
            returns_by_ticker[col] = s.pct_change()
    returns_df = pd.DataFrame(returns_by_ticker, index=sub.index)

    dates = list(sub.index)
    records: list[dict[str, Any]] = []
    current_idx = float(base)

    # Dia 0 (base 100)
    first_date = str(dates[0])
    n_valid_day0 = int(sub.iloc[0].notna().sum())
    records.append(
        {
            "data_pregao": first_date,
            "retorno_diario": None,
            "indice_base100": current_idx,
            "n_ativos_validos": n_valid_day0,
            "n_ativos_esperados": n_esperados,
            "cobertura_ok": 1 if (n_valid_day0 == n_esperados and n_valid_day0 > 0) else 0,
        }
    )

    for dt in dates[1:]:
        row_rets = returns_df.loc[dt].dropna()
        n_valid = int(len(row_rets))
        if n_valid > 0:
            daily_ret = float(row_rets.mean())
            current_idx = current_idx * (1.0 + daily_ret)
            ret_val: float | None = daily_ret
        else:
            ret_val = 0.0
        records.append(
            {
                "data_pregao": str(dt),
                "retorno_diario": ret_val,
                "indice_base100": current_idx,
                "n_ativos_validos": n_valid,
                "n_ativos_esperados": n_esperados,
                "cobertura_ok": 1 if (n_valid == n_esperados and n_valid > 0) else 0,
            }
        )

    return pd.DataFrame.from_records(records, columns=cols_out)


def _compute_single_series_base100(series: pd.Series, base: float = BASE_INDICE) -> pd.Series:
    """Converte uma série de preços (ex.: benchmark SPX/NDX) em índice base 100."""
    clean = series.dropna().sort_index()
    if clean.empty:
        return pd.Series(dtype=float)
    first_val = float(clean.iloc[0])
    if first_val <= 0:
        return pd.Series(dtype=float)
    return (clean / first_val) * float(base)


def calculate_and_persist_baskets(
    conn: sqlite3.Connection,
    *,
    metodo: str = METODO_PADRAO,
    fonte: str = "YFINANCE",
    run_id: int | None = None,
    tipo_execucao: str = "MANUAL",
) -> dict[str, Any]:
    """Calcula todas as 12 cestas em ``EW_DIARIO_V1`` e persiste em ``cestas_indice_diario``."""
    owns_run = run_id is None
    if owns_run:
        run_id = start_ingestion_run(
            conn,
            fonte="CESTAS_EW_DIARIO_V1",
            tipo_execucao=tipo_execucao,
            parametros={"metodo": metodo, "fonte": fonte},
        )

    try:
        cestas = [
            dict(r)
            for r in conn.execute(
                "SELECT codigo, nome, grupo, metodo_calculo FROM cfg_cestas WHERE ativa = 1 ORDER BY codigo ASC"
            ).fetchall()
        ]
        ativos_rows = conn.execute(
            "SELECT ticker, cesta_codigo FROM cfg_ativos WHERE ativo = 1 ORDER BY ticker ASC"
        ).fetchall()

        members_by_cesta: dict[str, list[str]] = {c["codigo"]: [] for c in cestas}
        all_tickers: list[str] = []
        for row in ativos_rows:
            t = str(row["ticker"])
            c = str(row["cesta_codigo"])
            if c in members_by_cesta:
                members_by_cesta[c].append(t)
                all_tickers.append(t)

        benchmarks = [
            str(r["codigo"])
            for r in conn.execute("SELECT codigo FROM cfg_benchmarks WHERE ativo = 1").fetchall()
        ]
        prices_df = _load_adjusted_prices(conn, [*all_tickers, *benchmarks], fonte=fonte)

        basket_frames: dict[str, pd.DataFrame] = {}
        for cesta in cestas:
            codigo = str(cesta["codigo"])
            members = members_by_cesta.get(codigo, [])
            basket_frames[codigo] = compute_ew_daily_index(prices_df, members, base=BASE_INDICE)

        # Séries de referência base 100 para colunas rs_vs_*
        spx_idx = (
            _compute_single_series_base100(prices_df["SPX"])
            if "SPX" in prices_df.columns
            else pd.Series(dtype=float)
        )
        ndx_idx = (
            _compute_single_series_base100(prices_df["NDX"])
            if "NDX" in prices_df.columns
            else pd.Series(dtype=float)
        )
        ctrl_sp500_map = (
            dict(zip(basket_frames[CTRL_SP500_EW]["data_pregao"], basket_frames[CTRL_SP500_EW]["indice_base100"]))
            if CTRL_SP500_EW in basket_frames and not basket_frames[CTRL_SP500_EW].empty
            else {}
        )
        ctrl_semis_map = (
            dict(
                zip(
                    basket_frames[CTRL_SEMIS_EX_CESTA]["data_pregao"],
                    basket_frames[CTRL_SEMIS_EX_CESTA]["indice_base100"],
                )
            )
            if CTRL_SEMIS_EX_CESTA in basket_frames and not basket_frames[CTRL_SEMIS_EX_CESTA].empty
            else {}
        )
        spx_map = {str(k): float(v) for k, v in spx_idx.items()}
        ndx_map = {str(k): float(v) for k, v in ndx_idx.items()}

        now = utc_now_iso()
        total_upserted = 0
        summary_by_cesta: dict[str, dict[str, Any]] = {}

        upsert_sql = """
            INSERT INTO cestas_indice_diario (
                cesta_codigo, data_pregao, metodo, retorno_diario, indice_base100,
                n_ativos_validos, n_ativos_esperados, cobertura_ok,
                rs_vs_spx, rs_vs_ndx, rs_vs_ctrl_sp500_ew, rs_vs_ctrl_semis,
                run_id, calculado_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(cesta_codigo, data_pregao, metodo) DO UPDATE SET
                retorno_diario = excluded.retorno_diario,
                indice_base100 = excluded.indice_base100,
                n_ativos_validos = excluded.n_ativos_validos,
                n_ativos_esperados = excluded.n_ativos_esperados,
                cobertura_ok = excluded.cobertura_ok,
                rs_vs_spx = excluded.rs_vs_spx,
                rs_vs_ndx = excluded.rs_vs_ndx,
                rs_vs_ctrl_sp500_ew = excluded.rs_vs_ctrl_sp500_ew,
                rs_vs_ctrl_semis = excluded.rs_vs_ctrl_semis,
                run_id = excluded.run_id,
                calculado_em = excluded.calculado_em
        """

        def _safe_ratio(num: float, denom: float | None) -> float | None:
            if denom is None or denom <= 0:
                return None
            return round(num / denom, 8)

        with transaction(conn):
            for cesta in cestas:
                codigo = str(cesta["codigo"])
                df_b = basket_frames[codigo]
                if df_b.empty:
                    summary_by_cesta[codigo] = {
                        "n_pregoes": 0,
                        "data_inicial": None,
                        "data_final": None,
                        "indice_final": None,
                    }
                    continue

                for row in df_b.itertuples(index=False):
                    dt = str(row.data_pregao)
                    idx_val = float(row.indice_base100)
                    ret_val = None if (row.retorno_diario is None or pd.isna(row.retorno_diario)) else float(row.retorno_diario)
                    conn.execute(
                        upsert_sql,
                        (
                            codigo,
                            dt,
                            metodo,
                            ret_val,
                            idx_val,
                            int(row.n_ativos_validos),
                            int(row.n_ativos_esperados),
                            int(row.cobertura_ok),
                            _safe_ratio(idx_val, spx_map.get(dt)),
                            _safe_ratio(idx_val, ndx_map.get(dt)),
                            _safe_ratio(idx_val, ctrl_sp500_map.get(dt)),
                            _safe_ratio(idx_val, ctrl_semis_map.get(dt)),
                            run_id,
                            now,
                        ),
                    )
                    total_upserted += 1

                summary_by_cesta[codigo] = {
                    "n_pregoes": int(len(df_b)),
                    "data_inicial": str(df_b["data_pregao"].iloc[0]),
                    "data_final": str(df_b["data_pregao"].iloc[-1]),
                    "indice_final": round(float(df_b["indice_base100"].iloc[-1]), 4),
                    "n_ativos_esperados": int(df_b["n_ativos_esperados"].iloc[-1]),
                    "n_ativos_validos_ultimo": int(df_b["n_ativos_validos"].iloc[-1]),
                }

        if owns_run:
            finish_ingestion_run(
                conn,
                run_id=run_id,
                status="SUCESSO" if total_upserted > 0 else "PARCIAL",
                registros_inseridos=total_upserted,
                registros_ignorados=0,
            )

        return {
            "run_id": run_id,
            "metodo": metodo,
            "total_cestas": len(cestas),
            "registros_persistidos": total_upserted,
            "cestas": summary_by_cesta,
        }
    except Exception as exc:
        if owns_run:
            finish_ingestion_run(
                conn,
                run_id=run_id,
                status="FALHA",
                erro_resumo=f"{type(exc).__name__}: {exc}",
            )
        raise


def _parse_window_months(label: str) -> int:
    cleaned = label.strip().upper()
    if cleaned.endswith("M") and cleaned[:-1].isdigit():
        return int(cleaned[:-1])
    raise ValueError(f"Janela inválida '{label}'; esperado formato como '1M', '3M', '12M'.")


def query_relative_strength(
    conn: sqlite3.Connection,
    *,
    as_of_date: str | None = None,
    windows: Sequence[str] = ("1M", "3M", "12M"),
    metodo: str = METODO_PADRAO,
    cestas: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Consulta força relativa das cestas contra ``CTRL_SP500_EW`` e ``CTRL_SEMIS_EX_CESTA`` (1M, 3M, 12M).

    Para cada janela (``1M``, ``3M``, ``12M``), busca a última data de pregão comum ``t0 <= cutoff``
    entre a cesta e o controle, garantindo comparação alinhada nas mesmas datas ``[t0, as_of_date]``:
    - ``retorno_cesta = I_cesta(t) / I_cesta(t0) - 1``
    - ``retorno_controle = I_ctrl(t) / I_ctrl(t0) - 1``
    - ``rs_ratio = (1 + retorno_cesta) / (1 + retorno_controle)``  (> 1.0 = outperformance)
    - ``rs_pct = rs_ratio - 1.0``
    - ``excesso_retorno = retorno_cesta - retorno_controle``
    """
    window_specs = [(w.strip().upper(), _parse_window_months(w)) for w in windows]

    if as_of_date is None:
        max_row = conn.execute(
            "SELECT MAX(data_pregao) AS max_dt FROM cestas_indice_diario WHERE metodo = ?",
            (metodo,),
        ).fetchone()
        if max_row is None or max_row["max_dt"] is None:
            return []
        ref_date_str = str(max_row["max_dt"])
    else:
        ref_date_str = as_of_date.strip()[:10]
    ref_dt = date.fromisoformat(ref_date_str)

    # Carrega todas as séries necessárias (cestas solicitadas + 2 controles) até ref_date_str
    cesta_meta_rows = conn.execute(
        """
        SELECT codigo, nome, grupo, pilar, cadeia_valor, entra_no_score
        FROM cfg_cestas
        WHERE ativa = 1
        """
    ).fetchall()
    meta_by_code = {str(r["codigo"]): dict(r) for r in cesta_meta_rows}

    if cestas is not None:
        target_codes = [c.strip().upper() for c in cestas if c.strip().upper() in meta_by_code]
    else:
        target_codes = list(meta_by_code.keys())

    target_codes.sort(key=lambda c: (_GROUP_ORDER.get(meta_by_code[c]["grupo"], 99), c))

    fetch_codes = sorted(set([*target_codes, CTRL_SP500_EW, CTRL_SEMIS_EX_CESTA]))
    placeholders = ",".join("?" for _ in fetch_codes)
    idx_rows = conn.execute(
        f"""
        SELECT cesta_codigo, data_pregao, indice_base100
        FROM cestas_indice_diario
        WHERE metodo = ?
          AND data_pregao <= ?
          AND cesta_codigo IN ({placeholders})
        ORDER BY cesta_codigo ASC, data_pregao ASC
        """,
        [metodo, ref_date_str, *fetch_codes],
    ).fetchall()

    series_by_cesta: dict[str, list[tuple[str, float]]] = {c: [] for c in fetch_codes}
    map_by_cesta: dict[str, dict[str, float]] = {c: {} for c in fetch_codes}
    for r in idx_rows:
        code = str(r["cesta_codigo"])
        dt = str(r["data_pregao"])
        val = float(r["indice_base100"])
        series_by_cesta[code].append((dt, val))
        map_by_cesta[code][dt] = val

    def _window_return(code: str, end_dt: str, cutoff_str: str) -> tuple[str | None, float | None]:
        pts = series_by_cesta.get(code, [])
        if not pts:
            return None, None
        end_val = map_by_cesta[code].get(end_dt)
        if end_val is None or end_val <= 0:
            return None, None
        anchor_dt = None
        anchor_val = None
        for dt, val in pts:
            if dt <= cutoff_str:
                anchor_dt = dt
                anchor_val = val
            else:
                break
        if anchor_dt is None or anchor_val is None or anchor_val <= 0:
            return None, None
        return anchor_dt, (end_val / anchor_val) - 1.0

    def _window_pair_rs(cesta_code: str, ctrl_code: str, ref_str: str, months: int) -> dict[str, Any] | None:
        cesta_map = map_by_cesta.get(cesta_code, {})
        ctrl_map = map_by_cesta.get(ctrl_code, {})
        common_end_candidates = [dt for dt in cesta_map if dt <= ref_str and dt in ctrl_map]
        if not common_end_candidates:
            return None
        end_dt = max(common_end_candidates)
        cesta_end = cesta_map[end_dt]
        ctrl_end = ctrl_map[end_dt]
        if cesta_end <= 0 or ctrl_end <= 0:
            return None

        # Última data comum <= (end_dt - months)
        pair_cutoff = _subtract_calendar_months(date.fromisoformat(end_dt), months).isoformat()
        common_candidates = [dt for dt in cesta_map if dt <= pair_cutoff and dt in ctrl_map]
        if not common_candidates:
            return None
        t0 = max(common_candidates)
        cesta_start = cesta_map[t0]
        ctrl_start = ctrl_map[t0]
        if cesta_start <= 0 or ctrl_start <= 0:
            return None

        ret_cesta = (cesta_end / cesta_start) - 1.0
        ret_ctrl = (ctrl_end / ctrl_start) - 1.0
        rs_ratio = (1.0 + ret_cesta) / (1.0 + ret_ctrl)
        return {
            "data_inicio": t0,
            "data_fim": end_dt,
            "retorno_cesta": round(ret_cesta, 6),
            "retorno_controle": round(ret_ctrl, 6),
            "rs_ratio": round(rs_ratio, 6),
            "rs_pct": round(rs_ratio - 1.0, 6),
            "excesso_retorno": round(ret_cesta - ret_ctrl, 6),
        }

    results: list[dict[str, Any]] = []
    for code in target_codes:
        meta = meta_by_code[code]
        pts = series_by_cesta.get(code, [])
        if not pts:
            continue
        cesta_end_dt, cesta_end_val = pts[-1]
        cesta_end_date = date.fromisoformat(cesta_end_dt)

        janelas_dict: dict[str, Any] = {}
        flat_fields: dict[str, Any] = {}

        for label, months in window_specs:
            cutoff_str = _subtract_calendar_months(cesta_end_date, months).isoformat()
            anchor_dt, ret_c = _window_return(code, cesta_end_dt, cutoff_str)
            vs_sp500_ew = _window_pair_rs(code, CTRL_SP500_EW, ref_date_str, months)
            vs_semis = _window_pair_rs(code, CTRL_SEMIS_EX_CESTA, ref_date_str, months)

            janelas_dict[label] = {
                "data_inicio": anchor_dt,
                "retorno_cesta": round(ret_c, 6) if ret_c is not None else None,
                "vs_ctrl_sp500_ew": vs_sp500_ew,
                "vs_ctrl_semis": vs_semis,
            }

            w_key = label.lower()
            flat_fields[f"ret_{w_key}"] = round(ret_c, 6) if ret_c is not None else None
            flat_fields[f"rs_vs_ctrl_sp500_ew_{w_key}"] = vs_sp500_ew["rs_ratio"] if vs_sp500_ew else None
            flat_fields[f"spread_vs_ctrl_sp500_ew_{w_key}"] = (
                vs_sp500_ew["excesso_retorno"] if vs_sp500_ew else None
            )
            flat_fields[f"rs_vs_ctrl_semis_{w_key}"] = vs_semis["rs_ratio"] if vs_semis else None
            flat_fields[f"spread_vs_ctrl_semis_{w_key}"] = vs_semis["excesso_retorno"] if vs_semis else None

        results.append(
            {
                "cesta_codigo": code,
                "nome": meta["nome"],
                "grupo": meta["grupo"],
                "pilar": meta["pilar"],
                "cadeia_valor": meta["cadeia_valor"],
                "entra_no_score": bool(meta["entra_no_score"]),
                "data_ref": cesta_end_dt,
                "indice_base100": round(cesta_end_val, 4),
                "janelas": janelas_dict,
                **flat_fields,
            }
        )

    return results


def summarize_baskets_coverage(
    conn: sqlite3.Connection,
    *,
    metodo: str = METODO_PADRAO,
    fonte: str = "YFINANCE",
) -> list[dict[str, Any]]:
    """Retorna tabela resumida de cobertura das 12 cestas (datas, ativos com dado, gaps)."""
    rows = conn.execute(
        """
        SELECT
            c.codigo AS cesta_codigo,
            c.nome,
            c.grupo,
            COUNT(DISTINCT a.ticker) AS n_ativos_esperados,
            COUNT(DISTINCT p.ticker) AS n_ativos_com_dado
        FROM cfg_cestas c
        JOIN cfg_ativos a ON a.cesta_codigo = c.codigo AND a.ativo = 1
        LEFT JOIN (
            SELECT DISTINCT ticker FROM vw_precos_diarios_atuais WHERE fonte = ?
        ) p ON p.ticker = a.ticker
        WHERE c.ativa = 1
        GROUP BY c.codigo, c.nome, c.grupo
        """,
        (fonte,),
    ).fetchall()

    idx_stats = {
        str(r["cesta_codigo"]): dict(r)
        for r in conn.execute(
            """
            SELECT
                cesta_codigo,
                MIN(data_pregao) AS data_inicial,
                MAX(data_pregao) AS data_final,
                COUNT(*) AS n_pregoes,
                SUM(cobertura_ok) AS pregoes_cobertura_ok
            FROM cestas_indice_diario
            WHERE metodo = ?
            GROUP BY cesta_codigo
            """,
            (metodo,),
        ).fetchall()
    }

    # Conta violações de gap do run mais recente de YFINANCE
    latest_run = conn.execute(
        "SELECT MAX(run_id) AS run_id FROM ingestao_runs WHERE fonte = 'YFINANCE'"
    ).fetchone()
    latest_run_id = latest_run["run_id"] if latest_run else None

    gaps_by_cesta: dict[str, int] = {}
    if latest_run_id is not None:
        gap_rows = conn.execute(
            """
            SELECT a.cesta_codigo, COUNT(*) AS n_gaps
            FROM qualidade_dados_log q
            JOIN cfg_ativos a ON a.ticker = q.chave_entidade
            WHERE q.run_id = ? AND q.regra = 'GAP_MAX_DIAS_UTEIS'
            GROUP BY a.cesta_codigo
            """,
            (latest_run_id,),
        ).fetchall()
        gaps_by_cesta = {str(r["cesta_codigo"]): int(r["n_gaps"]) for r in gap_rows}

    summary: list[dict[str, Any]] = []
    for r in rows:
        code = str(r["cesta_codigo"])
        st = idx_stats.get(code, {})
        summary.append(
            {
                "cesta_codigo": code,
                "nome": r["nome"],
                "grupo": r["grupo"],
                "data_inicial": st.get("data_inicial"),
                "data_final": st.get("data_final"),
                "n_pregoes": int(st.get("n_pregoes") or 0),
                "n_ativos_com_dado": int(r["n_ativos_com_dado"]),
                "n_ativos_esperados": int(r["n_ativos_esperados"]),
                "pregoes_cobertura_ok": int(st.get("pregoes_cobertura_ok") or 0),
                "violacoes_gap": gaps_by_cesta.get(code, 0),
            }
        )

    summary.sort(key=lambda x: (_GROUP_ORDER.get(x["grupo"], 99), x["cesta_codigo"]))
    return summary


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Calcula índices EW_DIARIO_V1 das 12 cestas.")
    parser.add_argument("--db", type=Path, default=DEFAULT_LIVE_DB_PATH, help="Caminho da base SQLite.")
    args = parser.parse_args(argv)

    conn = init_db(db_path=args.db)
    try:
        res = calculate_and_persist_baskets(conn)
        rs = query_relative_strength(conn)
        print(json.dumps({"calculo": res, "forca_relativa_count": len(rs)}, indent=2, ensure_ascii=False))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
