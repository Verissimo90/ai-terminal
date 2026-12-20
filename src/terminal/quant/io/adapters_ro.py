"""Adaptador somente-leitura (RO) para Camada A, Camada B, config/universo.yaml e tabelas quant.

Este módulo é o único ponto de ponte entre ``terminal.quant`` e os módulos core de ``terminal.*``.
Conexões abertas por caminho usam ``mode=ro`` e ``PRAGMA query_only = ON``.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Sequence

import pandas as pd

from terminal.db import PROJECT_ROOT, load_yaml, pit_select_financeiro
from terminal.quant.contracts import (
    B_STALE_DAYS,
    C_MIN_CENTRAL,
    CENTRAL_FALSIFIABILITY_RULES,
    CENTRAL_PILLARS,
    MAX_UNIVERSE_TICKERS,
    QUANT_TABLES,
    QuantDbSchemaError,
)

DEFAULT_UNIVERSO_PATH = PROJECT_ROOT / "config" / "universo.yaml"
DEFAULT_LIVE_DB_PATH = PROJECT_ROOT / "data" / "ai_terminal.db"
DEFAULT_MIGRATIONS_DIR = PROJECT_ROOT / "db" / "migrations"


@dataclass(frozen=True)
class UniverseSpec:
    """Metadados congelados do universo carregados de ``config/universo.yaml``."""

    baskets: list[dict[str, Any]]
    all_baskets: list[str]
    central_baskets: list[str]
    assets: list[dict[str, Any]]
    benchmarks: list[dict[str, Any]]
    basket_members: dict[str, list[str]]
    yf_symbol_map: dict[str, str]
    all_tickers: list[str]
    asset_tickers: list[str]
    benchmark_tickers: list[str]


def open_ro_connection(db_path: Path | str) -> sqlite3.Connection:
    """Abre conexão SQLite estritamente somente-leitura (``mode=ro`` + ``PRAGMA query_only=ON``)."""
    p = Path(db_path).resolve()
    if not p.exists():
        raise QuantDbSchemaError(f"Banco SQLite não encontrado: {p}")
    try:
        conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn
    except sqlite3.OperationalError as exc:
        raise QuantDbSchemaError(f"Erro ao abrir banco em modo read-only ({p}): {exc}") from exc


def load_universe_config(config_path: Path | str | None = None) -> UniverseSpec:
    """Carrega ``config/universo.yaml`` resolvendo cestas centrais (DEP-2) e mapa yfinance (DEP-5)."""
    path = Path(config_path) if config_path is not None else DEFAULT_UNIVERSO_PATH
    raw = load_yaml(path)

    baskets = list(raw.get("cestas", []))
    assets = list(raw.get("ativos", []))
    benchmarks = list(raw.get("benchmarks", []))

    all_baskets = sorted(str(b["codigo"]) for b in baskets)
    central_baskets = sorted(
        str(b["codigo"]) for b in baskets if str(b.get("grupo", "")).upper() == "CENTRAL"
    )
    if len(central_baskets) < C_MIN_CENTRAL:
        raise ValueError(
            f"DEP-2 violada: número de cestas centrais ({len(central_baskets)}) < {C_MIN_CENTRAL}."
        )

    basket_members: dict[str, list[str]] = {c: [] for c in all_baskets}
    yf_symbol_map: dict[str, str] = {}
    asset_tickers: list[str] = []

    for asset in assets:
        ticker = str(asset["ticker"])
        cesta = str(asset["cesta"])
        yf_sym = str(asset.get("ticker_fonte_preco") or ticker)
        asset_tickers.append(ticker)
        if cesta in basket_members:
            basket_members[cesta].append(ticker)
        yf_symbol_map[ticker] = yf_sym

    for code in basket_members:
        basket_members[code].sort()

    benchmark_tickers: list[str] = []
    for bench in benchmarks:
        code = str(bench["codigo"])
        yf_sym = str(bench.get("ticker_fonte_preco") or code)
        benchmark_tickers.append(code)
        yf_symbol_map[code] = yf_sym

    asset_tickers.sort()
    benchmark_tickers.sort()
    all_tickers = sorted(yf_symbol_map.keys())

    if len(all_tickers) > MAX_UNIVERSE_TICKERS:
        raise ValueError(
            f"DEP-5 violada: universo tem {len(all_tickers)} tickers > limite {MAX_UNIVERSE_TICKERS}."
        )

    return UniverseSpec(
        baskets=baskets,
        all_baskets=all_baskets,
        central_baskets=central_baskets,
        assets=assets,
        benchmarks=benchmarks,
        basket_members=basket_members,
        yf_symbol_map=yf_symbol_map,
        all_tickers=all_tickers,
        asset_tickers=asset_tickers,
        benchmark_tickers=benchmark_tickers,
    )


def load_layer_a_calendar(conn: sqlite3.Connection, *, fonte: str = "YFINANCE") -> list[str]:
    """Retorna o calendário ordenado de pregões do SPX na Camada A."""
    rows = conn.execute(
        """
        SELECT DISTINCT data_pregao
        FROM vw_precos_diarios_atuais
        WHERE fonte = ? AND ticker = 'SPX' AND close_bruto > 0
        ORDER BY data_pregao ASC
        """,
        (fonte,),
    ).fetchall()
    return [str(r["data_pregao"]) for r in rows]


def load_layer_a_prices(
    conn: sqlite3.Connection,
    *,
    tickers: Sequence[str] | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    fonte: str = "YFINANCE",
) -> pd.DataFrame:
    """Carrega matriz de preços da Camada A usando ``close_ajustado`` (convenção DEP-3 = baskets.py)."""
    clauses = ["fonte = ?", "close_ajustado > 0"]
    params: list[Any] = [fonte]
    if tickers:
        placeholders = ",".join("?" for _ in tickers)
        clauses.append(f"ticker IN ({placeholders})")
        params.extend(tickers)
    if start_date is not None:
        clauses.append("data_pregao >= ?")
        params.append(start_date)
    if end_date is not None:
        clauses.append("data_pregao <= ?")
        params.append(end_date)

    sql = f"""
        SELECT ticker, data_pregao, close_ajustado
        FROM vw_precos_diarios_atuais
        WHERE {' AND '.join(clauses)}
        ORDER BY data_pregao ASC, ticker ASC
    """
    rows = conn.execute(sql, params).fetchall()
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows, columns=["ticker", "data_pregao", "close_ajustado"])
    pivot = df.pivot(index="data_pregao", columns="ticker", values="close_ajustado")
    pivot = pivot.sort_index()
    pivot.index = pivot.index.astype(str)
    return pivot


def load_quant_raw_prices(
    conn: sqlite3.Connection,
    *,
    role: str | None = None,
    tickers: Sequence[str] | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    price_epoch: int | None = None,
) -> pd.DataFrame:
    """Carrega matriz de preços de ``quant_price_raw`` usando ``COALESCE(adj_close, close)`` (DEP-3).

    Quando ``price_epoch`` é ``None``, usa o ``MAX(price_epoch)`` mais recente de cada ticker.
    """
    clauses: list[str] = []
    params: list[Any] = []
    if role is not None:
        clauses.append("q.role = ?")
        params.append(role)
    if tickers:
        placeholders = ",".join("?" for _ in tickers)
        clauses.append(f"q.ticker IN ({placeholders})")
        params.extend(tickers)
    if start_date is not None:
        clauses.append("q.trade_date >= ?")
        params.append(start_date)
    if end_date is not None:
        clauses.append("q.trade_date <= ?")
        params.append(end_date)

    if price_epoch is not None:
        clauses.append("q.price_epoch = ?")
        params.append(int(price_epoch))
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT q.ticker, q.trade_date, COALESCE(q.adj_close, q.close) AS price
            FROM quant_price_raw q
            {where_sql}
            ORDER BY q.trade_date ASC, q.ticker ASC
        """
    else:
        where_extra = f"AND {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            WITH latest_epoch AS (
                SELECT ticker, MAX(price_epoch) AS max_epoch
                FROM quant_price_raw
                GROUP BY ticker
            )
            SELECT q.ticker, q.trade_date, COALESCE(q.adj_close, q.close) AS price
            FROM quant_price_raw q
            JOIN latest_epoch le
              ON le.ticker = q.ticker AND le.max_epoch = q.price_epoch
            WHERE 1 = 1 {where_extra}
            ORDER BY q.trade_date ASC, q.ticker ASC
        """

    rows = conn.execute(sql, params).fetchall()
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows, columns=["ticker", "trade_date", "price"])
    pivot = df.pivot(index="trade_date", columns="ticker", values="price")
    pivot = pivot.sort_index()
    pivot.index = pivot.index.astype(str)
    return pivot


def load_descriptive_calendar(
    conn: sqlite3.Connection,
    *,
    end_date: str | None = None,
    fonte: str = "YFINANCE",
) -> tuple[list[str], str | None]:
    """Retorna ``(calendario_spx_costurado, validated_start)`` até ``end_date``."""
    layer_a_cal = load_layer_a_calendar(conn, fonte=fonte)
    validated_start = layer_a_cal[0] if layer_a_cal else None

    desc_dates: list[str] = []
    # Verifica se quant_price_raw existe antes de consultar
    has_qpr = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='quant_price_raw'"
        ).fetchone()
        is not None
    )
    if has_qpr:
        if validated_start is not None:
            rows = conn.execute(
                """
                WITH latest_epoch AS (
                    SELECT MAX(price_epoch) AS max_epoch FROM quant_price_raw WHERE ticker = 'SPX'
                )
                SELECT DISTINCT q.trade_date
                FROM quant_price_raw q
                JOIN latest_epoch le ON q.price_epoch = le.max_epoch
                WHERE q.ticker = 'SPX'
                  AND q.role = 'DESCRIPTIVE'
                  AND q.trade_date < ?
                ORDER BY q.trade_date ASC
                """,
                (validated_start,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                WITH latest_epoch AS (
                    SELECT MAX(price_epoch) AS max_epoch FROM quant_price_raw WHERE ticker = 'SPX'
                )
                SELECT DISTINCT q.trade_date
                FROM quant_price_raw q
                JOIN latest_epoch le ON q.price_epoch = le.max_epoch
                WHERE q.ticker = 'SPX'
                  AND q.role = 'DESCRIPTIVE'
                ORDER BY q.trade_date ASC
                """
            ).fetchall()
        desc_dates = [str(r["trade_date"]) for r in rows]

    combined = sorted(set(desc_dates) | set(layer_a_cal))
    if end_date is not None:
        combined = [d for d in combined if d <= end_date]
    return combined, validated_start


