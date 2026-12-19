"""Runner CLI unificado do AI Terminal (MVP 1).

Uso principal:
    python -m terminal.cli update-mvp1 --db data/ai_terminal.db

Executa em sequência:
1. Migrações SQLite e sincronização de configurações YAML + inputs manuais.
2. Ingestão de preços Camada A (yfinance + validação ABB + gaps + Stooq) e cálculo das 12 cestas EW_DIARIO_V1.
3. Ingestão SEC EDGAR (companyfacts com cache local) dos 4 hyperscalers, normalização e KPIs TTM.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Sequence

from terminal.db import init_db
from terminal.ingest.edgar import (
    DEFAULT_EDGAR_CACHE_DIR,
    ingest_hyperscalers_edgar,
    summarize_hyperscalers_edgar,
)
from terminal.ingest.prices import (
    DEFAULT_HISTORY_MONTHS,
    DEFAULT_LIVE_DB_PATH,
    ingest_prices,
)
from terminal.normalize.baskets import (
    calculate_and_persist_baskets,
    summarize_baskets_coverage,
)


def run_update_mvp1(
    *,
    db_path: Path | str = DEFAULT_LIVE_DB_PATH,
    months: int = DEFAULT_HISTORY_MONTHS,
    skip_prices: bool = False,
    skip_stooq: bool = False,
    stooq_sample: int = 8,
    skip_edgar: bool = False,
    force_refresh_edgar: bool = False,
    edgar_cache_dir: Path | str = DEFAULT_EDGAR_CACHE_DIR,
    user_agent: str | None = None,
    tipo_execucao: str = "CLI",
) -> dict[str, Any]:
    """Executa o pipeline completo de atualização do MVP 1 em um único comando."""
    conn = init_db(db_path=db_path, sync_configs=True)
    report: dict[str, Any] = {
        "db_path": str(db_path),
        "configs": {},
        "precos": None,
        "cestas": None,
        "edgar": None,
        "hyperscalers_resumo": [],
    }
    try:
        report["configs"] = {
            "cfg_cestas": int(conn.execute("SELECT COUNT(*) FROM cfg_cestas").fetchone()[0]),
            "cfg_ativos": int(conn.execute("SELECT COUNT(*) FROM cfg_ativos").fetchone()[0]),
            "cfg_fx": int(conn.execute("SELECT COUNT(*) FROM cfg_fx").fetchone()[0]),
            "cfg_xbrl_tags": int(conn.execute("SELECT COUNT(*) FROM cfg_xbrl_tags").fetchone()[0]),
            "cfg_limiares": int(conn.execute("SELECT COUNT(*) FROM cfg_limiares").fetchone()[0]),
        }

        if not skip_prices:
            price_rep = ingest_prices(
                conn,
                months=months,
                run_stooq_validation=not skip_stooq,
                stooq_sample_size=stooq_sample,
                tipo_execucao=tipo_execucao,
            )
            basket_rep = calculate_and_persist_baskets(conn, tipo_execucao=tipo_execucao)
            cov_rep = summarize_baskets_coverage(conn)
            report["precos"] = {
                "run_id": price_rep["run_id"],
                "status": price_rep["status"],
                "ativos_ok": price_rep["ativos_ok"],
                "ativos_falha": price_rep["ativos_falha"],
                "registros_inseridos": price_rep["registros_inseridos"],
                "registros_ignorados": price_rep["registros_ignorados"],
                "total_violacoes_gap": price_rep["gaps"]["total_violacoes"],
                "stooq_status": price_rep["stooq"]["status_resumo"] if price_rep.get("stooq") else "PULADO",
            }
            report["cestas"] = {
                "run_id": basket_rep["run_id"],
                "total_cestas": basket_rep["total_cestas"],
                "registros_persistidos": basket_rep["registros_persistidos"],
                "cobertura_count": len(cov_rep),
            }

        if not skip_edgar:
            edgar_rep = ingest_hyperscalers_edgar(
                conn,
                cache_dir=edgar_cache_dir,
                user_agent=user_agent,
                force_refresh=force_refresh_edgar,
                tipo_execucao=tipo_execucao,
            )
            report["edgar"] = edgar_rep
            report["hyperscalers_resumo"] = summarize_hyperscalers_edgar(conn)

        return report
    finally:
        conn.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m terminal.cli",
        description="CLI de atualização e auditoria do AI Terminal (MVP 1).",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_mvp1 = subparsers.add_parser(
        "update-mvp1",
        help="Roda migrações, sync de configs, preços/cestas e SEC EDGAR dos hyperscalers.",
    )
    p_mvp1.add_argument("--db", type=Path, default=DEFAULT_LIVE_DB_PATH, help="Caminho da base SQLite.")
    p_mvp1.add_argument("--months", type=int, default=DEFAULT_HISTORY_MONTHS, help="Meses de histórico de preços.")
    p_mvp1.add_argument("--skip-prices", action="store_true", help="Pula ingestão de preços e cálculo de cestas.")
    p_mvp1.add_argument("--skip-stooq", action="store_true", help="Pula validação cruzada Stooq.")
    p_mvp1.add_argument("--stooq-sample", type=int, default=8, help="Amostra de tickers na validação Stooq.")
    p_mvp1.add_argument("--skip-edgar", action="store_true", help="Pula ingestão SEC EDGAR.")
    p_mvp1.add_argument(
        "--force-refresh-edgar",
        action="store_true",
        help="Força download na SEC EDGAR ignorando cache local.",
    )
    p_mvp1.add_argument("--user-agent", type=str, default=None, help="Header User-Agent para SEC EDGAR.")

    return parser


def main(argv: Sequence[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "update-mvp1":
        report = run_update_mvp1(
            db_path=args.db,
            months=args.months,
            skip_prices=args.skip_prices,
            skip_stooq=args.skip_stooq,
            stooq_sample=args.stooq_sample,
            skip_edgar=args.skip_edgar,
            force_refresh_edgar=args.force_refresh_edgar,
            user_agent=args.user_agent,
        )
        print(json.dumps(report, indent=2, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
