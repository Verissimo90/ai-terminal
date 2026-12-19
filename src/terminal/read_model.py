"""Camada de leitura pura (somente leitura SQLite) para a interface Streamlit do MVP 1.

Disciplina:
- Abre o SQLite exclusivamente em modo read-only (``mode=ro``), nunca muta a base nem aciona APIs externas.
- Depende apenas da biblioteca padrão, ``pandas`` e módulos puros de normalização (sem ``yaml``/``requests``/``yfinance``).
"""

from __future__ import annotations

import calendar
import json
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any, Sequence

import pandas as pd

from terminal.normalize.fundamentals import (
    HYPERSCALER_TICKERS,
    load_hyperscaler_ttm_from_db,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "ai_terminal.db"
METODO_PADRAO = "EW_DIARIO_V1"
CTRL_SP500_EW = "CTRL_SP500_EW"
CTRL_SEMIS_EX_CESTA = "CTRL_SEMIS_EX_CESTA"
_GROUP_ORDER = {"CENTRAL": 0, "SATELITE": 1, "ESTENDIDA": 2, "CONTROLE": 3}


def open_readonly_connection(db_path: Path | str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """Abre conexão SQLite estritamente somente leitura (``mode=ro``)."""
    resolved = Path(db_path).resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"Base SQLite não encontrada: {resolved}")
    uri = f"file:{resolved.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON;")
    return conn


def _subtract_calendar_months(ref_date: date, months: int) -> date:
    total_months = (ref_date.year * 12 + (ref_date.month - 1)) - months
    target_year = total_months // 12
    target_month = (total_months % 12) + 1
    last_day = calendar.monthrange(target_year, target_month)[1]
    return date(target_year, target_month, min(ref_date.day, last_day))


def load_db_status(db_path: Path | str = DEFAULT_DB_PATH) -> dict[str, Any]:
    """Carrega metadados rápidos da última atualização de preços e EDGAR no SQLite local."""
    conn = open_readonly_connection(db_path)
    try:
        price_max = conn.execute(
            "SELECT MAX(data_pregao) AS dt FROM cestas_indice_diario WHERE metodo = ?",
            (METODO_PADRAO,),
        ).fetchone()
        edgar_meta = conn.execute(
            """
            SELECT MAX(filed_at) AS max_filed, COUNT(*) AS total_rows
            FROM fatos_edgar
            WHERE tipo_periodo = 'Q'
            """
        ).fetchone()
        runs = conn.execute(
            """
            SELECT fonte, status, finalizado_em, registros_inseridos
            FROM ingestao_runs
            WHERE status IN ('SUCESSO', 'PARCIAL')
            ORDER BY run_id DESC
            LIMIT 10
            """
        ).fetchall()
        last_by_source: dict[str, dict[str, Any]] = {}
        for r in runs:
            src = str(r["fonte"])
            if src not in last_by_source:
                last_by_source[src] = dict(r)
        return {
            "ultimo_pregao": price_max["dt"] if price_max else None,
            "ultimo_filed_edgar": edgar_meta["max_filed"] if edgar_meta else None,
            "fatos_edgar_q": int(edgar_meta["total_rows"] or 0) if edgar_meta else 0,
            "ultimas_execucoes": last_by_source,
        }
    finally:
        conn.close()


