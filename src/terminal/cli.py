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
import sys
from pathlib import Path
from typing import Any, Sequence

from terminal.db import DEFAULT_MANUAL_INPUTS_PATH, init_db
from terminal.engine import evaluate_mvp2_engine
from terminal.quant.cli_quant import dispatch_quant_command, register_quant_subparsers
from terminal.ingest.edgar import (
    DEFAULT_EDGAR_CACHE_DIR,
    ingest_all_edgar_issuers,
    ingest_hyperscalers_edgar,
    summarize_edgar_coverage,
    summarize_hyperscalers_edgar,
    summarize_semis_dio,
)
from terminal.ingest.fred import (
    DEFAULT_FRED_CACHE_DIR,
    DEFAULT_FRED_START_DATE,
    ingest_fred_data,
    summarize_fred_series,
)
from terminal.ingest.manual import ingest_manual_inputs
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


def run_update_mvp2_data(
    *,
    db_path: Path | str = DEFAULT_LIVE_DB_PATH,
    fred_start_date: str = DEFAULT_FRED_START_DATE,
    fred_cache_dir: Path | str = DEFAULT_FRED_CACHE_DIR,
    fred_api_key: str | None = None,
    force_refresh_fred: bool = False,
    skip_fred: bool = False,
    edgar_cache_dir: Path | str = DEFAULT_EDGAR_CACHE_DIR,
    force_refresh_edgar: bool = False,
    skip_edgar: bool = False,
    edgar_tickers: Sequence[str] | None = None,
    user_agent: str | None = None,
    manual_inputs_path: Path | str = DEFAULT_MANUAL_INPUTS_PATH,
    skip_manual: bool = False,
    tipo_execucao: str = "CLI",
) -> dict[str, Any]:
    """Executa o pipeline completo do Bloco 3A (FRED + SEC EDGAR da cadeia + manual_inputs.yaml)."""
    conn = init_db(db_path=db_path, sync_configs=True)
    report: dict[str, Any] = {
        "db_path": str(db_path),
        "fred": None,
        "fred_resumo": [],
        "edgar_cadeia": None,
        "edgar_cobertura": [],
        "semis_dio": [],
        "big4_resumo": [],
        "manual_inputs": None,
    }
    try:
        if not skip_fred:
            report["fred"] = ingest_fred_data(
                conn,
                start_date=fred_start_date,
                cache_dir=fred_cache_dir,
                api_key=fred_api_key,
                force_refresh=force_refresh_fred,
                tipo_execucao=tipo_execucao,
            )
            report["fred_resumo"] = summarize_fred_series(conn)

        if not skip_edgar:
            report["edgar_cadeia"] = ingest_all_edgar_issuers(
                conn,
                tickers=edgar_tickers,
                cache_dir=edgar_cache_dir,
                user_agent=user_agent,
                force_refresh=force_refresh_edgar,
                tipo_execucao=tipo_execucao,
            )
            report["edgar_cobertura"] = summarize_edgar_coverage(conn)
            report["semis_dio"] = summarize_semis_dio(conn)
            report["big4_resumo"] = summarize_hyperscalers_edgar(conn)

        if not skip_manual:
            report["manual_inputs"] = ingest_manual_inputs(
                conn,
                manual_inputs_path=manual_inputs_path,
                tipo_execucao=tipo_execucao,
            )

        return report
    finally:
        conn.close()


def run_evaluate_mvp2(
    *,
    db_path: Path | str = DEFAULT_LIVE_DB_PATH,
    data_ref: str | None = None,
    periodo_referencia: str | None = None,
    sync_configs: bool = True,
    tipo_execucao: str = "CLI",
) -> dict[str, Any]:
    """Executa apenas o Motor Determinístico do Bloco 3B sobre o SQLite local (100% offline)."""
    conn = init_db(db_path=db_path, sync_configs=sync_configs)
    try:
        report = evaluate_mvp2_engine(
            conn,
            data_ref=data_ref,
            periodo_referencia=periodo_referencia,
            tipo_execucao=tipo_execucao,
        )
        return {"db_path": str(db_path), **report}
    finally:
        conn.close()