def get_max_price_epoch(conn: sqlite3.Connection) -> int:
    """Retorna o maior ``price_epoch`` presente em ``quant_price_raw`` (ou 0 se vazia)."""
    row = conn.execute("SELECT MAX(price_epoch) AS max_ep FROM quant_price_raw").fetchone()
    if row is None or row["max_ep"] is None:
        return 0
    return int(row["max_ep"])


def load_coverage_eligibility(conn: sqlite3.Connection, asof_date: str) -> dict[str, bool] | None:
    """Carrega mapa ``ticker -> eligible`` de ``descriptive_history_coverage`` para ``asof_date``."""
    rows = conn.execute(
        """
        SELECT ticker, eligible
        FROM descriptive_history_coverage
        WHERE asof_date = ?
        """,
        (asof_date,),
    ).fetchall()
    if not rows:
        return None
    return {str(r["ticker"]): bool(int(r["eligible"])) for r in rows}


def canonical_sha256_obj(obj: Any) -> str:
    """Hash SHA256 compatível com os golden files de regressão (§6.3)."""
    payload = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_pit_hash(conn: sqlite3.Connection, data_ref: str) -> dict[str, Any]:
    """Executa ``pit_select_financeiro(conn, data_ref)`` (read-only) e retorna contagem e SHA256."""
    rows = pit_select_financeiro(conn, data_ref)
    return {"n_rows": len(rows), "sha256": canonical_sha256_obj(rows)}