def load_baskets_daily(db_path: Path | str = DEFAULT_DB_PATH) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Retorna ``(meta_cestas_df, series_diarias_df)`` das 12 cestas ``EW_DIARIO_V1``."""
    conn = open_readonly_connection(db_path)
    try:
        meta_rows = conn.execute(
            """
            SELECT codigo, nome, grupo, pilar, cadeia_valor, entra_no_score
            FROM cfg_cestas
            WHERE ativa = 1
            ORDER BY codigo ASC
            """
        ).fetchall()
        meta_df = pd.DataFrame([dict(r) for r in meta_rows])
        if not meta_df.empty:
            meta_df["_ord"] = meta_df["grupo"].map(lambda g: _GROUP_ORDER.get(g, 99))
            meta_df = meta_df.sort_values(["_ord", "codigo"]).drop(columns=["_ord"]).reset_index(drop=True)

        series_rows = conn.execute(
            """
            SELECT
                c.cesta_codigo,
                m.nome,
                m.grupo,
                m.pilar,
                c.data_pregao,
                c.retorno_diario,
                c.indice_base100,
                c.n_ativos_validos,
                c.n_ativos_esperados,
                c.cobertura_ok,
                c.rs_vs_ctrl_sp500_ew,
                c.rs_vs_ctrl_semis
            FROM cestas_indice_diario c
            JOIN cfg_cestas m ON m.codigo = c.cesta_codigo
            WHERE c.metodo = ?
            ORDER BY c.data_pregao ASC, c.cesta_codigo ASC
            """,
            (METODO_PADRAO,),
        ).fetchall()
        series_df = pd.DataFrame([dict(r) for r in series_rows])
        return meta_df, series_df
    finally:
        conn.close()


def load_baskets_summary_and_rs(
    db_path: Path | str = DEFAULT_DB_PATH,
    *,
    windows: Sequence[tuple[str, int]] = (("1M", 1), ("3M", 3), ("12M", 12)),
) -> pd.DataFrame:
    """Calcula tabela compacta de retornos (1M/3M/12M), cobertura e força relativa contra os 2 controles."""
    conn = open_readonly_connection(db_path)
    try:
        meta_rows = conn.execute(
            """
            SELECT
                c.codigo AS cesta_codigo,
                c.nome,
                c.grupo,
                c.pilar,
                c.cadeia_valor,
                c.entra_no_score,
                COUNT(DISTINCT a.ticker) AS n_ativos_esperados,
                COUNT(DISTINCT p.ticker) AS n_ativos_com_dado
            FROM cfg_cestas c
            JOIN cfg_ativos a ON a.cesta_codigo = c.codigo AND a.ativo = 1
            LEFT JOIN (
                SELECT DISTINCT ticker FROM vw_precos_diarios_atuais WHERE fonte = 'YFINANCE'
            ) p ON p.ticker = a.ticker
            WHERE c.ativa = 1
            GROUP BY c.codigo, c.nome, c.grupo, c.pilar, c.cadeia_valor, c.entra_no_score
            """
        ).fetchall()
        if not meta_rows:
            return pd.DataFrame()

        idx_rows = conn.execute(
            """
            SELECT cesta_codigo, data_pregao, indice_base100, cobertura_ok
            FROM cestas_indice_diario
            WHERE metodo = ?
            ORDER BY cesta_codigo ASC, data_pregao ASC
            """,
            (METODO_PADRAO,),
        ).fetchall()

        latest_run = conn.execute(
            "SELECT MAX(run_id) AS run_id FROM ingestao_runs WHERE fonte = 'YFINANCE'"
        ).fetchone()
        latest_run_id = latest_run["run_id"] if latest_run else None
        gaps_by_cesta: dict[str, int] = {}
        if latest_run_id is not None:
            for r in conn.execute(
                """
                SELECT a.cesta_codigo, COUNT(*) AS n_gaps
                FROM qualidade_dados_log q
                JOIN cfg_ativos a ON a.ticker = q.chave_entidade
                WHERE q.run_id = ? AND q.regra = 'GAP_MAX_DIAS_UTEIS'
                GROUP BY a.cesta_codigo
                """,
                (latest_run_id,),
            ).fetchall():
                gaps_by_cesta[str(r["cesta_codigo"])] = int(r["n_gaps"])

        series_map: dict[str, dict[str, float]] = {}
        cov_stats: dict[str, tuple[int, int]] = {}
        for r in idx_rows:
            code = str(r["cesta_codigo"])
            series_map.setdefault(code, {})[str(r["data_pregao"])] = float(r["indice_base100"])
            tot, ok = cov_stats.get(code, (0, 0))
            cov_stats[code] = (tot + 1, ok + int(r["cobertura_ok"]))

        def _window_ret(code: str, months: int) -> float | None:
            smap = series_map.get(code, {})
            if not smap:
                return None
            end_dt = max(smap.keys())
            cutoff = _subtract_calendar_months(date.fromisoformat(end_dt), months).isoformat()
            cands = [d for d in smap if d <= cutoff]
            if not cands:
                return None
            t0 = max(cands)
            v0, v1 = smap[t0], smap[end_dt]
            return (v1 / v0) - 1.0 if v0 > 0 else None

        def _pair_rs(cesta_code: str, ctrl_code: str, months: int) -> tuple[float | None, float | None]:
            cmap = series_map.get(cesta_code, {})
            rmap = series_map.get(ctrl_code, {})
            common = [d for d in cmap if d in rmap]
            if not common:
                return None, None
            end_dt = max(common)
            cutoff = _subtract_calendar_months(date.fromisoformat(end_dt), months).isoformat()
            cands = [d for d in common if d <= cutoff]
            if not cands:
                return None, None
            t0 = max(cands)
            r_c = (cmap[end_dt] / cmap[t0]) - 1.0
            r_ctrl = (rmap[end_dt] / rmap[t0]) - 1.0
            rs_ratio = (1.0 + r_c) / (1.0 + r_ctrl)
            excess = r_c - r_ctrl
            return rs_ratio, excess

        rows_out: list[dict[str, Any]] = []
        for m in meta_rows:
            code = str(m["cesta_codigo"])
            smap = series_map.get(code, {})
            last_dt = max(smap.keys()) if smap else None
            last_idx = smap[last_dt] if last_dt else None
            n_pregoes, n_ok = cov_stats.get(code, (0, 0))
            cov_pct = (n_ok / n_pregoes) if n_pregoes > 0 else 0.0
            n_exp = int(m["n_ativos_esperados"])
            n_com = int(m["n_ativos_com_dado"])
            gaps = gaps_by_cesta.get(code, 0)

            rec: dict[str, Any] = {
                "cesta_codigo": code,
                "nome": str(m["nome"]),
                "grupo": str(m["grupo"]),
                "pilar": str(m["pilar"]),
                "cadeia_valor": str(m["cadeia_valor"]),
                "data_ref": last_dt,
                "indice_base100": round(last_idx, 2) if last_idx is not None else None,
                "ativos_cobertura": f"{n_com}/{n_exp}",
                "cobertura_ok_pct": round(cov_pct, 4),
                "violacoes_gap": gaps,
                "status_cobertura": (
                    "OK" if (n_com == n_exp and gaps == 0) else ("Parcial (IPO)" if n_com == n_exp else "Incompleto")
                ),
            }
            for w_label, months in windows:
                wk = w_label.lower()
                rec[f"ret_{wk}"] = _window_ret(code, months)
                rs_sp, ex_sp = _pair_rs(code, CTRL_SP500_EW, months)
                rs_sm, ex_sm = _pair_rs(code, CTRL_SEMIS_EX_CESTA, months)
                rec[f"rs_sp500_{wk}"] = rs_sp
                rec[f"spread_sp500_{wk}"] = ex_sp
                rec[f"rs_semis_{wk}"] = rs_sm
                rec[f"spread_semis_{wk}"] = ex_sm

            rows_out.append(rec)

        df = pd.DataFrame(rows_out)
        df["_ord"] = df["grupo"].map(lambda g: _GROUP_ORDER.get(g, 99))
        df = df.sort_values(["_ord", "cesta_codigo"]).drop(columns=["_ord"]).reset_index(drop=True)
        return df
    finally:
        conn.close()


def compute_basket_spread_series(
    series_df: pd.DataFrame,
    numerator_code: str,
    denominator_code: str,
) -> pd.DataFrame:
    """Calcula série diária da razão relativa ``Base100_num / Base100_den`` (normalizada em 100 no início)."""
    if series_df.empty:
        return pd.DataFrame(columns=["data_pregao", "ratio", "ratio_base100"])
    piv = series_df.pivot(index="data_pregao", columns="cesta_codigo", values="indice_base100").sort_index()
    if numerator_code not in piv.columns or denominator_code not in piv.columns:
        return pd.DataFrame(columns=["data_pregao", "ratio", "ratio_base100"])
    sub = piv[[numerator_code, denominator_code]].dropna()
    if sub.empty:
        return pd.DataFrame(columns=["data_pregao", "ratio", "ratio_base100"])
    ratio = sub[numerator_code] / sub[denominator_code]
    base100 = (ratio / float(ratio.iloc[0])) * 100.0
    out = pd.DataFrame(
        {
            "data_pregao": sub.index.astype(str),
            "ratio": ratio.round(4).values,
            "ratio_base100": base100.round(2).values,
        }
    )
    return out


def compute_window_spread(
    series_df: pd.DataFrame,
    numerator_code: str,
    denominator_code: str,
    months: int,
) -> dict[str, Any] | None:
    """Calcula retorno da ponta A, ponta B, excesso (A - B) e razão RS na janela de ``months`` meses."""
    if series_df.empty:
        return None
    piv = series_df.pivot(index="data_pregao", columns="cesta_codigo", values="indice_base100").sort_index()
    if numerator_code not in piv.columns or denominator_code not in piv.columns:
        return None
    sub = piv[[numerator_code, denominator_code]].dropna()
    if sub.empty:
        return None
    end_dt = str(sub.index[-1])
    cutoff = _subtract_calendar_months(date.fromisoformat(end_dt), months).isoformat()
    cands = [str(d) for d in sub.index if str(d) <= cutoff]
    if not cands:
        return None
    t0 = max(cands)
    ret_num = float(sub.loc[end_dt, numerator_code] / sub.loc[t0, numerator_code]) - 1.0
    ret_den = float(sub.loc[end_dt, denominator_code] / sub.loc[t0, denominator_code]) - 1.0
    rs_ratio = (1.0 + ret_num) / (1.0 + ret_den)
    return {
        "data_inicio": t0,
        "data_fim": end_dt,
        "ret_num": ret_num,
        "ret_den": ret_den,
        "spread": ret_num - ret_den,
        "rs_ratio": rs_ratio,
    }


def load_hyperscalers_ttm(
    db_path: Path | str = DEFAULT_DB_PATH,
    *,
    min_periodo: str = "2021Q1",
) -> pd.DataFrame:
    """Lê fatos trimestrais dos 4 hyperscalers no SQLite local (somente leitura) e calcula TTM + Big4."""
    conn = open_readonly_connection(db_path)
    try:
        return load_hyperscaler_ttm_from_db(
            conn,
            tickers=HYPERSCALER_TICKERS,
            min_periodo=min_periodo,
            include_big4=True,
        )
    finally:
        conn.close()


def _safe_json_loads(raw: Any) -> dict[str, Any]:
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def load_audit_diagnostics(db_path: Path | str = DEFAULT_DB_PATH) -> dict[str, Any]:
    """Lê diagnóstico rápido de auditoria (ABBNY, Stooq, cobertura e notas EDGAR) em modo read-only."""
    conn = open_readonly_connection(db_path)
    try:
        cestas_cfg = conn.execute(
            "SELECT COUNT(*) AS n FROM cfg_cestas WHERE ativa = 1"
        ).fetchone()
        ativos_cfg = conn.execute(
            "SELECT COUNT(*) AS n FROM cfg_ativos WHERE ativo = 1"
        ).fetchone()

        # Status da ABB / ABBNY
        abb_cfg = conn.execute(
            """
            SELECT ticker, ticker_fonte_preco, ticker_stooq, otc, gap_max_dias_uteis
            FROM cfg_ativos
            WHERE ticker = 'ABB'
            """
        ).fetchone()
        abb_price = conn.execute(
            """
            SELECT COUNT(DISTINCT data_pregao) AS n_pregoes,
                   MIN(data_pregao) AS primeiro_pregao,
                   MAX(data_pregao) AS ultimo_pregao
            FROM precos_diarios
            WHERE ticker = 'ABB' AND fonte = 'YFINANCE'
            """
        ).fetchone()
        abb_log = conn.execute(
            """
            SELECT run_id, severidade, regra, detalhes, criado_em
            FROM qualidade_dados_log
            WHERE chave_entidade = 'ABB' AND regra = 'VALIDACAO_SIMBOLO_PRECO'
            ORDER BY id DESC
            LIMIT 1
            """
        ).fetchone()
        abb_log_details = _safe_json_loads(abb_log["detalhes"]) if abb_log else {}

        abb_info: dict[str, Any] = {
            "ticker": "ABB",
            "ticker_fonte_preco": str(abb_cfg["ticker_fonte_preco"]) if abb_cfg else None,
            "otc": bool(abb_cfg["otc"]) if abb_cfg else False,
            "gap_max_dias_uteis": int(abb_cfg["gap_max_dias_uteis"]) if abb_cfg else None,
            "pregoes_coletados": int(abb_price["n_pregoes"] or 0) if abb_price else 0,
            "primeiro_pregao": abb_price["primeiro_pregao"] if abb_price else None,
            "ultimo_pregao": abb_price["ultimo_pregao"] if abb_price else None,
            "validacao_status": abb_log_details.get("status"),
            "simbolo_validado": abb_log_details.get("simbolo_validado")
            or (str(abb_cfg["ticker_fonte_preco"]) if abb_cfg else None),
            "fallback_ativado": bool(abb_log_details.get("fallback_ativado", False)),
        }

        # Status Stooq (preços + precos_validacao_cruzada + qualidade_dados_log)
        stooq_prices = conn.execute(
            "SELECT COUNT(*) AS n FROM precos_diarios WHERE fonte = 'STOOQ'"
        ).fetchone()
        cross_rows = conn.execute(
            """
            SELECT status, COUNT(*) AS n
            FROM precos_validacao_cruzada
            GROUP BY status
            """
        ).fetchall()
        cross_counts = {str(r["status"]): int(r["n"]) for r in cross_rows}

        latest_yf_run = conn.execute(
            "SELECT MAX(run_id) AS run_id FROM ingestao_runs WHERE fonte = 'YFINANCE'"
        ).fetchone()
        yf_run_id = latest_yf_run["run_id"] if latest_yf_run else None

        if yf_run_id is not None:
            stooq_logs = conn.execute(
                """
                SELECT chave_entidade, severidade, regra, detalhes, criado_em
                FROM qualidade_dados_log
                WHERE entidade = 'VALIDACAO_STOOQ' AND run_id = ?
                ORDER BY id DESC
                """,
                (yf_run_id,),
            ).fetchall()
        else:
            stooq_logs = conn.execute(
                """
                SELECT chave_entidade, severidade, regra, detalhes, criado_em
                FROM qualidade_dados_log
                WHERE entidade = 'VALIDACAO_STOOQ'
                ORDER BY id DESC
                LIMIT 20
                """
            ).fetchall()

        cb_event = next((r for r in stooq_logs if r["regra"] == "STOOQ_CIRCUIT_BREAKER"), None)
        fail_events = [r for r in stooq_logs if r["regra"] == "STOOQ_FALHA_COLETA"]
        rate_limit_events = [r for r in stooq_logs if "RATE_LIMIT" in str(r["regra"]).upper()]

        stooq_info: dict[str, Any] = {
            "n_precos_stooq": int(stooq_prices["n"] or 0) if stooq_prices else 0,
            "validacao_cruzada_counts": cross_counts,
            "total_pares_validacao": sum(cross_counts.values()),
            "circuit_breaker_ativado": cb_event is not None,
            "circuit_breaker_motivo": _safe_json_loads(cb_event["detalhes"]).get("motivo")
            if cb_event
            else None,
            "falhas_coleta": len(fail_events),
            "rate_limit_eventos": len(rate_limit_events),
            "tickers_falha": [str(r["chave_entidade"]) for r in fail_events],
        }

        # Notas de qualidade do último run EDGAR
        latest_edgar_run = conn.execute(
            "SELECT MAX(run_id) AS run_id FROM ingestao_runs WHERE fonte = 'SEC_EDGAR'"
        ).fetchone()
        edgar_run_id = latest_edgar_run["run_id"] if latest_edgar_run else None
        edgar_notes: list[dict[str, Any]] = []
        if edgar_run_id is not None:
            rows_eq = conn.execute(
                """
                SELECT chave_entidade, severidade, regra, detalhes
                FROM qualidade_dados_log
                WHERE entidade = 'EDGAR' AND run_id = ?
                ORDER BY id ASC
                """,
                (edgar_run_id,),
            ).fetchall()
            for r in rows_eq:
                edgar_notes.append(
                    {
                        "ticker": str(r["chave_entidade"]),
                        "severidade": str(r["severidade"]),
                        "regra": str(r["regra"]),
                        "detalhes": _safe_json_loads(r["detalhes"]),
                    }
                )

        return {
            "cestas_esperadas": int(cestas_cfg["n"] or 0) if cestas_cfg else 0,
            "ativos_esperados": int(ativos_cfg["n"] or 0) if ativos_cfg else 0,
            "abb": abb_info,
            "stooq": stooq_info,
            "edgar_quality_notes": edgar_notes,
        }
    finally:
        conn.close()


def load_terminal_snapshot(
    db_path: Path | str = DEFAULT_DB_PATH,
    *,
    min_periodo: str = "2021Q1",
) -> dict[str, Any]:
    """Carrega snapshot somente leitura completo para ``explanations.build_terminal_readings``."""
    meta_df, series_df = load_baskets_daily(db_path)
    return {
        "status": load_db_status(db_path),
        "meta_cestas": meta_df,
        "series_diarias": series_df,
        "baskets_summary": load_baskets_summary_and_rs(db_path),
        "hyperscalers_ttm": load_hyperscalers_ttm(db_path, min_periodo=min_periodo),
        "audit": load_audit_diagnostics(db_path),
    }
