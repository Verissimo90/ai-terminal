"""Camada de leitura pura (somente leitura SQLite) para a interface Streamlit (MVP 1 + MVP 2).

Disciplina:
- Abre o SQLite exclusivamente em modo read-only (``mode=ro``), nunca muta a base nem aciona APIs externas.
- Depende apenas da biblioteca padrão, ``pandas`` e módulos puros de normalização (sem ``yaml``/``requests``/``yfinance``).
- ``FCF_MARGIN`` permanece isolado como métrica de exibição na aba de Hyperscalers e nunca entra no scorecard MVP 2.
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
MVP2_IN_SAMPLE_CUTOFF = "2026-12-19"
_PILAR_ORDER = ("P1", "P2", "P3", "P4", "P5", "P6")
_FALS_ORDER = ("F1", "F2", "F3", "F4", "F5")
_SIGNAL_ORDER = ("S1", "S2", "S3", "S4", "S5-E", "S5-S")
_SEMIS_DIO_ORDER = ("NVDA", "AMD", "MU", "AVGO")
_P44_ENTITIES = ("BIG4", "MSFT", "AMZN", "GOOGL", "META")
_PPI_SERIES_CANDIDATES = ("PCU335311335311", "PCU3353113353111", "WPU1174")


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


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    if not _table_exists(conn, table_name):
        return set()
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(r["name"]) for r in rows}


def _quarter_sort_key(periodo: str) -> tuple[int, int, str]:
    text = str(periodo or "").strip().upper()
    if len(text) == 6 and text[:4].isdigit() and text[4] == "Q" and text[5].isdigit():
        return (int(text[:4]), int(text[5]), text)
    return (0, 0, text)


def _canonical_manual_input_key(raw_item: str) -> tuple[str, str]:
    """Normaliza etiquetas de ``inputs_faltantes`` para agrupar o checklist de ``manual_inputs.yaml``."""
    low = raw_item.strip().lower()
    if "receita_nuvem_trimestral" in low:
        return (
            "receita_nuvem_trimestral",
            "Preencher receita trimestral de nuvem (AMZN/AWS, MSFT proxy, GOOGL Cloud) para calcular P4.2 (E_L) e destravar F1, P4 e S1.",
        )
    if "rpo_backlog_trimestral" in low:
        return (
            "rpo_backlog_trimestral (AMZN)",
            "Preencher RPO/backlog trimestral de nuvem da AMZN (AWS) para fechar quórum de P3.1, F2 e P3.",
        )
    if "tsmc_receita_mensal" in low:
        return (
            "tsmc_receita_mensal",
            "Preencher receita mensal da TSMC em TWD (convertida via FRED DEXTAUS) para ativar P2.2, P2 e fechar o braço TSMC de F5.",
        )
    if "arr_ciberseguranca" in low:
        return (
            "arr_ciberseguranca (CRWD, PANW)",
            "Preencher ARR trimestral de CRWD e NGS ARR de PANW (releases oficiais) para destravar P5.2 e o semáforo P5.",
        )
    if "p1_benchmarks" in low:
        return (
            "p1_benchmarks (P1.1, P1.2, P1.3)",
            "Preencher benchmarks P1 (horizonte METR/Epoch, preço de inferência a capacidade constante e custo por tarefa) para destravar P1.",
        )
    if "p6_ifr_robotica" in low:
        return (
            "p6_ifr_robotica (P6.1)",
            "Preencher >= 2 anos de instalações anuais IFR World Robotics para destravar o semáforo satélite P6.",
        )
    if "estrangeiros" in low or "tsm" in low or "asml" in low:
        return (
            "estrangeiros_trimestral (TSM, ASML, ASX)",
            "Preencher os 3 campos trimestrais dos emissores estrangeiros IFRS (Receita, Lucro Bruto, CAPEX) para completar o universo de Share_jusante.",
        )
    return (
        raw_item.strip(),
        f"Preencher ou atualizar `{raw_item.strip()}` em `manual_inputs.yaml` (ou base local) para concluir cobertura.",
    )


def _build_manual_inputs_checklist(
    pilares: Sequence[dict[str, Any]],
    falseabilidade: Sequence[dict[str, Any]],
    sinais: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}

    def _register(raw_inputs: Sequence[str], code: str, kind: str) -> None:
        for raw in raw_inputs:
            if not raw or not str(raw).strip():
                continue
            key, desc = _canonical_manual_input_key(str(raw))
            entry = grouped.setdefault(
                key,
                {
                    "input_key": key,
                    "descricao": desc,
                    "itens_bloqueados": [],
                    "_rank": 3,
                },
            )
            if code not in entry["itens_bloqueados"]:
                entry["itens_bloqueados"].append(code)
            if kind == "F_CENTRAL":
                entry["_rank"] = min(entry["_rank"], 0)
            elif kind in ("F_PERIF", "SINAL"):
                entry["_rank"] = min(entry["_rank"], 1)
            else:
                entry["_rank"] = min(entry["_rank"], 2)

    for f in falseabilidade:
        if f.get("estado") == "INCOMPLETO" or int(f.get("cobertura_ok", 1)) == 0:
            cid = str(f["condicao_id"])
            kind = "F_CENTRAL" if cid in ("F1", "F2", "F3") else "F_PERIF"
            _register(f.get("inputs_faltantes") or [], cid, kind)

    for s in sinais:
        if s.get("estado") == "INCOMPLETO" or int(s.get("cobertura_ok", 1)) == 0:
            _register(s.get("inputs_faltantes") or [], str(s["codigo"]), "SINAL")

    for p in pilares:
        if p.get("estado") == "INCOMPLETO" or int(p.get("cobertura_ok", 1)) == 0:
            _register(p.get("inputs_faltantes") or [], str(p["pilar_id"]), "PILAR")

    rank_labels = {
        0: "P0 · Destrava Tese Central",
        1: "P1 · Destrava F4/F5 e Sinais",
        2: "P2 · Destrava Semáforos",
    }
    ordered = sorted(
        grouped.values(),
        key=lambda item: (item["_rank"], -len(item["itens_bloqueados"]), item["input_key"]),
    )
    out: list[dict[str, Any]] = []
    for item in ordered:
        out.append(
            {
                "input_key": item["input_key"],
                "prioridade": rank_labels.get(item["_rank"], "P2 · Destrava Semáforos"),
                "prioridade_ordem": int(item["_rank"]),
                "itens_bloqueados": item["itens_bloqueados"],
                "descricao": item["descricao"],
            }
        )
    return out


def _empty_mvp2_scorecard() -> dict[str, Any]:
    return {
        "has_data": False,
        "available_data_refs": [],
        "data_ref": None,
        "periodo_referencia": None,
        "in_sample": 1,
        "in_sample_label": "IN-SAMPLE",
        "versao_tese": "thesis-v1",
        "calculado_em": None,
        "tese_geral": None,
        "pilares": [],
        "falseabilidade": [],
        "sinais": [],
        "counts": {
            "pilares_total": 0,
            "pilares_completos": 0,
            "pilares_incompletos": 0,
            "regras_f_total": 0,
            "regras_f_ativadas": 0,
            "regras_f_alerta": 0,
            "regras_f_ativas": 0,
            "regras_f_completas": 0,
            "sinais_total": 0,
            "sinais_ativos": 0,
            "sinais_disparados": 0,
            "sinais_alerta": 0,
            "sinais_completos": 0,
        },
        "manual_inputs_checklist": [],
    }


def query_layer_b_latest_rows(
    conn: sqlite3.Connection,
    target_ref: str | None = None,
) -> dict[str, Any]:
    """Leitura canônica (DRY) do último snapshot PIT da Camada B por ``MAX(data_ref) <= target_ref`` e ``MAX(id)``.

    Compartilhada por ``read_model.load_mvp2_scorecard`` e ``quant.io.adapters_ro.load_layer_b_snapshot``
    para garantir paridade 100% em ``pilares_semaforo``, ``falseabilidade_estado`` e ``sinais_compostos_estado``.
    """
    has_pilares_tbl = _table_exists(conn, "pilares_semaforo")
    fals_cols = _table_columns(conn, "falseabilidade_estado")
    sig_cols = _table_columns(conn, "sinais_compostos_estado")

    has_f_dataref = "data_ref" in fals_cols
    has_f_detalhes = "detalhes_json" in fals_cols
    has_s_dataref = "data_ref" in sig_cols
    has_s_evidencias = "evidencias_json" in sig_cols
    has_s_persist = "persistencia_obs" in sig_cols

    norm_target = (
        str(target_ref).strip()[:10]
        if (target_ref is not None and str(target_ref).strip())
        else None
    )

    def _max_ref(table: str) -> str | None:
        if norm_target is not None:
            row = conn.execute(
                f"""
                SELECT MAX(SUBSTR(data_ref, 1, 10)) AS d
                FROM {table}
                WHERE data_ref IS NOT NULL
                  AND data_ref != ''
                  AND SUBSTR(data_ref, 1, 10) <= ?
                """,
                (norm_target,),
            ).fetchone()
        else:
            row = conn.execute(
                f"""
                SELECT MAX(SUBSTR(data_ref, 1, 10)) AS d
                FROM {table}
                WHERE data_ref IS NOT NULL
                  AND data_ref != ''
                """
            ).fetchone()
        return str(row["d"]) if row is not None and row["d"] is not None else None

    max_ref_p = _max_ref("pilares_semaforo") if has_pilares_tbl else None
    max_ref_f = _max_ref("falseabilidade_estado") if (fals_cols and has_f_dataref) else None
    max_ref_s = _max_ref("sinais_compostos_estado") if (sig_cols and has_s_dataref) else None

    candidates_ref = [d for d in (max_ref_p, max_ref_f) if d is not None]
    b_data_ref = max(candidates_ref) if candidates_ref else None
    sig_ref = b_data_ref if (b_data_ref is not None and max_ref_s == b_data_ref) else max_ref_s

    p_rows: list[sqlite3.Row] = []
    if has_pilares_tbl and b_data_ref is not None:
        p_rows = conn.execute(
            """
            SELECT p.id, p.pilar_id, p.periodo_referencia, p.data_ref, p.estado,
                   p.cobertura_ok, p.in_sample, p.detalhes_json, p.calculado_em
            FROM pilares_semaforo p
            JOIN (
                SELECT pilar_id, MAX(id) AS max_id
                FROM pilares_semaforo
                WHERE SUBSTR(data_ref, 1, 10) = ?
                GROUP BY pilar_id
            ) latest ON p.id = latest.max_id
            ORDER BY p.pilar_id ASC
            """,
            (b_data_ref,),
        ).fetchall()

    f_rows: list[sqlite3.Row] = []
    if fals_cols:
        det_col_expr = (
            "COALESCE(NULLIF(f.detalhes_json, ''), f.evidencia_json)"
            if has_f_detalhes
            else "f.evidencia_json"
        )
        dataref_col_expr = "f.data_ref" if has_f_dataref else "NULL AS data_ref"
        if b_data_ref is not None and has_f_dataref:
            f_rows = conn.execute(
                f"""
                SELECT f.id, f.condicao_id, f.periodo_referencia, {dataref_col_expr}, f.estado,
                       f.trimestres_consecutivos, f.cobertura_ok, f.in_sample,
                       {det_col_expr} AS payload_json, f.versao_tese, f.calculado_em
                FROM falseabilidade_estado f
                JOIN (
                    SELECT condicao_id, MAX(id) AS max_id
                    FROM falseabilidade_estado
                    WHERE SUBSTR(COALESCE(data_ref, ''), 1, 10) = ?
                    GROUP BY condicao_id
                ) latest ON f.id = latest.max_id
                ORDER BY f.condicao_id ASC
                """,
                (b_data_ref,),
            ).fetchall()
        elif norm_target is None and b_data_ref is None:
            f_rows = conn.execute(
                f"""
                SELECT f.id, f.condicao_id, f.periodo_referencia, {dataref_col_expr}, f.estado,
                       f.trimestres_consecutivos, f.cobertura_ok, f.in_sample,
                       {det_col_expr} AS payload_json, f.versao_tese, f.calculado_em
                FROM falseabilidade_estado f
                JOIN (
                    SELECT condicao_id, MAX(id) AS max_id
                    FROM falseabilidade_estado
                    GROUP BY condicao_id
                ) latest ON f.id = latest.max_id
                ORDER BY f.condicao_id ASC
                """
            ).fetchall()

    s_rows: list[sqlite3.Row] = []
    if sig_cols:
        ev_col_expr = (
            "COALESCE(NULLIF(s.evidencias_json, ''), s.evidencia_json)"
            if has_s_evidencias
            else "s.evidencia_json"
        )
        pers_col_expr = (
            "COALESCE(s.persistencia_obs, s.observacoes_persistentes)"
            if has_s_persist
            else "s.observacoes_persistentes"
        )
        dataref_col_expr = "s.data_ref" if has_s_dataref else "NULL AS data_ref"
        if sig_ref is not None and has_s_dataref:
            s_rows = conn.execute(
                f"""
                SELECT s.id, s.sinal_id, s.variante, s.periodo_referencia, {dataref_col_expr}, s.estado,
                       s.familias_convergentes, {pers_col_expr} AS persistencia_obs,
                       s.cobertura_ok, s.n_amostra, s.ic_inferior, s.ic_superior, s.in_sample,
                       {ev_col_expr} AS payload_json, s.calculado_em
                FROM sinais_compostos_estado s
                JOIN (
                    SELECT sinal_id, TRIM(COALESCE(variante, '')) AS var_key, MAX(id) AS max_id
                    FROM sinais_compostos_estado
                    WHERE SUBSTR(COALESCE(data_ref, ''), 1, 10) = ?
                    GROUP BY sinal_id, TRIM(COALESCE(variante, ''))
                ) latest ON s.id = latest.max_id
                ORDER BY s.sinal_id ASC, TRIM(COALESCE(s.variante, '')) ASC
                """,
                (sig_ref,),
            ).fetchall()
        elif norm_target is None and sig_ref is None:
            s_rows = conn.execute(
                f"""
                SELECT s.id, s.sinal_id, s.variante, s.periodo_referencia, {dataref_col_expr}, s.estado,
                       s.familias_convergentes, {pers_col_expr} AS persistencia_obs,
                       s.cobertura_ok, s.n_amostra, s.ic_inferior, s.ic_superior, s.in_sample,
                       {ev_col_expr} AS payload_json, s.calculado_em
                FROM sinais_compostos_estado s
                JOIN (
                    SELECT sinal_id, TRIM(COALESCE(variante, '')) AS var_key, MAX(id) AS max_id
                    FROM sinais_compostos_estado
                    GROUP BY sinal_id, TRIM(COALESCE(variante, ''))
                ) latest ON s.id = latest.max_id
                ORDER BY s.sinal_id ASC, TRIM(COALESCE(s.variante, '')) ASC
                """
            ).fetchall()

    return {
        "b_data_ref": b_data_ref,
        "sig_ref": sig_ref,
        "pilares_rows": p_rows,
        "falseabilidade_rows": f_rows,
        "sinais_rows": s_rows,
    }


def load_mvp2_scorecard(
    db_path: Path | str = DEFAULT_DB_PATH,
    data_ref: str | None = None,
) -> dict[str, Any]:
    """Lê em modo somente leitura o último snapshot (ou ``data_ref`` escolhido) do motor MVP 2.

    Retorna ``pilares_semaforo`` (P1–P6), ``falseabilidade_estado`` (F1–F5 + ``TESE_GERAL``),
    ``sinais_compostos_estado`` (S1–S5 incluindo ``S5-E`` e ``S5-S``) com JSONs já parseados,
    contagens rápidas e checklist priorizado de ``manual_inputs.yaml``.
    """
    conn = open_readonly_connection(db_path)
    try:
        has_pilares_tbl = _table_exists(conn, "pilares_semaforo")
        fals_cols = _table_columns(conn, "falseabilidade_estado")
        sig_cols = _table_columns(conn, "sinais_compostos_estado")

        if not has_pilares_tbl and not fals_cols and not sig_cols:
            return _empty_mvp2_scorecard()

        # Coleta datas de avaliação disponíveis (ordem decrescente)
        refs_set: set[str] = set()
        if has_pilares_tbl:
            for r in conn.execute(
                "SELECT DISTINCT data_ref FROM pilares_semaforo WHERE data_ref IS NOT NULL AND data_ref != ''"
            ).fetchall():
                refs_set.add(str(r["data_ref"])[:10])
        if "data_ref" in fals_cols:
            for r in conn.execute(
                "SELECT DISTINCT data_ref FROM falseabilidade_estado WHERE data_ref IS NOT NULL AND data_ref != ''"
            ).fetchall():
                refs_set.add(str(r["data_ref"])[:10])
        if "data_ref" in sig_cols:
            for r in conn.execute(
                "SELECT DISTINCT data_ref FROM sinais_compostos_estado WHERE data_ref IS NOT NULL AND data_ref != ''"
            ).fetchall():
                refs_set.add(str(r["data_ref"])[:10])

        available_refs = sorted(refs_set, reverse=True)
        selected_ref = (
            str(data_ref).strip()[:10]
            if (data_ref is not None and str(data_ref).strip())
            else None
        )

        # Leitura canônica compartilhada (MAX(data_ref) <= target_ref e MAX(id) por chave)
        latest = query_layer_b_latest_rows(conn, target_ref=selected_ref)

        # 1. Semáforos dos 6 Pilares (P1..P6)
        pilares_by_id: dict[str, dict[str, Any]] = {}
        for r in latest["pilares_rows"]:
            pid = str(r["pilar_id"]).upper()
            det = _safe_json_loads(r["detalhes_json"])
            missing_list = [str(x) for x in (det.get("inputs_faltantes") or [])]
            pilares_by_id[pid] = {
                "pilar_id": pid,
                "periodo_referencia": str(r["periodo_referencia"]),
                "data_ref": str(r["data_ref"])[:10] if r["data_ref"] else None,
                "estado": str(r["estado"]),
                "cobertura_ok": int(r["cobertura_ok"]),
                "in_sample": int(r["in_sample"]),
                "detalhes": det,
                "inputs_faltantes": missing_list,
                "calculado_em": str(r["calculado_em"]) if r["calculado_em"] else None,
            }

        # 2. Falseabilidade (F1..F5 + TESE_GERAL)
        fals_by_id: dict[str, dict[str, Any]] = {}
        for r in latest["falseabilidade_rows"]:
            cid = str(r["condicao_id"]).upper()
            det = _safe_json_loads(r["payload_json"])
            missing_list = [str(x) for x in (det.get("inputs_faltantes") or [])]
            fals_by_id[cid] = {
                "condicao_id": cid,
                "periodo_referencia": str(r["periodo_referencia"]),
                "data_ref": str(r["data_ref"])[:10] if r["data_ref"] else None,
                "estado": str(r["estado"]),
                "trimestres_consecutivos": (
                    int(r["trimestres_consecutivos"])
                    if r["trimestres_consecutivos"] is not None
                    else None
                ),
                "cobertura_ok": int(r["cobertura_ok"]),
                "in_sample": int(r["in_sample"]),
                "detalhes": det,
                "inputs_faltantes": missing_list,
                "versao_tese": str(r["versao_tese"]) if r["versao_tese"] else "thesis-v1",
                "calculado_em": str(r["calculado_em"]) if r["calculado_em"] else None,
            }

        # 3. Sinais Compostos (S1..S5, incluindo S5-E e S5-S)
        sinais_by_code: dict[str, dict[str, Any]] = {}
        for r in latest["sinais_rows"]:
            sid = str(r["sinal_id"]).upper()
            var = str(r["variante"]).upper().strip() if r["variante"] else ""
            code = f"{sid}-{var}" if var else sid
            ev = _safe_json_loads(r["payload_json"])
            missing_list = [str(x) for x in (ev.get("inputs_faltantes") or [])]
            sinais_by_code[code] = {
                "sinal_id": sid,
                "variante": var or None,
                "codigo": code,
                "periodo_referencia": str(r["periodo_referencia"]),
                "data_ref": str(r["data_ref"])[:10] if r["data_ref"] else None,
                "estado": str(r["estado"]),
                "familias_convergentes": int(r["familias_convergentes"] or 0),
                "persistencia_obs": int(r["persistencia_obs"] or 0),
                "cobertura_ok": int(r["cobertura_ok"]),
                "n_amostra": int(r["n_amostra"]) if r["n_amostra"] is not None else None,
                "ic_inferior": float(r["ic_inferior"]) if r["ic_inferior"] is not None else None,
                "ic_superior": float(r["ic_superior"]) if r["ic_superior"] is not None else None,
                "in_sample": int(r["in_sample"]),
                "evidencias": ev,
                "inputs_faltantes": missing_list,
                "calculado_em": str(r["calculado_em"]) if r["calculado_em"] else None,
            }

        pilares_list = [pilares_by_id[p] for p in _PILAR_ORDER if p in pilares_by_id]
        fals_list = [fals_by_id[f] for f in _FALS_ORDER if f in fals_by_id]
        tese_geral = fals_by_id.get("TESE_GERAL")
        sinais_list = [sinais_by_code[s] for s in _SIGNAL_ORDER if s in sinais_by_code]
        for extra_code in sorted(sinais_by_code):
            if extra_code not in _SIGNAL_ORDER:
                sinais_list.append(sinais_by_code[extra_code])

        has_data = bool(pilares_list or fals_list or tese_geral or sinais_list)
        if not has_data:
            empty = _empty_mvp2_scorecard()
            empty["available_data_refs"] = available_refs
            return empty

        sample_record = tese_geral or (fals_list[0] if fals_list else (pilares_list[0] if pilares_list else sinais_list[0]))
        resolved_ref = latest["b_data_ref"] or latest["sig_ref"] or sample_record.get("data_ref")
        resolved_periodo = sample_record.get("periodo_referencia")
        in_sample_flag = int(sample_record.get("in_sample", 1))
        if resolved_ref and sample_record.get("in_sample") is None:
            in_sample_flag = 1 if resolved_ref <= MVP2_IN_SAMPLE_CUTOFF else 0
        versao_tese = (
            tese_geral.get("versao_tese")
            if tese_geral
            else (fals_list[0].get("versao_tese") if fals_list else "thesis-v1")
        )
        calculado_candidates = [
            rec.get("calculado_em")
            for rec in ([tese_geral] if tese_geral else []) + pilares_list + fals_list + sinais_list
            if rec.get("calculado_em")
        ]
        calculado_em = max(calculado_candidates) if calculado_candidates else None

        regras_ativadas = sum(1 for f in fals_list if f["estado"] in ("ATIVADA", "SATISFEITA"))
        regras_alerta = sum(1 for f in fals_list if f["estado"] == "ALERTA")
        sinais_disparados = sum(1 for s in sinais_list if s["estado"] == "DISPARADO")
        sinais_alerta = sum(1 for s in sinais_list if s["estado"] == "ALERTA")
        sinais_ativos = sum(
            1
            for s in sinais_list
            if s["estado"] in ("DISPARADO", "ALERTA", "CANDIDATO")
            or str(s["estado"]).startswith("CANDIDATO_")
        )

        counts = {
            "pilares_total": len(pilares_list),
            "pilares_completos": sum(1 for p in pilares_list if p["cobertura_ok"] == 1),
            "pilares_incompletos": sum(1 for p in pilares_list if p["cobertura_ok"] == 0),
            "regras_f_total": len(fals_list),
            "regras_f_ativadas": regras_ativadas,
            "regras_f_alerta": regras_alerta,
            "regras_f_ativas": regras_ativadas + regras_alerta,
            "regras_f_completas": sum(1 for f in fals_list if f["cobertura_ok"] == 1),
            "sinais_total": len(sinais_list),
            "sinais_ativos": sinais_ativos,
            "sinais_disparados": sinais_disparados,
            "sinais_alerta": sinais_alerta,
            "sinais_completos": sum(1 for s in sinais_list if s["cobertura_ok"] == 1),
        }

        checklist = _build_manual_inputs_checklist(pilares_list, fals_list, sinais_list)

        return {
            "has_data": True,
            "available_data_refs": available_refs,
            "data_ref": resolved_ref,
            "periodo_referencia": resolved_periodo,
            "in_sample": in_sample_flag,
            "in_sample_label": "IN-SAMPLE" if in_sample_flag == 1 else "PROSPECTIVO",
            "versao_tese": versao_tese or "thesis-v1",
            "calculado_em": calculado_em,
            "tese_geral": tese_geral,
            "pilares": pilares_list,
            "falseabilidade": fals_list,
            "sinais": sinais_list,
            "counts": counts,
            "manual_inputs_checklist": checklist,
        }
    finally:
        conn.close()


def _dedup_latest_kpi_rows(rows: Sequence[sqlite3.Row]) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Mantém apenas a observação mais recente por ``(kpi_id, entidade, periodo)``."""
    out: dict[tuple[str, str, str], dict[str, Any]] = {}
    for r in rows:
        key = (str(r["kpi_id"]), str(r["entidade"]).upper(), str(r["periodo"]))
        if key not in out:
            out[key] = dict(r)
    return out


