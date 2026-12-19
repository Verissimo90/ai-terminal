"""Adaptador somente-leitura (RO) para Camada A, Camada B, config/universo.yaml e tabelas quant.

Este módulo é o único ponto de ponte entre ``terminal.quant`` e os módulos core de ``terminal.*``.
Conexões abertas por caminho usam ``mode=ro`` e ``PRAGMA query_only = ON``.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import pandas as pd

from terminal.db import PROJECT_ROOT, load_yaml, pit_select_financeiro
from terminal.quant.contracts import (
    C_MIN_CENTRAL,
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