def compute_anchor_layer_b_hashes(conn: sqlite3.Connection, anchor_date: str) -> dict[str, Any]:
    """Calcula hashes determinísticos da Camada B (pilares, falseabilidade, sinais) em ``anchor_date``."""
    pilares = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM pilares_semaforo WHERE data_ref = ? ORDER BY id ASC",
            (anchor_date,),
        ).fetchall()
    ]
    fals = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM falseabilidade_estado WHERE data_ref = ? ORDER BY id ASC",
            (anchor_date,),
        ).fetchall()
    ]
    sinais = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM sinais_compostos_estado WHERE data_ref = ? ORDER BY id ASC",
            (anchor_date,),
        ).fetchall()
    ]
    return {
        "anchor_date": anchor_date,
        "pilares_semaforo": {"n_rows": len(pilares), "sha256": canonical_sha256_obj(pilares)},
        "falseabilidade_estado": {"n_rows": len(fals), "sha256": canonical_sha256_obj(fals)},
        "sinais_compostos_estado": {"n_rows": len(sinais), "sha256": canonical_sha256_obj(sinais)},
    }


def compute_table_hash(
    conn: sqlite3.Connection,
    table_name: str,
    *,
    exclude_quant_migration: bool = False,
) -> dict[str, Any]:
    """Calcula contagem e SHA256 determinístico de uma tabela SQLite."""
    cols = [str(r["name"]) for r in conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()]
    order_expr = ", ".join(f'"{c}" ASC' for c in cols)
    if exclude_quant_migration and table_name == "schema_migrations":
        rows = [
            dict(r)
            for r in conn.execute(
                f'SELECT * FROM "{table_name}" WHERE version != ? ORDER BY {order_expr}',
                ("004_quant_layer",),
            ).fetchall()
        ]
    else:
        rows = [
            dict(r)
            for r in conn.execute(f'SELECT * FROM "{table_name}" ORDER BY {order_expr}').fetchall()
        ]
    return {"n_rows": len(rows), "sha256": canonical_sha256_obj(rows)}


