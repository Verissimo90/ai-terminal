"""CLI da Camada Quantitativa (Bloco 4A): collect, coverage, factors, metrics, verify, status.

Contratos (§2.1–§2.3 SPEC_QUANT.md):
- ``stdout`` emite sempre um único JSON no envelope ``quant.cli.v1``.
- Logs diagnósticos vão exclusivamente para ``stderr``.
- ``--asof`` obrigatório em comandos de cálculo e validado contra o calendário SPX da Camada A (exit 2).
- Escritas passam exclusivamente por ``QuantWriter`` com ``sqlite3.set_authorizer`` (exit 9 em violação).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from datetime import date
from pathlib import Path
from typing import Any, Callable, Sequence

from terminal.quant.contracts import (
    CALC_VERSION,
    DEFAULT_BACKFILL_START,
    MAX_HTTP_CALLS,
    MIN_ELIGIBLE_N,
    QUANT_TABLES,
    QUANT_VIEWS,
    REGIME_VERSION,
    SIGNAL_VERSION,
    ExitCode,
    QuantArgsError,
    QuantDbSchemaError,
    QuantError,
    QuantRegressionError,
    build_cli_envelope,
    generate_run_id,
    resolve_exit_code,
    status_from_exit_code,
    utc_now_iso,
)
from terminal.quant.io.adapters_ro import (
    DEFAULT_LIVE_DB_PATH,
    DEFAULT_MIGRATIONS_DIR,
    UniverseSpec,
    compute_anchor_layer_b_hashes,
    compute_pit_hash,
    compute_table_hash,
    get_quant_status_snapshot,
    get_schema_inventory,
    load_coverage_eligibility,
    load_descriptive_calendar,
    load_layer_a_calendar,
    load_layer_a_prices,
    load_quant_raw_prices,
    load_universe_config,
    open_ro_connection,
)
from terminal.quant.io.prices_yf import BatchDownloader, collect_5y_prices
from terminal.quant.io.writer import QuantWriter
from terminal.quant.stats.coverage import compute_descriptive_coverage
from terminal.quant.stats.metrics import compute_layer1_metrics
from terminal.quant.stats.ortho import (
    build_factor_series_rows,
    build_raw_factor_returns,
    compute_factors_and_attribution,
)
from terminal.quant.stats.universe import (
    build_stitched_prices,
    compute_basket_returns,
    compute_simple_returns,
)

DEFAULT_GOLDEN_DIR = DEFAULT_LIVE_DB_PATH.parent.parent / "tests" / "quant" / "golden"
DB_SIZE_WARN_MB = 100.0


def _validate_iso_date(value: str | None, flag_name: str) -> str:
    if not value:
        raise QuantArgsError(f"Argumento obrigatório ausente: {flag_name}.")
    cleaned = str(value).strip()
    try:
        parsed = date.fromisoformat(cleaned)
    except ValueError as exc:
        raise QuantArgsError(f"{flag_name} inválido (esperado YYYY-MM-DD): {value!r}") from exc
    return parsed.isoformat()


def _validate_asof_spx_calendar(asof_date: str, spx_calendar: Sequence[str], *, flag_name: str = "--asof") -> None:
    if not spx_calendar:
        raise QuantArgsError("Calendário SPX da Camada A está vazio no banco.")
    if asof_date not in set(spx_calendar):
        raise QuantArgsError(
            f"{flag_name}={asof_date} não é pregão válido do calendário SPX da Camada A "
            f"(faixa disponível: {spx_calendar[0]}..{spx_calendar[-1]})."
        )


def _resolve_eligible_tickers(
    conn: Any,
    asof_date: str,
    stitched_prices: Any,
    all_tickers: Sequence[str],
    calendar: Sequence[str],
) -> set[str]:
    cov_map = load_coverage_eligibility(conn, asof_date)
    if cov_map is not None:
        return {t for t, ok in cov_map.items() if ok}

    cal_asof = [d for d in calendar if d <= asof_date]
    eligible: set[str] = set()
    if len(cal_asof) >= MIN_ELIGIBLE_N:
        threshold = MIN_ELIGIBLE_N
    else:
        threshold = max(1, int(0.9 * len(cal_asof)))

    for t in all_tickers:
        if t in stitched_prices.columns:
            n_val = int(stitched_prices.loc[cal_asof, t].notna().sum())
            if n_val >= threshold:
                eligible.add(t)
    return eligible


def _load_stitched_bundle(
    conn: Any,
    universe: UniverseSpec,
    asof_date: str,
) -> dict[str, Any]:
    calendar, validated_start = load_descriptive_calendar(conn, end_date=asof_date)
    layer_a_prices = load_layer_a_prices(conn, tickers=universe.all_tickers, end_date=asof_date)
    desc_prices = load_quant_raw_prices(
        conn, role="DESCRIPTIVE", tickers=universe.all_tickers, end_date=asof_date
    )
    crosscheck_prices = load_quant_raw_prices(
        conn, role="CROSSCHECK", tickers=universe.all_tickers, end_date=asof_date
    )
    stitched = build_stitched_prices(
        layer_a_prices=layer_a_prices,
        desc_prices=desc_prices,
        calendar=calendar,
        validated_start=validated_start,
        tickers=universe.all_tickers,
    )
    return {
        "calendar": calendar,
        "validated_start": validated_start,
        "layer_a_prices": layer_a_prices,
        "desc_prices": desc_prices,
        "crosscheck_prices": crosscheck_prices,
        "stitched_prices": stitched,
    }


def _cmd_collect(
    args: argparse.Namespace,
    *,
    downloader: BatchDownloader | None = None,
    config_path: Path | None = None,
) -> dict[str, Any]:
    start_date = _validate_iso_date(args.start, "--start")
    end_raw = args.end or args.asof
    end_date = _validate_iso_date(end_raw, "--end")
    universe = load_universe_config(config_path)

    if args.tickers and args.tickers.strip().lower() != "all":
        ticker_list: list[str] | None = [t.strip().upper() for t in args.tickers.split(",") if t.strip()]
    else:
        ticker_list = None

    with QuantWriter.open(args.db, verify_schema=True) as writer:
        layer_a_cal = load_layer_a_calendar(writer.conn)
        if layer_a_cal:
            _validate_asof_spx_calendar(end_date, layer_a_cal, flag_name="--end")
        out = collect_5y_prices(
            writer,
            universe,
            start_date=start_date,
            end_date=end_date,
            tickers=ticker_list,
            max_calls=int(args.max_calls),
            rebase=bool(args.rebase),
            dry_run=bool(args.dry_run),
            downloader=downloader,
        )
        codes = [ExitCode.OK]
        if out["result"]["status"] == "PARTIAL":
            codes.append(ExitCode.INCOMPLETO)
        return {
            "asof": end_date,
            "exit_code": resolve_exit_code(codes),
            "rows_written": out["rows_written"],
            "rows_skipped_idempotent": out["rows_skipped_idempotent"],
            "warnings": out["warnings"],
            "result": out["result"],
        }


def _cmd_coverage(args: argparse.Namespace, *, config_path: Path | None = None) -> dict[str, Any]:
    asof_date = _validate_iso_date(args.asof, "--asof")
    universe = load_universe_config(config_path)

    with QuantWriter.open(args.db, verify_schema=True) as writer:
        layer_a_cal = load_layer_a_calendar(writer.conn)
        _validate_asof_spx_calendar(asof_date, layer_a_cal)

        bundle = _load_stitched_bundle(writer.conn, universe, asof_date)
        rows = compute_descriptive_coverage(
            asof_date=asof_date,
            tickers=universe.all_tickers,
            stitched_prices=bundle["stitched_prices"],
            layer_a_prices=bundle["layer_a_prices"],
            desc_prices=bundle["desc_prices"],
            crosscheck_prices=bundle["crosscheck_prices"],
            calendar=bundle["calendar"],
            validated_start=bundle["validated_start"],
        )

        written, skipped = writer.insert_rows_idempotent(
            "descriptive_history_coverage",
            rows,
            pk_cols=["asof_date", "ticker"],
            dry_run=bool(args.dry_run),
            check_sha256=True,
        )

    warnings: list[dict[str, str]] = []
    ineligible = [r["ticker"] for r in rows if r["eligible"] == 0]
    seam_flagged = [r["ticker"] for r in rows if r["seam_flag"] == 1]
    if seam_flagged:
        warnings.append(
            {"code": "SEAM_WARN", "detail": f"Costura marcada (seam_flag=1) em: {seam_flagged}"}
        )
    if ineligible:
        warnings.append(
            {"code": "INELIGIBLE_TICKERS", "detail": f"Tickers com eligible=0: {ineligible}"}
        )

    rows_written = {"descriptive_history_coverage": written} if written > 0 else {}
    result = {
        "n_tickers": len(rows),
        "n_eligible": sum(1 for r in rows if r["eligible"] == 1),
        "n_ineligible": len(ineligible),
        "ineligible_tickers": ineligible,
        "seam_flagged_tickers": seam_flagged,
        "tickers": [
            {
                "ticker": r["ticker"],
                "first_valid_date": r["first_valid_date"],
                "last_valid_date": r["last_valid_date"],
                "n_valid": r["n_valid"],
                "n_expected": r["n_expected"],
                "n_gaps": r["n_gaps"],
                "max_gap_days": r["max_gap_days"],
                "eligible": r["eligible"],
                "eligibility_reason": r["eligibility_reason"],
                "seam_overlap_days": r["seam_overlap_days"],
                "seam_max_abs_ret_diff": r["seam_max_abs_ret_diff"],
                "seam_flag": r["seam_flag"],
            }
            for r in rows
        ],
    }

    return {
        "asof": asof_date,
        "exit_code": int(ExitCode.OK),
        "rows_written": rows_written,
        "rows_skipped_idempotent": skipped,
        "warnings": warnings,
        "result": result,
    }


def _cmd_factors(args: argparse.Namespace, *, config_path: Path | None = None) -> dict[str, Any]:
    asof_date = _validate_iso_date(args.asof, "--asof")
    scope_arg = str(args.scope or "validated").strip().lower()
    if scope_arg not in ("validated", "descriptive", "both"):
        raise QuantArgsError(f"--scope inválido: {args.scope!r} (esperado validated|descriptive|both).")
    scopes = ["VALIDATED", "DESCRIPTIVE"] if scope_arg == "both" else [scope_arg.upper()]
    universe = load_universe_config(config_path)

    with QuantWriter.open(args.db, verify_schema=True) as writer:
        layer_a_cal = load_layer_a_calendar(writer.conn)
        _validate_asof_spx_calendar(asof_date, layer_a_cal)

        bundle = _load_stitched_bundle(writer.conn, universe, asof_date)
        stitched = bundle["stitched_prices"]
        validated_start = bundle["validated_start"]
        eligible_tickers = _resolve_eligible_tickers(
            writer.conn, asof_date, stitched, universe.all_tickers, bundle["calendar"]
        )

        asset_rets = compute_simple_returns(stitched)
        basket_bundle = compute_basket_returns(
            stitched, universe.basket_members, eligible_tickers=eligible_tickers
        )
        factor_rets = build_raw_factor_returns(asset_rets, basket_bundle.returns)

        series_rows = build_factor_series_rows(
            factor_rets, validated_start=validated_start, asof_date=asof_date
        )

        all_ortho_rows: list[dict[str, Any]] = []
        all_attr_rows: list[dict[str, Any]] = []
        scope_results: dict[str, Any] = {}
        warnings: list[dict[str, str]] = []
        codes: list[int] = [int(ExitCode.OK)]

        for sc in scopes:
            res_sc = compute_factors_and_attribution(
                asof_date=asof_date,
                scope=sc,
                factor_returns_df=factor_rets,
                basket_returns_df=basket_bundle.returns,
                all_baskets=universe.all_baskets,
                validated_start=validated_start,
            )
            all_ortho_rows.extend(res_sc["ortho_rows"])
            all_attr_rows.extend(res_sc["attribution_rows"])
            scope_results[sc] = res_sc["summary"] or {
                "status": res_sc["status"],
                "window_len": res_sc["window_len"],
                "n_obs_available": res_sc.get("n_obs_available", 0),
            }
            if res_sc["status"] in ("INSUFICIENTE", "PARTIAL"):
                codes.append(int(ExitCode.INCOMPLETO))
                warnings.append(
                    {
                        "code": "FACTORS_INCOMPLETE",
                        "detail": f"Escopo {sc} com cobertura parcial/insuficiente em {asof_date}.",
                    }
                )

        rows_written: dict[str, int] = {}
        skipped_total = 0

        w_fs, s_fs = writer.insert_rows_idempotent(
            "quant_factor_series",
            series_rows,
            pk_cols=["trade_date", "factor_code"],
            dry_run=bool(args.dry_run),
            check_sha256=True,
        )
        w_fo, s_fo = writer.insert_rows_idempotent(
            "quant_factor_ortho",
            all_ortho_rows,
            pk_cols=["asof_date", "history_scope", "factor_code"],
            dry_run=bool(args.dry_run),
            check_sha256=True,
        )
        w_ba, s_ba = writer.insert_rows_idempotent(
            "quant_basket_attribution",
            all_attr_rows,
            pk_cols=["asof_date", "basket_id", "history_scope", "factor_code"],
            dry_run=bool(args.dry_run),
            check_sha256=True,
        )
        if w_fs > 0:
            rows_written["quant_factor_series"] = w_fs
        if w_fo > 0:
            rows_written["quant_factor_ortho"] = w_fo
        if w_ba > 0:
            rows_written["quant_basket_attribution"] = w_ba
        skipped_total = s_fs + s_fo + s_ba

    return {
        "asof": asof_date,
        "exit_code": resolve_exit_code(codes),
        "rows_written": rows_written,
        "rows_skipped_idempotent": skipped_total,
        "warnings": warnings,
        "result": {"scopes": scope_results},
    }


def _cmd_metrics(args: argparse.Namespace, *, config_path: Path | None = None) -> dict[str, Any]:
    asof_date = _validate_iso_date(args.asof, "--asof")
    universe = load_universe_config(config_path)

    filter_basket: str | None = None
    if args.basket:
        filter_basket = str(args.basket).strip().upper()
        if filter_basket not in universe.all_baskets:
            raise QuantArgsError(
                f"--basket inválido: {filter_basket!r}. Cestas válidas: {universe.all_baskets}."
            )

    scope_arg = str(args.scope or "validated").strip().lower()
    if scope_arg not in ("validated", "descriptive", "both"):
        raise QuantArgsError(f"--scope inválido: {args.scope!r} (esperado validated|descriptive|both).")
    scopes = ["VALIDATED", "DESCRIPTIVE"] if scope_arg == "both" else [scope_arg.upper()]

    with QuantWriter.open(args.db, verify_schema=True) as writer:
        layer_a_cal = load_layer_a_calendar(writer.conn)
        _validate_asof_spx_calendar(asof_date, layer_a_cal)

        bundle = _load_stitched_bundle(writer.conn, universe, asof_date)
        stitched = bundle["stitched_prices"]
        validated_start = bundle["validated_start"]
        eligible_tickers = _resolve_eligible_tickers(
            writer.conn, asof_date, stitched, universe.all_tickers, bundle["calendar"]
        )

        asset_rets = compute_simple_returns(stitched)
        basket_bundle = compute_basket_returns(
            stitched, universe.basket_members, eligible_tickers=eligible_tickers
        )

        all_basket_rows: list[dict[str, Any]] = []
        all_cross_rows: list[dict[str, Any]] = []
        result_by_scope: dict[str, Any] = {}
        warnings: list[dict[str, str]] = []
        codes: list[int] = [int(ExitCode.OK)]

        for sc in scopes:
            out_sc = compute_layer1_metrics(
                asof_date=asof_date,
                history_scope=sc,
                prices_df=stitched,
                asset_returns_df=asset_rets,
                basket_returns_df=basket_bundle.returns,
                basket_members=universe.basket_members,
                all_baskets=universe.all_baskets,
                central_baskets=universe.central_baskets,
                eligible_tickers=eligible_tickers,
                validated_start=validated_start,
                filter_basket=filter_basket,
            )
            all_basket_rows.extend(out_sc["basket_rows"])
            all_cross_rows.extend(out_sc["cross_rows"])
            result_by_scope[sc] = {
                "baskets": out_sc["baskets"],
                "cross": out_sc["cross"],
                "state_vars": out_sc["state_vars"],
            }
            if any(r["seam_flag"] == 1 for r in out_sc["basket_rows"]):
                warnings.append(
                    {"code": "SEAM_WARN", "detail": f"Lookback em {sc} cruzou a costura (seam_flag=1)."}
                )
            if out_sc["has_incomplete"]:
                codes.append(int(ExitCode.INCOMPLETO))
                warnings.append(
                    {"code": "METRICS_INCOMPLETE", "detail": f"Há métricas INSUFICIENTE em {sc} ({asof_date})."}
                )

        rows_written: dict[str, int] = {}
        w_bm, s_bm = writer.insert_rows_idempotent(
            "quant_basket_metrics",
            all_basket_rows,
            pk_cols=["asof_date", "basket_id", "metric_code", "history_scope"],
            dry_run=bool(args.dry_run),
            check_sha256=True,
        )
        w_cm, s_cm = writer.insert_rows_idempotent(
            "quant_cross_metrics",
            all_cross_rows,
            pk_cols=["asof_date", "metric_code", "horizon", "scope_key", "history_scope"],
            dry_run=bool(args.dry_run),
            check_sha256=True,
        )
        if w_bm > 0:
            rows_written["quant_basket_metrics"] = w_bm
        if w_cm > 0:
            rows_written["quant_cross_metrics"] = w_cm
        skipped_total = s_bm + s_cm

    primary_scope = scopes[0]
    return {
        "asof": asof_date,
        "exit_code": resolve_exit_code(codes),
        "rows_written": rows_written,
        "rows_skipped_idempotent": skipped_total,
        "warnings": warnings,
        "result": (
            result_by_scope[primary_scope]
            if len(scopes) == 1
            else {"scopes": result_by_scope}
        ),
    }


def _cmd_verify(args: argparse.Namespace) -> dict[str, Any]:
    anchor = _validate_iso_date(args.anchor or "2026-12-19", "--anchor")
    golden_dir = Path(args.golden_dir) if args.golden_dir else DEFAULT_GOLDEN_DIR
    migrations_dir = Path(args.migrations_dir) if args.migrations_dir else DEFAULT_MIGRATIONS_DIR

    conn = open_ro_connection(args.db)
    try:
        inv = get_schema_inventory(conn)
        existing_tables = set(inv["tables"])
        existing_views = set(inv["views"])
        missing_q_tables = sorted(QUANT_TABLES - existing_tables)
        missing_q_views = sorted(QUANT_VIEWS - existing_views)
        if missing_q_tables or missing_q_views:
            raise QuantDbSchemaError(
                f"Schema 004 incompleto/ausente: tabelas={missing_q_tables}, views={missing_q_views}"
            )

        checks: dict[str, Any] = {}
        failures: list[str] = []
        warnings: list[dict[str, str]] = []

        # (a) PIT hashes
        g_pit_path = golden_dir / "golden_pit.json"
        if g_pit_path.exists():
            g_pit = json.loads(g_pit_path.read_text(encoding="utf-8"))
            pit_details: dict[str, Any] = {}
            pit_ok = True
            for d in g_pit["dates"]:
                cur = compute_pit_hash(conn, d)
                exp = g_pit["hashes"][d]
                ok = cur["sha256"] == exp["sha256"] and cur["n_rows"] == exp["n_rows"]
                pit_details[d] = {"ok": ok, "n_rows": cur["n_rows"], "sha256": cur["sha256"]}
                if not ok:
                    pit_ok = False
                    failures.append(f"guard_a_pit_mismatch:{d}")
            checks["a_pit_hashes"] = {"ok": pit_ok, "dates": pit_details}
        else:
            failures.append(f"missing_golden:{g_pit_path}")

        # (b) Schema count (+20 tables, +1 view, sqlite_sequence unchanged)
        g_schema_path = golden_dir / "golden_schema.json"
        if g_schema_path.exists():
            g_schema = json.loads(g_schema_path.read_text(encoding="utf-8"))
            base_tables = set(g_schema["tables"])
            base_views = set(g_schema["views"])
            added_tables = sorted(existing_tables - base_tables)
            removed_tables = sorted(base_tables - existing_tables)
            added_views = sorted(existing_views - base_views)
            removed_views = sorted(base_views - existing_views)
            seq_ok = inv["sqlite_sequence_sha256"] == g_schema["sqlite_sequence_sha256"]
            schema_ok = (
                not removed_tables
                and not removed_views
                and set(added_tables) == QUANT_TABLES
                and len(added_tables) == 20
                and set(added_views) == QUANT_VIEWS
                and len(added_views) == 1
                and seq_ok
            )
            if not schema_ok:
                failures.append("guard_b_schema_mismatch")
            checks["b_schema_objects"] = {
                "ok": schema_ok,
                "base_tables": len(base_tables),
                "added_tables": len(added_tables),
                "added_views": len(added_views),
                "sqlite_sequence_unchanged": seq_ok,
            }
        else:
            failures.append(f"missing_golden:{g_schema_path}")

        # (c) Anchor Layer B snapshot
        g_anchor_path = golden_dir / "golden_layer_b_anchor.json"
        if g_anchor_path.exists():
            g_anchor = json.loads(g_anchor_path.read_text(encoding="utf-8"))
            cur_anchor = compute_anchor_layer_b_hashes(conn, anchor)
            p_ok = cur_anchor["pilares_semaforo"] == g_anchor["pilares_semaforo"]
            f_ok = cur_anchor["falseabilidade_estado"] == g_anchor["falseabilidade_estado"]
            s_ok = cur_anchor["sinais_compostos_estado"] == g_anchor["sinais_compostos_estado"]
            anchor_ok = p_ok and f_ok and s_ok
            if not anchor_ok:
                failures.append("guard_c_anchor_mismatch")
            checks["c_layer_b_anchor"] = {
                "ok": anchor_ok,
                "anchor": anchor,
                "pilares_ok": p_ok,
                "falseabilidade_ok": f_ok,
                "sinais_ok": s_ok,
            }
        else:
            failures.append(f"missing_golden:{g_anchor_path}")

        # (e) All non-quant tables intact
        g_nq_path = golden_dir / "golden_non_quant_tables.json"
        if g_nq_path.exists():
            g_nq = json.loads(g_nq_path.read_text(encoding="utf-8"))
            mismatched_tables: list[str] = []
            for tbl, exp in g_nq["tables"].items():
                cur = compute_table_hash(conn, tbl, exclude_quant_migration=True)
                if cur["sha256"] != exp["sha256"] or cur["n_rows"] != exp["n_rows"]:
                    mismatched_tables.append(tbl)
            e_ok = len(mismatched_tables) == 0
            if not e_ok:
                failures.append(f"guard_e_non_quant_modified:{mismatched_tables}")
            checks["e_non_quant_tables"] = {
                "ok": e_ok,
                "checked_tables": len(g_nq["tables"]),
                "mismatched_tables": mismatched_tables,
            }
        else:
            failures.append(f"missing_golden:{g_nq_path}")

        # (f) Migrations 001..003 hashes
        g_mig_path = golden_dir / "golden_migrations.json"
        if g_mig_path.exists():
            g_mig = json.loads(g_mig_path.read_text(encoding="utf-8"))
            mig_details: dict[str, Any] = {}
            f_ok = True
            for fname, exp in g_mig["migrations"].items():
                p = migrations_dir / fname
                if not p.exists():
                    f_ok = False
                    mig_details[fname] = {"ok": False, "error": "missing"}
                    continue
                cur_sha = hashlib.sha256(p.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
                ok = cur_sha == exp["sha256_text"]
                mig_details[fname] = {"ok": ok, "sha256": cur_sha}
                if not ok:
                    f_ok = False
            if not f_ok:
                failures.append("guard_f_migrations_modified")
            checks["f_migrations_001_003"] = {"ok": f_ok, "files": mig_details}
        else:
            failures.append(f"missing_golden:{g_mig_path}")

        db_size_bytes = Path(args.db).stat().st_size if Path(args.db).exists() else 0
        db_size_mb = round(db_size_bytes / (1024 * 1024), 3)
        if db_size_mb > DB_SIZE_WARN_MB:
            warnings.append(
                {"code": "DB_SIZE_WARN", "detail": f"Tamanho do DB ({db_size_mb} MB) excede {DB_SIZE_WARN_MB} MB."}
            )

        result = {
            "anchor": anchor,
            "all_passed": len(failures) == 0,
            "failures": failures,
            "checks": checks,
            "db_size_bytes": db_size_bytes,
            "db_size_mb": db_size_mb,
        }
        exit_code = int(ExitCode.OK) if not failures else int(ExitCode.REGRESSION_FAIL)
        return {
            "asof": anchor,
            "exit_code": exit_code,
            "rows_written": {},
            "rows_skipped_idempotent": 0,
            "warnings": warnings,
            "errors": [{"code": "REGRESSION_FAIL", "detail": f} for f in failures],
            "result": result,
        }
    finally:
        conn.close()


def _cmd_status(args: argparse.Namespace) -> dict[str, Any]:
    conn = open_ro_connection(args.db)
    try:
        snap = get_quant_status_snapshot(conn, db_path=args.db)
        return {
            "asof": snap["layer_a_spx"]["last_trading_day"],
            "exit_code": int(ExitCode.OK),
            "rows_written": {},
            "rows_skipped_idempotent": 0,
            "warnings": [],
            "result": {
                "calc_version": CALC_VERSION,
                "regime_version": REGIME_VERSION,
                "signal_version": SIGNAL_VERSION,
                **snap,
            },
        }
    finally:
        conn.close()


def register_quant_subparsers(parent_subparsers: Any) -> None:
    """Registra o comando ``quant`` e os subcomandos do Bloco 4A no parser principal."""
    p_quant = parent_subparsers.add_parser(
        "quant",
        help="Camada Quantitativa (Bloco 4A: collect, coverage, factors, metrics, verify, status).",
    )
    q_sub = p_quant.add_subparsers(dest="quant_command", required=True)

    def _add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--db", type=Path, default=DEFAULT_LIVE_DB_PATH, help="Caminho da base SQLite.")
        p.add_argument("--asof", type=str, default=None, help="Data de referência (pregão SPX YYYY-MM-DD).")
        p.add_argument("--dry-run", action="store_true", help="Executa validação/cálculo sem gravar no banco.")
        p.add_argument("--run-id", type=str, default=None, help="Identificador explícito da execução.")

    p_collect = q_sub.add_parser("collect", help="Backfill único 5a via yfinance (lotes <= 10, teto <= 12 chamadas).")
    _add_common(p_collect)
    p_collect.add_argument("--start", type=str, default=DEFAULT_BACKFILL_START, help="Data inicial (YYYY-MM-DD).")
    p_collect.add_argument("--end", type=str, default=None, help="Data final (pregão SPX YYYY-MM-DD).")
    p_collect.add_argument("--tickers", type=str, default="all", help="'all' ou lista CSV de tickers.")
    p_collect.add_argument("--max-calls", type=int, default=MAX_HTTP_CALLS, help="Teto rígido de chamadas HTTP (<=12).")
    p_collect.add_argument("--rebase", action="store_true", help="Cria novo price_epoch sem sobrescrever.")

    p_cov = q_sub.add_parser("coverage", help="Calcula descriptive_history_coverage e auditoria de costura.")
    _add_common(p_cov)

    p_fac = q_sub.add_parser("factors", help="Calcula fatores brutos, MGS/VIF e atribuição por cesta.")
    _add_common(p_fac)
    p_fac.add_argument(
        "--scope",
        type=str,
        default="validated",
        help="Escopo de ortogonalização/atribuição: validated|descriptive|both.",
    )

    p_met = q_sub.add_parser("metrics", help="Calcula métricas fixas M1–M5 e variáveis S1–S7.")
    _add_common(p_met)
    p_met.add_argument("--basket", type=str, default=None, help="Filtra cálculo de quant_basket_metrics para 1 cesta.")
    p_met.add_argument(
        "--scope",
        type=str,
        default="validated",
        help="Escopo das métricas: validated|descriptive|both.",
    )

    p_ver = q_sub.add_parser("verify", help="Valida guardas de regressão (a),(b),(c),(e),(f) contra golden files.")
    _add_common(p_ver)
    p_ver.add_argument("--anchor", type=str, default="2026-12-19", help="Data âncora da Camada B (YYYY-MM-DD).")
    p_ver.add_argument("--golden-dir", type=Path, default=None, help="Diretório dos golden files.")
    p_ver.add_argument("--migrations-dir", type=Path, default=None, help="Diretório das migrações SQL.")

    p_stat = q_sub.add_parser("status", help="Exibe última data por tabela quant, KS ativo, versão e tamanho do DB.")
    _add_common(p_stat)


def run_quant_command(
    args: argparse.Namespace,
    *,
    downloader: BatchDownloader | None = None,
    config_path: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """Executa um subcomando quant retornando ``(exit_code, envelope_dict)`` sem sair do processo."""
    t0 = time.perf_counter()
    started_at = utc_now_iso()
    cmd = str(getattr(args, "quant_command", "unknown"))
    run_id = getattr(args, "run_id", None) or generate_run_id()
    asof_hint = getattr(args, "asof", None) or getattr(args, "end", None) or getattr(args, "anchor", None)
    is_write_cmd = cmd in ("collect", "coverage", "factors", "metrics")
    dry_run = bool(getattr(args, "dry_run", False))

    exit_code = int(ExitCode.OK)
    rows_written: dict[str, int] = {}
    rows_skipped = 0
    warnings: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    result: Any = {}
    resolved_asof: str | None = asof_hint

    try:
        if cmd == "collect":
            out = _cmd_collect(args, downloader=downloader, config_path=config_path)
        elif cmd == "coverage":
            out = _cmd_coverage(args, config_path=config_path)
        elif cmd == "factors":
            out = _cmd_factors(args, config_path=config_path)
        elif cmd == "metrics":
            out = _cmd_metrics(args, config_path=config_path)
        elif cmd == "verify":
            out = _cmd_verify(args)
        elif cmd == "status":
            out = _cmd_status(args)
        else:
            raise QuantArgsError(f"Subcomando quant desconhecido no Bloco 4A: {cmd!r}")

        resolved_asof = out.get("asof", resolved_asof)
        exit_code = int(out["exit_code"])
        rows_written = dict(out.get("rows_written") or {})
        rows_skipped = int(out.get("rows_skipped_idempotent") or 0)
        warnings = list(out.get("warnings") or [])
        errors = list(out.get("errors") or [])
        result = out.get("result") or {}

    except QuantError as exc:
        exit_code = int(exc.exit_code)
        errors = [{"code": exc.error_code, "detail": str(exc)}]
    except Exception as exc:
        exit_code = int(ExitCode.UNEXPECTED)
        errors = [{"code": type(exc).__name__, "detail": str(exc)}]
        print(f"[quant:{cmd}] erro inesperado: {type(exc).__name__}: {exc}", file=sys.stderr)

    elapsed_ms = int((time.perf_counter() - t0) * 1000)

    # Grava log em quant_run_log apenas para comandos de escrita, fora de dry-run e quando 004 está presente
    if is_write_cmd and not dry_run and exit_code != int(ExitCode.DB_SCHEMA):
        try:
            with QuantWriter.open(args.db, verify_schema=True) as log_writer:
                log_writer.log_run(
                    run_id=run_id,
                    command=cmd,
                    asof_date=resolved_asof,
                    exit_code=exit_code,
                    status=status_from_exit_code(exit_code),
                    started_at_utc=started_at,
                    finished_at_utc=utc_now_iso(),
                    rows_written=rows_written,
                    warnings=warnings,
                )
        except Exception as log_exc:
            print(f"[quant:{cmd}] aviso ao gravar quant_run_log: {log_exc}", file=sys.stderr)

    envelope = build_cli_envelope(
        command=cmd,
        asof=resolved_asof,
        run_id=run_id,
        exit_code=exit_code,
        rows_written=rows_written,
        rows_skipped_idempotent=rows_skipped,
        warnings=warnings,
        errors=errors,
        result=result,
        elapsed_ms=elapsed_ms,
        preregistration_sha256=None,
    )
    return exit_code, envelope


def dispatch_quant_command(args: argparse.Namespace) -> int:
    """Executa o subcomando quant, imprime exatamente um JSON em stdout e retorna exit_code."""
    exit_code, envelope = run_quant_command(args)
    print(json.dumps(envelope, indent=2, ensure_ascii=False, default=str))
    return exit_code