def load_mvp2_series(db_path: Path | str = DEFAULT_DB_PATH) -> dict[str, pd.DataFrame]:
    """Lê séries históricas de auditoria do MVP 2 em ``kpi_valores`` e ``macro_series`` (read-only).

    Retorna dicionário de DataFrames:
    - ``dio``: ``DIO_TTM`` e ``DIO_TTM_YoY`` de ``NVDA``, ``AMD``, ``MU``, ``AVGO``;
    - ``p4_4``: Emissão Líquida de Dívida / ``CAPEX_total_TTM`` dos Big4 e consolidado;
    - ``ppi``: ``PPI_TRANSFORMADORES`` (``PCU335311335311``, nível e YoY mensal);
    - ``share_jusante``: evolução trimestral de ``SHARE_JUSANTE`` (``GrossProfit_TTM``);
    - ``p3_2``: mediana YoY (``P3.2_G_YOY``) e aceleração ``a(t)`` (``P3.2``) de ``SW_USAGE_BASED``.
    """
    dio_cols = ["periodo", "entidade", "dio_ttm", "dio_ttm_yoy", "dio_ttm_yoy_dias", "cobertura_ok", "in_sample"]
    p44_cols = ["periodo", "entidade", "p4_4", "divida_liquida_ttm", "capex_total_ttm", "cobertura_ok", "in_sample"]
    ppi_cols = ["mes", "serie_id", "nivel", "yoy", "cobertura_ok", "in_sample"]
    share_cols = [
        "periodo",
        "share_jusante",
        "share_jusante_constante_t",
        "delta_share_qoq",
        "gp_jusante_ttm",
        "gp_montante_ttm",
        "n_universo_constante",
        "cobertura_ok",
        "in_sample",
        "nota_estrangeiros",
    ]
    p32_cols = ["periodo", "g_yoy_mediana", "aceleracao_a_t", "aceleracao_pp", "cobertura_ok", "in_sample"]

    conn = open_readonly_connection(db_path)
    try:
        has_kpi = _table_exists(conn, "kpi_valores")
        has_macro = _table_exists(conn, "macro_series")

        kpi_latest: dict[tuple[str, str, str], dict[str, Any]] = {}
        if has_kpi:
            kpi_rows = conn.execute(
                """
                SELECT kpi_id, entidade, periodo, valor, valor_is_na, cobertura_ok,
                       in_sample, metadados_json, calculado_em, id
                FROM kpi_valores
                WHERE kpi_id IN (
                    'P2.4', 'P2.4_YOY', 'P4.4', 'PPI_TRANSFORMADORES_YoY',
                    'SHARE_JUSANTE', 'P3.2_G_YOY', 'P3.2'
                )
                ORDER BY id DESC
                """
            ).fetchall()
            kpi_latest = _dedup_latest_kpi_rows(kpi_rows)

        # 1. DIO_TTM e DIO_TTM_YoY (NVDA, AMD, MU, AVGO)
        dio_records: list[dict[str, Any]] = []
        dio_periods_entities: set[tuple[str, str]] = set()
        for (kid, ent, per) in kpi_latest:
            if kid in ("P2.4", "P2.4_YOY") and ent in _SEMIS_DIO_ORDER:
                dio_periods_entities.add((per, ent))

        for per, ent in sorted(
            dio_periods_entities,
            key=lambda x: (_quarter_sort_key(x[0]), _SEMIS_DIO_ORDER.index(x[1])),
        ):
            r_dio = kpi_latest.get(("P2.4", ent, per))
            r_yoy = kpi_latest.get(("P2.4_YOY", ent, per))
            meta = _safe_json_loads(r_dio["metadados_json"]) if r_dio else {}
            dio_val = (
                float(r_dio["valor"])
                if (r_dio and r_dio["valor"] is not None and int(r_dio["valor_is_na"] or 0) == 0)
                else None
            )
            yoy_val = (
                float(r_yoy["valor"])
                if (r_yoy and r_yoy["valor"] is not None and int(r_yoy["valor_is_na"] or 0) == 0)
                else (float(meta["dio_ttm_yoy"]) if meta.get("dio_ttm_yoy") is not None else None)
            )
            dias_val = float(meta["dio_ttm_yoy_dias"]) if meta.get("dio_ttm_yoy_dias") is not None else None
            ref_row = r_dio or r_yoy
            dio_records.append(
                {
                    "periodo": per,
                    "entidade": ent,
                    "dio_ttm": dio_val,
                    "dio_ttm_yoy": yoy_val,
                    "dio_ttm_yoy_dias": dias_val,
                    "cobertura_ok": int(ref_row["cobertura_ok"]) if ref_row else 0,
                    "in_sample": int(ref_row["in_sample"]) if ref_row else 1,
                }
            )
        dio_df = pd.DataFrame(dio_records, columns=dio_cols) if dio_records else pd.DataFrame(columns=dio_cols)

        # 2. P4.4 (Big4 consolidado + individuais)
        p44_records: list[dict[str, Any]] = []
        p44_keys = [
            (per, ent)
            for (kid, ent, per) in kpi_latest
            if kid == "P4.4" and ent in _P44_ENTITIES
        ]
        for per, ent in sorted(
            p44_keys,
            key=lambda x: (_quarter_sort_key(x[0]), _P44_ENTITIES.index(x[1])),
        ):
            rec = kpi_latest[("P4.4", ent, per)]
            if rec["valor"] is None or int(rec["valor_is_na"] or 0) == 1:
                continue
            meta = _safe_json_loads(rec["metadados_json"])
            p44_records.append(
                {
                    "periodo": per,
                    "entidade": ent,
                    "p4_4": float(rec["valor"]),
                    "divida_liquida_ttm": (
                        float(meta["divida_liquida_ttm"])
                        if meta.get("divida_liquida_ttm") is not None
                        else None
                    ),
                    "capex_total_ttm": (
                        float(meta["capex_total_ttm"])
                        if meta.get("capex_total_ttm") is not None
                        else None
                    ),
                    "cobertura_ok": int(rec["cobertura_ok"]),
                    "in_sample": int(rec["in_sample"]),
                }
            )
        p44_df = pd.DataFrame(p44_records, columns=p44_cols) if p44_records else pd.DataFrame(columns=p44_cols)

        # 3. PPI_TRANSFORMADORES (nível de macro_series + YoY de kpi_valores ou derivado)
        ppi_records: list[dict[str, Any]] = []
        chosen_serie: str | None = None
        level_by_month: dict[str, float] = {}
        if has_macro:
            for cand in _PPI_SERIES_CANDIDATES:
                m_rows = conn.execute(
                    """
                    SELECT SUBSTR(data_obs, 1, 7) AS mes, valor, coletado_em, id
                    FROM macro_series
                    WHERE UPPER(serie_id) = ?
                    ORDER BY data_obs ASC, coletado_em DESC, id DESC
                    """,
                    (cand,),
                ).fetchall()
                if m_rows:
                    chosen_serie = cand
                    for mr in m_rows:
                        ym = str(mr["mes"])
                        if ym not in level_by_month and mr["valor"] is not None:
                            level_by_month[ym] = float(mr["valor"])
                    break

        ppi_yoy_by_month: dict[str, dict[str, Any]] = {}
        for (kid, ent, per), rec in kpi_latest.items():
            if kid != "PPI_TRANSFORMADORES_YoY":
                continue
            if chosen_serie is None and ent in _PPI_SERIES_CANDIDATES:
                chosen_serie = ent
            if rec["valor"] is not None and int(rec["valor_is_na"] or 0) == 0 and len(per) == 7:
                ppi_yoy_by_month[per] = rec

        all_ppi_months = sorted(set(level_by_month.keys()) | set(ppi_yoy_by_month.keys()))
        for ym in all_ppi_months:
            lvl = level_by_month.get(ym)
            yrec = ppi_yoy_by_month.get(ym)
            yoy_val: float | None = float(yrec["valor"]) if yrec is not None else None
            if yoy_val is None and lvl is not None and len(ym) == 7 and ym[:4].isdigit():
                prev_ym = f"{int(ym[:4]) - 1:04d}{ym[4:]}"
                prev_lvl = level_by_month.get(prev_ym)
                if prev_lvl is not None and prev_lvl > 0:
                    yoy_val = round((lvl / prev_lvl) - 1.0, 6)
            ppi_records.append(
                {
                    "mes": ym,
                    "serie_id": chosen_serie or _PPI_SERIES_CANDIDATES[0],
                    "nivel": lvl,
                    "yoy": yoy_val,
                    "cobertura_ok": int(yrec["cobertura_ok"]) if yrec is not None else (1 if lvl is not None else 0),
                    "in_sample": int(yrec["in_sample"]) if yrec is not None else (1 if ym <= MVP2_IN_SAMPLE_CUTOFF[:7] else 0),
                }
            )
        ppi_df = pd.DataFrame(ppi_records, columns=ppi_cols) if ppi_records else pd.DataFrame(columns=ppi_cols)

        # 4. SHARE_JUSANTE (GrossProfit_TTM)
        share_records: list[dict[str, Any]] = []
        share_periods = sorted(
            [per for (kid, _ent, per) in kpi_latest if kid == "SHARE_JUSANTE"],
            key=_quarter_sort_key,
        )
        for per in share_periods:
            rec = next(
                (
                    val
                    for (kid, _ent, p), val in kpi_latest.items()
                    if kid == "SHARE_JUSANTE" and p == per
                ),
                None,
            )
            if rec is None or rec["valor"] is None or int(rec["valor_is_na"] or 0) == 1:
                continue
            meta = _safe_json_loads(rec["metadados_json"])
            share_records.append(
                {
                    "periodo": per,
                    "share_jusante": float(rec["valor"]),
                    "share_jusante_constante_t": (
                        float(meta["share_jusante_constante_t"])
                        if meta.get("share_jusante_constante_t") is not None
                        else None
                    ),
                    "delta_share_qoq": (
                        float(meta["delta_share_qoq"])
                        if meta.get("delta_share_qoq") is not None
                        else None
                    ),
                    "gp_jusante_ttm": (
                        float(meta["gp_jusante_ttm"])
                        if meta.get("gp_jusante_ttm") is not None
                        else None
                    ),
                    "gp_montante_ttm": (
                        float(meta["gp_montante_ttm"])
                        if meta.get("gp_montante_ttm") is not None
                        else None
                    ),
                    "n_universo_constante": (
                        int(meta["n_universo_constante"])
                        if meta.get("n_universo_constante") is not None
                        else None
                    ),
                    "cobertura_ok": int(rec["cobertura_ok"]),
                    "in_sample": int(rec["in_sample"]),
                    "nota_estrangeiros": str(meta.get("nota_estrangeiros") or ""),
                }
            )
        share_df = (
            pd.DataFrame(share_records, columns=share_cols)
            if share_records
            else pd.DataFrame(columns=share_cols)
        )

        # 5. P3.2 (mediana YoY e aceleração a(t))
        p32_records: list[dict[str, Any]] = []
        p32_periods = sorted(
            {
                per
                for (kid, ent, per) in kpi_latest
                if kid in ("P3.2_G_YOY", "P3.2") and ent == "SW_USAGE_BASED"
            },
            key=_quarter_sort_key,
        )
        for per in p32_periods:
            r_g = kpi_latest.get(("P3.2_G_YOY", "SW_USAGE_BASED", per))
            r_a = kpi_latest.get(("P3.2", "SW_USAGE_BASED", per))
            g_val = (
                float(r_g["valor"])
                if (r_g and r_g["valor"] is not None and int(r_g["valor_is_na"] or 0) == 0)
                else None
            )
            a_val = (
                float(r_a["valor"])
                if (r_a and r_a["valor"] is not None and int(r_a["valor_is_na"] or 0) == 0)
                else None
            )
            ref_r = r_a or r_g
            p32_records.append(
                {
                    "periodo": per,
                    "g_yoy_mediana": g_val,
                    "aceleracao_a_t": a_val,
                    "aceleracao_pp": round(a_val * 100.0, 2) if a_val is not None else None,
                    "cobertura_ok": int(ref_r["cobertura_ok"]) if ref_r else 0,
                    "in_sample": int(ref_r["in_sample"]) if ref_r else 1,
                }
            )
        p32_df = pd.DataFrame(p32_records, columns=p32_cols) if p32_records else pd.DataFrame(columns=p32_cols)

        return {
            "dio": dio_df,
            "p4_4": p44_df,
            "ppi": ppi_df,
            "share_jusante": share_df,
            "p3_2": p32_df,
        }
    finally:
        conn.close()