def get_schema_inventory(conn: sqlite3.Connection) -> dict[str, Any]:
    """Retorna tabelas, views e estado de ``sqlite_sequence`` do banco atual."""
    objs = conn.execute("SELECT type, name FROM sqlite_master ORDER BY type, name").fetchall()
    tables = sorted(str(r["name"]) for r in objs if r["type"] == "table")
    views = sorted(str(r["name"]) for r in objs if r["type"] == "view")
    seq_rows: list[dict[str, Any]] = []
    if "sqlite_sequence" in tables:
        seq_rows = [
            dict(r)
            for r in conn.execute("SELECT name, seq FROM sqlite_sequence ORDER BY name").fetchall()
        ]
    return {
        "tables": tables,
        "views": views,
        "sqlite_sequence": seq_rows,
        "sqlite_sequence_sha256": canonical_sha256_obj(seq_rows),
    }


def get_quant_status_snapshot(conn: sqlite3.Connection, db_path: Path | str | None = None) -> dict[str, Any]:
    """Coleta status de última data/contagem por tabela quant, KS ativo e tamanho do DB."""
    inv = get_schema_inventory(conn)
    existing_tables = set(inv["tables"])
    existing_views = set(inv["views"])

    date_col_by_table: dict[str, str] = {
        "preregistration_log": "frozen_asof",
        "regime_definitions": "regime_version",
        "quant_param_frozen": "frozen_asof",
        "quant_fetch_log": "end_date",
        "quant_price_raw": "trade_date",
        "descriptive_history_coverage": "asof_date",
        "quant_factor_series": "trade_date",
        "quant_factor_ortho": "asof_date",
        "quant_basket_attribution": "asof_date",
        "quant_basket_metrics": "asof_date",
        "quant_cross_metrics": "asof_date",
        "quant_regime_daily": "asof_date",
        "quant_decision_daily": "asof_date",
        "quant_killswitch_log": "asof_date",
        "quant_event": "open_date",
        "quant_event_outcome": "close_date",
        "quant_validation_summary": "asof_date",
        "quant_neff_daily": "asof_date",
        "quant_viz_payload": "asof_date",
        "quant_run_log": "started_at_utc",
    }

    tables_summary: dict[str, dict[str, Any]] = {}
    for tbl in sorted(QUANT_TABLES):
        if tbl not in existing_tables:
            tables_summary[tbl] = {"exists": False, "n_rows": 0, "last_date": None}
            continue
        dcol = date_col_by_table[tbl]
        row = conn.execute(f"SELECT COUNT(*) AS n, MAX({dcol}) AS last_d FROM {tbl}").fetchone()
        tables_summary[tbl] = {
            "exists": True,
            "n_rows": int(row["n"]),
            "last_date": row["last_d"],
        }

    ks_active: list[dict[str, Any]] = []
    if "v_quant_ks_state" in existing_views:
        ks_rows = conn.execute(
            "SELECT trigger_code, last_action, asof_date, ks_id FROM v_quant_ks_state WHERE last_action = 'TRIP'"
        ).fetchall()
        ks_active = [dict(r) for r in ks_rows]

    cal = load_layer_a_calendar(conn)
    db_size_bytes = Path(db_path).stat().st_size if db_path and Path(db_path).exists() else 0

    return {
        "tables": tables_summary,
        "ks_active": ks_active,
        "layer_a_spx": {
            "validated_start": cal[0] if cal else None,
            "last_trading_day": cal[-1] if cal else None,
            "n_trading_days": len(cal),
        },
        "db_size_bytes": db_size_bytes,
        "db_size_mb": round(db_size_bytes / (1024 * 1024), 3),
    }