def run_update_mvp2(
    *,
    db_path: Path | str = DEFAULT_LIVE_DB_PATH,
    months: int = DEFAULT_HISTORY_MONTHS,
    skip_prices: bool = False,
    skip_stooq: bool = False,
    stooq_sample: int = 8,
    fred_start_date: str = DEFAULT_FRED_START_DATE,
    fred_cache_dir: Path | str = DEFAULT_FRED_CACHE_DIR,
    fred_api_key: str | None = None,
    force_refresh_fred: bool = False,
    skip_fred: bool = False,
    edgar_cache_dir: Path | str = DEFAULT_EDGAR_CACHE_DIR,
    force_refresh_edgar: bool = False,
    skip_edgar: bool = False,
    edgar_tickers: Sequence[str] | None = None,
    user_agent: str | None = None,
    manual_inputs_path: Path | str = DEFAULT_MANUAL_INPUTS_PATH,
    skip_manual: bool = False,
    data_ref: str | None = None,
    periodo_referencia: str | None = None,
    tipo_execucao: str = "CLI",
) -> dict[str, Any]:
    """Pipeline completo MVP 2: Camada A (preços/cestas) -> Bloco 3A (FRED/EDGAR/manuais) -> Bloco 3B (Motor)."""
    mvp1_prices = (
        run_update_mvp1(
            db_path=db_path,
            months=months,
            skip_prices=False,
            skip_stooq=skip_stooq,
            stooq_sample=stooq_sample,
            skip_edgar=True,
            tipo_execucao=tipo_execucao,
        )
        if not skip_prices
        else None
    )
    mvp2_data = run_update_mvp2_data(
        db_path=db_path,
        fred_start_date=fred_start_date,
        fred_cache_dir=fred_cache_dir,
        fred_api_key=fred_api_key,
        force_refresh_fred=force_refresh_fred,
        skip_fred=skip_fred,
        edgar_cache_dir=edgar_cache_dir,
        force_refresh_edgar=force_refresh_edgar,
        skip_edgar=skip_edgar,
        edgar_tickers=edgar_tickers,
        user_agent=user_agent,
        manual_inputs_path=manual_inputs_path,
        skip_manual=skip_manual,
        tipo_execucao=tipo_execucao,
    )
    evaluation = run_evaluate_mvp2(
        db_path=db_path,
        data_ref=data_ref,
        periodo_referencia=periodo_referencia,
        sync_configs=False,
        tipo_execucao=tipo_execucao,
    )
    return {
        "db_path": str(db_path),
        "camada_a": mvp1_prices,
        "bloco_3a_dados": mvp2_data,
        "bloco_3b_motor": evaluation,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m terminal.cli",
        description="CLI de atualização, avaliação e auditoria do AI Terminal (MVP 1 + MVP 2 Blocos 3A/3B).",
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

    p_mvp2 = subparsers.add_parser(
        "update-mvp2-data",
        help="Bloco 3A: ingestão FRED (FX + PPI), SEC EDGAR da cadeia completa (10-K) e manual_inputs.yaml.",
    )
    p_mvp2.add_argument("--db", type=Path, default=DEFAULT_LIVE_DB_PATH, help="Caminho da base SQLite.")
    p_mvp2.add_argument(
        "--fred-start-date",
        type=str,
        default=DEFAULT_FRED_START_DATE,
        help="Data inicial das séries FRED (YYYY-MM-DD).",
    )
    p_mvp2.add_argument("--skip-fred", action="store_true", help="Pula ingestão FRED.")
    p_mvp2.add_argument(
        "--force-refresh-fred",
        action="store_true",
        help="Força download no FRED ignorando cache local.",
    )
    p_mvp2.add_argument("--skip-edgar", action="store_true", help="Pula ingestão SEC EDGAR da cadeia.")
    p_mvp2.add_argument(
        "--force-refresh-edgar",
        action="store_true",
        help="Força download na SEC EDGAR ignorando cache local.",
    )
    p_mvp2.add_argument("--user-agent", type=str, default=None, help="Header User-Agent para SEC EDGAR.")
    p_mvp2.add_argument(
        "--manual-inputs",
        type=Path,
        default=DEFAULT_MANUAL_INPUTS_PATH,
        help="Caminho do arquivo manual_inputs.yaml.",
    )
    p_mvp2.add_argument("--skip-manual", action="store_true", help="Pula sincronização de manual_inputs.yaml.")

    p_eval = subparsers.add_parser(
        "evaluate-mvp2",
        help="Bloco 3B: executa o motor determinístico (KPIs, F1-F5, S1-S5 e Semáforos P1-P6) 100% offline.",
    )
    p_eval.add_argument("--db", type=Path, default=DEFAULT_LIVE_DB_PATH, help="Caminho da base SQLite.")
    p_eval.add_argument(
        "--data-ref",
        type=str,
        default=None,
        help="Data de corte Point-in-Time YYYY-MM-DD (padrão: hoje).",
    )
    p_eval.add_argument(
        "--periodo",
        type=str,
        default=None,
        help="Trimestre de referência explícito YYYYQn (padrão: último trimestre consolidado Big4).",
    )
    p_eval.add_argument(
        "--no-sync-configs",
        action="store_true",
        help="Não re-sincroniza YAML de configuração antes de avaliar.",
    )

    p_full = subparsers.add_parser(
        "update-mvp2",
        help="Pipeline completo MVP 2: Camada A (preços/cestas) + Bloco 3A (FRED/EDGAR/manuais) + Bloco 3B (Motor).",
    )
    p_full.add_argument("--db", type=Path, default=DEFAULT_LIVE_DB_PATH, help="Caminho da base SQLite.")
    p_full.add_argument("--months", type=int, default=DEFAULT_HISTORY_MONTHS, help="Meses de histórico de preços.")
    p_full.add_argument("--skip-prices", action="store_true", help="Pula ingestão de preços e cálculo de cestas.")
    p_full.add_argument("--skip-stooq", action="store_true", help="Pula validação cruzada Stooq.")
    p_full.add_argument("--stooq-sample", type=int, default=8, help="Amostra de tickers na validação Stooq.")
    p_full.add_argument(
        "--fred-start-date",
        type=str,
        default=DEFAULT_FRED_START_DATE,
        help="Data inicial das séries FRED (YYYY-MM-DD).",
    )
    p_full.add_argument("--skip-fred", action="store_true", help="Pula ingestão FRED.")
    p_full.add_argument("--force-refresh-fred", action="store_true", help="Força download no FRED.")
    p_full.add_argument("--skip-edgar", action="store_true", help="Pula ingestão SEC EDGAR da cadeia.")
    p_full.add_argument("--force-refresh-edgar", action="store_true", help="Força download na SEC EDGAR.")
    p_full.add_argument("--user-agent", type=str, default=None, help="Header User-Agent para SEC EDGAR.")
    p_full.add_argument(
        "--manual-inputs",
        type=Path,
        default=DEFAULT_MANUAL_INPUTS_PATH,
        help="Caminho do arquivo manual_inputs.yaml.",
    )
    p_full.add_argument("--skip-manual", action="store_true", help="Pula sincronização de manual_inputs.yaml.")
    p_full.add_argument("--data-ref", type=str, default=None, help="Data de corte Point-in-Time YYYY-MM-DD.")
    p_full.add_argument("--periodo", type=str, default=None, help="Trimestre de referência YYYYQn.")

    register_quant_subparsers(subparsers)

    return parser


def main(argv: Sequence[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "quant":
        exit_code = dispatch_quant_command(args)
        if exit_code != 0:
            sys.exit(exit_code)
        return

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
    elif args.command == "evaluate-mvp2":
        report = run_evaluate_mvp2(
            db_path=args.db,
            data_ref=args.data_ref,
            periodo_referencia=args.periodo,
            sync_configs=not args.no_sync_configs,
        )
        print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    elif args.command == "update-mvp2":
        report = run_update_mvp2(
            db_path=args.db,
            months=args.months,
            skip_prices=args.skip_prices,
            skip_stooq=args.skip_stooq,
            stooq_sample=args.stooq_sample,
            fred_start_date=args.fred_start_date,
            force_refresh_fred=args.force_refresh_fred,
            skip_fred=args.skip_fred,
            force_refresh_edgar=args.force_refresh_edgar,
            skip_edgar=args.skip_edgar,
            user_agent=args.user_agent,
            manual_inputs_path=args.manual_inputs,
            skip_manual=args.skip_manual,
            data_ref=args.data_ref,
            periodo_referencia=args.periodo,
        )
        print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    elif args.command == "update-mvp2-data":
        report = run_update_mvp2_data(
            db_path=args.db,
            fred_start_date=args.fred_start_date,
            force_refresh_fred=args.force_refresh_fred,
            skip_fred=args.skip_fred,
            force_refresh_edgar=args.force_refresh_edgar,
            skip_edgar=args.skip_edgar,
            user_agent=args.user_agent,
            manual_inputs_path=args.manual_inputs,
            skip_manual=args.skip_manual,
        )
        print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    elif args.command == "evaluate-mvp2":
        report = run_evaluate_mvp2(
            db_path=args.db,
            data_ref=args.data_ref,
            periodo_referencia=args.periodo,
            sync_configs=not args.no_sync_configs,
        )
        print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    elif args.command == "update-mvp2":
        report = run_update_mvp2(
            db_path=args.db,
            months=args.months,
            skip_prices=args.skip_prices,
            skip_stooq=args.skip_stooq,
            stooq_sample=args.stooq_sample,
            fred_start_date=args.fred_start_date,
            force_refresh_fred=args.force_refresh_fred,
            skip_fred=args.skip_fred,
            force_refresh_edgar=args.force_refresh_edgar,
            skip_edgar=args.skip_edgar,
            user_agent=args.user_agent,
            manual_inputs_path=args.manual_inputs,
            skip_manual=args.skip_manual,
            data_ref=args.data_ref,
            periodo_referencia=args.periodo,
        )
        print(json.dumps(report, indent=2, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