def _empty_quant_payloads() -> dict[str, Any]:
    return {
        "has_data": False,
        "asof_date": None,
        "regime_version": None,
        "payloads": {},
        "sizes_bytes": {},
        "ks_state": {},
        "ks_active_triggers": [],
        "ks_active": False,
    }


def get_quant_payloads(
    db_path: Path | str = DEFAULT_DB_PATH,
    *,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Lê exclusivamente os payloads pré-computados da camada quant (máx. 2 queries SQL, 100% read-only).

    Orçamento contratual (§2.4 SPEC_QUANT.md):
    1. ``SELECT viz_id, asof_date, regime_version, payload_json, size_bytes FROM quant_viz_payload``
    2. ``SELECT trigger_code, last_action FROM v_quant_ks_state``

    Retrocompatível: se ``quant_viz_payload`` estiver ausente ou vazia, retorna estrutura vazia sem erro.
    """
    owns_conn = conn is None
    ro_conn = open_readonly_connection(db_path) if owns_conn else conn
    try:
        try:
            viz_rows = ro_conn.execute(
                "SELECT viz_id, asof_date, regime_version, payload_json, size_bytes FROM quant_viz_payload"
            ).fetchall()
        except sqlite3.OperationalError:
            return _empty_quant_payloads()

        if not viz_rows:
            try:
                ks_rows = ro_conn.execute(
                    "SELECT trigger_code, last_action FROM v_quant_ks_state"
                ).fetchall()
            except sqlite3.OperationalError:
                ks_rows = []
            ks_state = {str(r["trigger_code"]): str(r["last_action"]) for r in ks_rows}
            ks_active_triggers = sorted(k for k, v in ks_state.items() if v == "TRIP")
            out_empty = _empty_quant_payloads()
            out_empty["ks_state"] = ks_state
            out_empty["ks_active_triggers"] = ks_active_triggers
            out_empty["ks_active"] = len(ks_active_triggers) > 0
            return out_empty

        try:
            ks_rows = ro_conn.execute(
                "SELECT trigger_code, last_action FROM v_quant_ks_state"
            ).fetchall()
        except sqlite3.OperationalError:
            ks_rows = []

        payloads: dict[str, dict[str, Any]] = {}
        sizes_bytes: dict[str, int] = {}
        asof_dates: list[str] = []
        regime_version: str | None = None

        for r in viz_rows:
            vid = str(r["viz_id"])
            payloads[vid] = _safe_json_loads(r["payload_json"])
            sizes_bytes[vid] = int(r["size_bytes"] or 0)
            if r["asof_date"]:
                asof_dates.append(str(r["asof_date"]))
            if regime_version is None and r["regime_version"]:
                regime_version = str(r["regime_version"])

        ks_state = {str(r["trigger_code"]): str(r["last_action"]) for r in ks_rows}
        ks_active_triggers = sorted(k for k, v in ks_state.items() if v == "TRIP")

        return {
            "has_data": len(payloads) > 0,
            "asof_date": max(asof_dates) if asof_dates else None,
            "regime_version": regime_version,
            "payloads": payloads,
            "sizes_bytes": sizes_bytes,
            "ks_state": ks_state,
            "ks_active_triggers": ks_active_triggers,
            "ks_active": len(ks_active_triggers) > 0,
        }
    finally:
        if owns_conn:
            ro_conn.close()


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
        "mvp2_scorecard": load_mvp2_scorecard(db_path),
    }