@dataclass(frozen=True)
class LayerBSnapshot:
    """Snapshot Point-in-Time da Camada B (MVP 2) lido de forma segura (MAX(id) por entidade)."""

    asof_date: str
    b_data_ref: str | None
    age_days: int | None
    b_stale: int
    tese_geral: str | None
    n_pilares_sem_cob: int
    n_regras_sem_cob: int
    pilares: dict[str, dict[str, Any]]
    falseabilidade: dict[str, dict[str, Any]]
    signals_mvp2: dict[str, dict[str, Any]]


def load_layer_b_snapshot(conn: sqlite3.Connection, asof_date: str) -> LayerBSnapshot:
    """Lê o snapshot PIT estrito (``data_ref <= asof_date``) mais recente da Camada B.

    Seleciona sempre ``MAX(id)`` de cada ``pilar_id``, ``condicao_id`` e ``(sinal_id, variante)``
    para o maior ``data_ref <= asof_date``, evitando duplicidade em tabelas append-only.
    """
    row_p = conn.execute(
        "SELECT MAX(data_ref) AS d FROM pilares_semaforo WHERE data_ref IS NOT NULL AND data_ref <= ?",
        (asof_date,),
    ).fetchone()
    row_f = conn.execute(
        "SELECT MAX(data_ref) AS d FROM falseabilidade_estado WHERE data_ref IS NOT NULL AND data_ref <= ?",
        (asof_date,),
    ).fetchone()
    row_s = conn.execute(
        "SELECT MAX(data_ref) AS d FROM sinais_compostos_estado WHERE data_ref IS NOT NULL AND data_ref <= ?",
        (asof_date,),
    ).fetchone()

    max_ref_p = str(row_p["d"]) if row_p is not None and row_p["d"] is not None else None
    max_ref_f = str(row_f["d"]) if row_f is not None and row_f["d"] is not None else None
    max_ref_s = str(row_s["d"]) if row_s is not None and row_s["d"] is not None else None

    candidates_ref = [d for d in (max_ref_p, max_ref_f) if d is not None]
    b_data_ref = max(candidates_ref) if candidates_ref else None

    pilares: dict[str, dict[str, Any]] = {}
    falseabilidade: dict[str, dict[str, Any]] = {}
    signals_mvp2: dict[str, dict[str, Any]] = {}

    if b_data_ref is not None:
        p_rows = conn.execute(
            """
            SELECT p.id, p.pilar_id, p.periodo_referencia, p.data_ref, p.estado, p.cobertura_ok
            FROM pilares_semaforo p
            JOIN (
                SELECT pilar_id, MAX(id) AS max_id
                FROM pilares_semaforo
                WHERE data_ref = ?
                GROUP BY pilar_id
            ) latest ON p.id = latest.max_id
            ORDER BY p.pilar_id ASC
            """,
            (b_data_ref,),
        ).fetchall()
        for r in p_rows:
            pilares[str(r["pilar_id"])] = {
                "id": int(r["id"]),
                "estado": str(r["estado"]),
                "cobertura_ok": int(r["cobertura_ok"]),
                "periodo_referencia": str(r["periodo_referencia"]),
                "data_ref": str(r["data_ref"]),
            }

        f_rows = conn.execute(
            """
            SELECT f.id, f.condicao_id, f.periodo_referencia, f.data_ref, f.estado, f.cobertura_ok
            FROM falseabilidade_estado f
            JOIN (
                SELECT condicao_id, MAX(id) AS max_id
                FROM falseabilidade_estado
                WHERE data_ref = ?
                GROUP BY condicao_id
            ) latest ON f.id = latest.max_id
            ORDER BY f.condicao_id ASC
            """,
            (b_data_ref,),
        ).fetchall()
        for r in f_rows:
            falseabilidade[str(r["condicao_id"])] = {
                "id": int(r["id"]),
                "estado": str(r["estado"]),
                "cobertura_ok": int(r["cobertura_ok"]),
                "periodo_referencia": str(r["periodo_referencia"]),
                "data_ref": str(r["data_ref"]),
            }

    sig_ref = b_data_ref if (b_data_ref is not None and max_ref_s == b_data_ref) else max_ref_s
    if sig_ref is not None:
        s_rows = conn.execute(
            """
            SELECT s.id, s.sinal_id, s.variante, s.periodo_referencia, s.data_ref, s.estado, s.cobertura_ok
            FROM sinais_compostos_estado s
            JOIN (
                SELECT sinal_id, COALESCE(variante, '') AS var_key, MAX(id) AS max_id
                FROM sinais_compostos_estado
                WHERE data_ref = ?
                GROUP BY sinal_id, COALESCE(variante, '')
            ) latest ON s.id = latest.max_id
            ORDER BY s.sinal_id ASC, COALESCE(s.variante, '') ASC
            """,
            (sig_ref,),
        ).fetchall()
        for r in s_rows:
            sid = str(r["sinal_id"])
            var = str(r["variante"]).strip() if r["variante"] is not None else ""
            key = f"{sid}_{var}" if var else sid
            signals_mvp2[key] = {
                "sinal_id": sid,
                "variante": var or None,
                "estado": str(r["estado"]),
                "cobertura_ok": int(r["cobertura_ok"]),
                "periodo_referencia": str(r["periodo_referencia"]),
                "data_ref": str(r["data_ref"]),
            }

    if b_data_ref is None:
        return LayerBSnapshot(
            asof_date=asof_date,
            b_data_ref=None,
            age_days=None,
            b_stale=1,
            tese_geral=None,
            n_pilares_sem_cob=len(CENTRAL_PILLARS),
            n_regras_sem_cob=len(CENTRAL_FALSIFIABILITY_RULES),
            pilares={},
            falseabilidade={},
            signals_mvp2=signals_mvp2,
        )

    age_days = (date.fromisoformat(asof_date) - date.fromisoformat(b_data_ref)).days
    b_stale = 1 if age_days > B_STALE_DAYS else 0

    n_pilares_sem_cob = sum(
        1 for p in CENTRAL_PILLARS if p not in pilares or int(pilares[p]["cobertura_ok"]) == 0
    )
    n_regras_sem_cob = sum(
        1
        for f in CENTRAL_FALSIFIABILITY_RULES
        if f not in falseabilidade or int(falseabilidade[f]["cobertura_ok"]) == 0
    )
    tese_geral = (
        str(falseabilidade["TESE_GERAL"]["estado"]) if "TESE_GERAL" in falseabilidade else None
    )

    return LayerBSnapshot(
        asof_date=asof_date,
        b_data_ref=b_data_ref,
        age_days=age_days,
        b_stale=b_stale,
        tese_geral=tese_geral,
        n_pilares_sem_cob=n_pilares_sem_cob,
        n_regras_sem_cob=n_regras_sem_cob,
        pilares=pilares,
        falseabilidade=falseabilidade,
        signals_mvp2=signals_mvp2,
    )


def check_pit_integrity_for_ks2(
    conn: sqlite3.Connection,
    asof_date: str,
    *,
    golden_dir: Path | str | None = None,
    anchor_date: str = "2026-12-19",
) -> dict[str, Any]:
    """Verifica violações PIT ou de guardas (a)–(c) / authorizer para avaliação do ``KS2_PIT``."""
    violations: list[str] = []

    # 1. Verifica violação PIT na resposta de pit_select_financeiro(asof_date)
    try:
        pit_rows = pit_select_financeiro(conn, asof_date)
        for r in pit_rows:
            dp = r.get("data_publicacao")
            if dp is not None and str(dp)[:10] > asof_date:
                violations.append(
                    f"pit_leak:{r.get('ticker')}:{r.get('conceito')}:{dp}>{asof_date}"
                )
                break
    except Exception as exc:
        violations.append(f"pit_query_error:{exc}")

    # 2. Verifica registros de saída PIT_VIOLATION(4), DB_SCHEMA/AUTHORIZER(9) ou REGRESSION_FAIL(10) no asof
    has_run_log = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='quant_run_log'"
        ).fetchone()
        is not None
    )
    if has_run_log:
        bad_runs = conn.execute(
            """
            SELECT run_id, command, exit_code
            FROM quant_run_log
            WHERE asof_date = ? AND exit_code IN (4, 9, 10)
            ORDER BY started_at_utc DESC
            LIMIT 5
            """,
            (asof_date,),
        ).fetchall()
        for r in bad_runs:
            violations.append(
                f"run_log_exit_{int(r['exit_code'])}:{r['command']}:{r['run_id']}"
            )

    # 3. Se golden_dir for informado explicitamente, checa guardas (a) e (c)
    if golden_dir is not None:
        gdir = Path(golden_dir)
        g_pit_path = gdir / "golden_pit.json"
        if g_pit_path.exists():
            g_pit = json.loads(g_pit_path.read_text(encoding="utf-8"))
            for d in g_pit.get("dates", []):
                cur = compute_pit_hash(conn, d)
                exp = g_pit["hashes"][d]
                if cur["sha256"] != exp["sha256"] or cur["n_rows"] != exp["n_rows"]:
                    violations.append(f"guard_a_pit_mismatch:{d}")
        g_anchor_path = gdir / "golden_layer_b_anchor.json"
        if g_anchor_path.exists():
            g_anchor = json.loads(g_anchor_path.read_text(encoding="utf-8"))
            cur_anchor = compute_anchor_layer_b_hashes(conn, anchor_date)
            if (
                cur_anchor["pilares_semaforo"] != g_anchor["pilares_semaforo"]
                or cur_anchor["falseabilidade_estado"] != g_anchor["falseabilidade_estado"]
            ):
                violations.append(f"guard_c_anchor_mismatch:{anchor_date}")

    return {"ok": len(violations) == 0, "violations": violations}


def load_ks_state(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Lê o estado atual de todos os gatilhos em ``v_quant_ks_state``."""
    rows = conn.execute(
        """
        SELECT trigger_code, last_action, asof_date, ks_id
        FROM v_quant_ks_state
        ORDER BY trigger_code ASC
        """
    ).fetchall()
    return {str(r["trigger_code"]): dict(r) for r in rows}


def load_active_ks_triggers(conn: sqlite3.Connection) -> list[str]:
    """Retorna lista ordenada de gatilhos com ``last_action = 'TRIP'`` em ``v_quant_ks_state``."""
    rows = conn.execute(
        """
        SELECT trigger_code
        FROM v_quant_ks_state
        WHERE last_action = 'TRIP'
        ORDER BY trigger_code ASC
        """
    ).fetchall()
    return [str(r["trigger_code"]) for r in rows]


def load_latest_ks_trip(conn: sqlite3.Connection, trigger_code: str) -> dict[str, Any] | None:
    """Retorna a linha mais recente de ``TRIP`` de ``trigger_code`` em ``quant_killswitch_log``."""
    row = conn.execute(
        """
        SELECT ks_id, asof_date, trigger_code, action, regime_version, reason, detail_json, created_at_utc
        FROM quant_killswitch_log
        WHERE trigger_code = ? AND action = 'TRIP'
        ORDER BY ks_id DESC
        LIMIT 1
        """,
        (trigger_code,),
    ).fetchone()
    return dict(row) if row is not None else None


def load_closed_alarm_events(
    conn: sqlite3.Connection,
    *,
    regime_version: str,
    asof_date: str,
    limit: int = 3,
) -> list[dict[str, Any]]:
    """Lê os últimos ``limit`` eventos fechados OOS não-sobrepostos de alarme (E1/E2; INCONCLUSIVO ignorado) até ``asof_date``."""
    rows = conn.execute(
        """
        SELECT e.event_id, e.event_type, e.open_date, o.close_date, o.outcome, o.metric_value
        FROM quant_event e
        JOIN quant_event_outcome o ON o.event_id = e.event_id
        WHERE e.regime_version = ?
          AND e.event_type IN ('E1_ESTRESSE', 'E2_DETERIORACAO')
          AND e.in_sample = 0
          AND o.counted_nonoverlap = 1
          AND o.close_date <= ?
          AND o.outcome IN ('CONFIRMADO', 'INVALIDADO')
        ORDER BY o.close_date DESC, e.open_date DESC, e.event_id DESC
        LIMIT ?
        """,
        (regime_version, asof_date, int(limit)),
    ).fetchall()
    return [dict(r) for r in rows]


def has_deploy_for_date(
    conn: sqlite3.Connection,
    *,
    regime_version: str,
    asof_date: str,
) -> bool:
    """Retorna True se existe linha ``DEPLOY`` em ``preregistration_log`` com ``deploy_date <= asof_date``."""
    row = conn.execute(
        """
        SELECT 1
        FROM preregistration_log
        WHERE entry_type = 'DEPLOY'
          AND regime_version = ?
          AND deploy_date <= ?
        LIMIT 1
        """,
        (regime_version, asof_date),
    ).fetchone()
    return row is not None


def has_ks4_rearm_authorization(
    conn: sqlite3.Connection,
    *,
    trip_regime_version: str,
    trip_created_at_utc: str,
) -> bool:
    """Verifica se existe nova ``regime_version`` (PREREG/SUPERSEDE) ou ``PROMOTE`` após o TRIP de KS4."""
    row = conn.execute(
        """
        SELECT 1
        FROM preregistration_log
        WHERE (
            entry_type = 'PROMOTE'
            AND created_at_utc >= ?
        ) OR (
            entry_type IN ('PREREG', 'SUPERSEDE')
            AND regime_version != ?
            AND created_at_utc >= ?
        )
        LIMIT 1
        """,
        (trip_created_at_utc, trip_regime_version, trip_created_at_utc),
    ).fetchone()
    return row is not None


def load_regime_row(
    conn: sqlite3.Connection,
    *,
    asof_date: str,
    regime_version: str,
    history_scope: str = "VALIDATED",
) -> dict[str, Any] | None:
    """Lê a linha exata de ``quant_regime_daily`` para ``(asof_date, regime_version, history_scope)``."""
    row = conn.execute(
        """
        SELECT *
        FROM quant_regime_daily
        WHERE asof_date = ? AND regime_version = ? AND history_scope = ?
        """,
        (asof_date, regime_version, history_scope),
    ).fetchone()
    return dict(row) if row is not None else None


def load_regime_dates(
    conn: sqlite3.Connection,
    *,
    regime_version: str,
    history_scope: str = "VALIDATED",
) -> set[str]:
    """Retorna o conjunto de ``asof_date`` já persistidos em ``quant_regime_daily`` para versão/escopo."""
    rows = conn.execute(
        """
        SELECT asof_date
        FROM quant_regime_daily
        WHERE regime_version = ? AND history_scope = ?
        """,
        (regime_version, history_scope),
    ).fetchall()
    return {str(r["asof_date"]) for r in rows}


def load_regime_rows_before(
    conn: sqlite3.Connection,
    *,
    asof_date: str,
    regime_version: str,
    history_scope: str = "VALIDATED",
    limit: int = 1,
) -> list[dict[str, Any]]:
    """Lê as últimas ``limit`` linhas de ``quant_regime_daily`` estritamente anteriores a ``asof_date``.

    Nota: esta consulta não valida contiguidade SPX; chamadores dependentes do pregão
    imediatamente anterior devem verificar ``asof_date == expected_prev_date`` ou usar ``load_regime_row``.
    """
    rows = conn.execute(
        """
        SELECT *
        FROM quant_regime_daily
        WHERE asof_date < ? AND regime_version = ? AND history_scope = ?
        ORDER BY asof_date DESC
        LIMIT ?
        """,
        (asof_date, regime_version, history_scope, int(limit)),
    ).fetchall()
    return [dict(r) for r in rows]


def load_regime_rows_up_to(
    conn: sqlite3.Connection,
    *,
    asof_date: str,
    regime_version: str,
    history_scope: str = "VALIDATED",
    limit: int = 15,
) -> list[dict[str, Any]]:
    """Lê as últimas ``limit`` linhas de ``quant_regime_daily`` até ``asof_date`` (ordem crescente)."""
    rows = conn.execute(
        """
        SELECT *
        FROM (
            SELECT *
            FROM quant_regime_daily
            WHERE asof_date <= ? AND regime_version = ? AND history_scope = ?
            ORDER BY asof_date DESC
            LIMIT ?
        ) sub
        ORDER BY asof_date ASC
        """,
        (asof_date, regime_version, history_scope, int(limit)),
    ).fetchall()
    return [dict(r) for r in rows]
