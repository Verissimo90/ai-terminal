"""CLI da Camada Quantitativa (Blocos 4A, 4B e 4C): collect, coverage, factors, metrics,
preregister, regime, killswitch, ceiling, events, validate, snapshot, deploy, run-daily,
verify, status.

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

from terminal.quant.ceiling.killswitch import (
    attempt_rearm_killswitch,
    evaluate_all_killswitches,
    record_ks_trip_if_inactive,
)
from terminal.quant.ceiling.layer3 import build_layer3_decision_row
from terminal.quant.contracts import (
    CALC_VERSION,
    DEFAULT_BACKFILL_START,
    MAX_HTTP_CALLS,
    MIN_ELIGIBLE_N,
    QUANT_TABLES,
    QUANT_VIEWS,
    REGIME_CODES,
    REGIME_VERSION,
    SIGNAL_VERSION,
    ExitCode,
    QuantArgsError,
    QuantDbSchemaError,
    QuantError,
    QuantPreregMismatchError,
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
    has_deploy_for_date,
    load_active_ks_triggers,
    load_coverage_eligibility,
    load_descriptive_calendar,
    load_layer_a_calendar,
    load_layer_a_prices,
    load_layer_b_snapshot,
    load_quant_raw_prices,
    load_regime_dates,
    load_regime_row,
    load_universe_config,
    open_ro_connection,
)
from terminal.quant.io.prices_yf import BatchDownloader, collect_5y_prices
from terminal.quant.io.writer import QuantWriter
from terminal.quant.regime.hysteresis import run_hysteresis_series, state_from_db_row
from terminal.quant.regime.state import compute_daily_state_series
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
    compute_central_ew_returns,
    compute_simple_returns,
)
from terminal.quant.validation.events import (
    close_due_events,
    open_events_for_transitions,
)
from terminal.quant.validation.neff import build_neff_daily_rows
from terminal.quant.validation.status import compute_validation_summary
from terminal.quant.versioning import (
    generate_prereg_document,
    load_and_validate_prereg_file,
    register_deploy,
    register_preregistration,
    verify_preregistration_integrity,
    write_prereg_file,
)
from terminal.quant.viz.payloads import build_all_viz_payload_rows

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


def _trip_ks5_on_prereg_failure(
    writer: QuantWriter,
    *,
    asof_date: str,
    prereg_report: Any,
    dry_run: bool,
) -> dict[str, int]:
    """Dispara ``KS5_PREREG`` em ``quant_killswitch_log`` se houver adulteração detectada."""
    if prereg_report.expected_sha256 is None:
        return {}
    w, _ = record_ks_trip_if_inactive(
        writer,
        asof_date=asof_date,
        trigger_code="KS5_PREREG",
        regime_version=prereg_report.regime_version,
        reason=prereg_report.reason or "PREREG_MISMATCH",
        detail={
            "regime_version": prereg_report.regime_version,
            "expected_sha256": prereg_report.expected_sha256,
            "computed_sha256": prereg_report.computed_sha256,
        },
        dry_run=dry_run,
    )
    return {"quant_killswitch_log": w} if w > 0 else {}


def _cmd_preregister(args: argparse.Namespace, *, config_path: Path | None = None) -> dict[str, Any]:
    file_arg = getattr(args, "file", None)
    tag_arg = getattr(args, "tag", None)
    if not file_arg:
        raise QuantArgsError("Argumento obrigatório ausente: --file.")
    if not tag_arg or not str(tag_arg).strip():
        raise QuantArgsError("Argumento obrigatório ausente: --tag.")

    prereg_path = Path(file_arg)
    tag = str(tag_arg).strip()
    generate = bool(getattr(args, "generate", False))
    dry_run = bool(getattr(args, "dry_run", False))
    supersedes = getattr(args, "supersedes", None)
    notes = getattr(args, "notes", None)

    with QuantWriter.open(args.db, verify_schema=True) as writer:
        if generate:
            frozen_asof = _validate_iso_date(args.asof, "--asof")
            layer_a_cal = load_layer_a_calendar(writer.conn)
            _validate_asof_spx_calendar(frozen_asof, layer_a_cal)

            universe = load_universe_config(config_path)
            bundle = _load_stitched_bundle(writer.conn, universe, frozen_asof)
            stitched = bundle["stitched_prices"]
            eligible_tickers = _resolve_eligible_tickers(
                writer.conn, frozen_asof, stitched, universe.all_tickers, bundle["calendar"]
            )
            asset_rets = compute_simple_returns(stitched)
            basket_bundle = compute_basket_returns(
                stitched, universe.basket_members, eligible_tickers=eligible_tickers
            )
            state_df, ret63_df = compute_daily_state_series(
                prices_df=stitched,
                asset_returns_df=asset_rets,
                basket_returns_df=basket_bundle.returns,
                basket_members=universe.basket_members,
                all_baskets=universe.all_baskets,
                central_baskets=universe.central_baskets,
                eligible_tickers=eligible_tickers,
            )
            prereg_doc = generate_prereg_document(
                state_df=state_df,
                ret63_df=ret63_df,
                basket_returns_df=basket_bundle.returns,
                asset_returns_df=asset_rets,
                central_baskets=universe.central_baskets,
                frozen_asof=frozen_asof,
                regime_version=REGIME_VERSION,
                signal_version=SIGNAL_VERSION,
            )
            if not dry_run:
                write_prereg_file(prereg_path, prereg_doc)
        else:
            prereg_doc = load_and_validate_prereg_file(prereg_path)

        reg_out = register_preregistration(
            writer,
            prereg_doc,
            tag=tag,
            supersedes_sha256=supersedes,
            notes=notes,
            dry_run=dry_run,
        )

    return {
        "asof": reg_out["frozen_asof"],
        "exit_code": int(ExitCode.OK),
        "preregistration_sha256": reg_out["preregistration_sha256"],
        "rows_written": reg_out["rows_written"],
        "rows_skipped_idempotent": reg_out["rows_skipped_idempotent"],
        "warnings": [],
        "result": {
            "file": str(prereg_path),
            "generated": generate,
            "tag": reg_out["tag"],
            "regime_version": reg_out["regime_version"],
            "signal_version": reg_out["signal_version"],
            "frozen_asof": reg_out["frozen_asof"],
            "preregistration_sha256": reg_out["preregistration_sha256"],
            "supersedes": reg_out["supersedes"],
            "n_regime_definitions": reg_out["n_regime_definitions"],
            "n_param_frozen": reg_out["n_param_frozen"],
        },
    }


def _cmd_regime(args: argparse.Namespace, *, config_path: Path | None = None) -> dict[str, Any]:
    asof_date = _validate_iso_date(args.asof, "--asof")
    backfill_from_raw = getattr(args, "backfill_from", None)
    backfill_from = _validate_iso_date(backfill_from_raw, "--backfill-from") if backfill_from_raw else None
    if backfill_from is not None and backfill_from > asof_date:
        raise QuantArgsError(f"--backfill-from ({backfill_from}) não pode ser posterior a --asof ({asof_date}).")

    scope_arg = str(getattr(args, "scope", None) or "validated").strip().lower()
    if scope_arg not in ("validated", "descriptive", "both"):
        raise QuantArgsError(f"--scope inválido: {scope_arg!r} (esperado validated|descriptive|both).")
    scopes = ["DESCRIPTIVE", "VALIDATED"] if scope_arg == "both" else [scope_arg.upper()]
    dry_run = bool(getattr(args, "dry_run", False))
    universe = load_universe_config(config_path)

    with QuantWriter.open(args.db, verify_schema=True) as writer:
        layer_a_cal = load_layer_a_calendar(writer.conn)
        _validate_asof_spx_calendar(asof_date, layer_a_cal)

        prereg_report = verify_preregistration_integrity(writer.conn, regime_version=REGIME_VERSION)
        if not prereg_report.ok:
            ks_written = _trip_ks5_on_prereg_failure(
                writer,
                asof_date=asof_date,
                prereg_report=prereg_report,
                dry_run=dry_run,
            )
            return {
                "asof": asof_date,
                "exit_code": int(ExitCode.PREREG_MISMATCH),
                "preregistration_sha256": prereg_report.expected_sha256,
                "rows_written": ks_written,
                "rows_skipped_idempotent": 0,
                "warnings": [],
                "errors": [
                    {
                        "code": "PREREG_MISMATCH",
                        "detail": prereg_report.reason or "Integridade de pré-registro violada (KS5_PREREG).",
                    }
                ],
                "result": {
                    "ks5_tripped": prereg_report.expected_sha256 is not None,
                    "expected_sha256": prereg_report.expected_sha256,
                    "computed_sha256": prereg_report.computed_sha256,
                },
            }

        bundle = _load_stitched_bundle(writer.conn, universe, asof_date)
        stitched = bundle["stitched_prices"]
        calendar = bundle["calendar"]
        validated_start = bundle["validated_start"]
        eligible_tickers = _resolve_eligible_tickers(
            writer.conn, asof_date, stitched, universe.all_tickers, calendar
        )
        asset_rets = compute_simple_returns(stitched)
        basket_bundle = compute_basket_returns(
            stitched, universe.basket_members, eligible_tickers=eligible_tickers
        )

        # Determina datas alvo por escopo
        target_dates_by_scope: dict[str, list[str]] = {}
        scope_calendars: dict[str, list[str]] = {}
        union_dates: set[str] = set()
        for sc in scopes:
            if sc == "DESCRIPTIVE":
                sc_cal = list(calendar)
            else:
                sc_cal = [d for d in calendar if validated_start is None or d >= validated_start]
            scope_calendars[sc] = sc_cal
            if backfill_from is not None:
                sc_targets = [d for d in sc_cal if backfill_from <= d <= asof_date]
            else:
                sc_targets = [asof_date] if asof_date in set(sc_cal) else []
            target_dates_by_scope[sc] = sc_targets
            union_dates.update(sc_targets)

        # F-02: Validação estritamente fail-closed de contiguidade SPX e proibição de escrita fora de ordem
        # (executada para todos os escopos antes de qualquer cálculo ou escrita)
        for sc in scopes:
            sc_targets = target_dates_by_scope[sc]
            if not sc_targets:
                continue
            sc_cal = scope_calendars[sc]
            sc_cal_pos = {d: i for i, d in enumerate(sc_cal)}
            existing_dates = load_regime_dates(
                writer.conn,
                regime_version=REGIME_VERSION,
                history_scope=sc,
            )
            first_target = sc_targets[0]
            first_idx = sc_cal_pos[first_target]

            # 1) Se sc_targets[0] ainda não estiver persistido e idx > 0, exige linha exata em sc_cal[idx - 1]
            if first_target not in existing_dates and first_idx > 0:
                expected_prev = sc_cal[first_idx - 1]
                if expected_prev not in existing_dates:
                    prior_existing = [d for d in existing_dates if d < first_target and d in sc_cal_pos]
                    if prior_existing:
                        last_prior = max(prior_existing)
                        suggested_from = sc_cal[sc_cal_pos[last_prior] + 1]
                    else:
                        suggested_from = sc_cal[0]
                    raise QuantArgsError(
                        f"Lacuna de contiguidade SPX em quant_regime_daily ({sc}): "
                        f"para calcular {first_target}, exige-se linha persistida exatamente no pregão anterior "
                        f"{expected_prev}. Execute com --backfill-from {suggested_from}."
                    )

            # 2) Proíbe escrita retroativa fora de ordem: se houver qualquer linha com asof_date > d para d novo
            new_targets = [d for d in sc_targets if d not in existing_dates]
            if new_targets and existing_dates:
                max_existing = max(existing_dates)
                out_of_order = [d for d in new_targets if max_existing > d]
                if out_of_order:
                    raise QuantArgsError(
                        f"Execução retroativa fora de ordem proibida em quant_regime_daily ({sc}): "
                        f"já existe linha persistida posterior ({max_existing}) às datas novas "
                        f"{out_of_order[:5]} (total={len(out_of_order)}). "
                        f"Apenas reexecuções idempotentes sobre linhas já existentes são permitidas."
                    )

        ordered_union = [d for d in calendar if d in union_dates]
        state_df_all, _ = compute_daily_state_series(
            prices_df=stitched,
            asset_returns_df=asset_rets,
            basket_returns_df=basket_bundle.returns,
            basket_members=universe.basket_members,
            all_baskets=universe.all_baskets,
            central_baskets=universe.central_baskets,
            eligible_tickers=eligible_tickers,
            target_dates=ordered_union,
        )

        all_rows: list[dict[str, Any]] = []
        scope_summaries: dict[str, Any] = {}
        codes: list[int] = [int(ExitCode.OK)]
        warnings: list[dict[str, str]] = []
        ts_utc = utc_now_iso()

        for sc in scopes:
            sc_targets = target_dates_by_scope[sc]
            if not sc_targets:
                scope_summaries[sc] = {"n_days": 0, "asof_row": None, "regime_counts": {}}
                continue

            sc_cal = scope_calendars[sc]
            first_idx = sc_cal.index(sc_targets[0])
            prev_row = (
                load_regime_row(
                    writer.conn,
                    asof_date=sc_cal[first_idx - 1],
                    regime_version=REGIME_VERSION,
                    history_scope=sc,
                )
                if first_idx > 0
                else None
            )
            init_state = state_from_db_row(prev_row)

            deploy_map: dict[str, bool] = {}
            if sc == "VALIDATED":
                for d in sc_targets:
                    deploy_map[d] = has_deploy_for_date(
                        writer.conn,
                        regime_version=REGIME_VERSION,
                        asof_date=d,
                    )

            sc_state_df = state_df_all.loc[sc_targets]
            sc_rows = run_hysteresis_series(
                state_df=sc_state_df,
                params=prereg_report.params,
                history_scope=sc,
                preregistration_sha256=str(prereg_report.expected_sha256),
                initial_state=init_state,
                regime_version=REGIME_VERSION,
                signal_version=prereg_report.signal_version or SIGNAL_VERSION,
                reliability_status="PRE_VALIDACAO",
                deploy_dates_check=deploy_map,
                computed_at_utc=ts_utc,
            )
            all_rows.extend(sc_rows)

            last_row = sc_rows[-1]
            if last_row["regime_status"] in ("INCOMPLETO", "SEM_DADOS"):
                codes.append(int(ExitCode.INCOMPLETO))
                warnings.append(
                    {
                        "code": "REGIME_INCOMPLETE",
                        "detail": f"Regime em {sc} ({asof_date}) com status={last_row['regime_status']}.",
                    }
                )

            freq: dict[str, int] = {rc: 0 for rc in REGIME_CODES}
            sem_dados_n = 0
            incompleto_n = 0
            for r in sc_rows:
                if r["regime"] in freq:
                    freq[r["regime"]] += 1
                if r["regime_status"] == "SEM_DADOS":
                    sem_dados_n += 1
                elif r["regime_status"] == "INCOMPLETO":
                    incompleto_n += 1

            scope_summaries[sc] = {
                "n_days": len(sc_rows),
                "first_date": sc_rows[0]["asof_date"],
                "last_date": last_row["asof_date"],
                "regime": last_row["regime"],
                "candidate_regime": last_row["candidate_regime"],
                "regime_status": last_row["regime_status"],
                "pending_candidate": last_row["pending_candidate"],
                "pending_count": last_row["pending_count"],
                "regime_since": last_row["regime_since"],
                "positive_confirmation": last_row["positive_confirmation"],
                "reliability_status": last_row["reliability_status"],
                "in_sample": last_row["in_sample"],
                "state": json.loads(last_row["state_json"]),
                "regime_counts": freq,
                "n_sem_dados": sem_dados_n,
                "n_incompleto": incompleto_n,
            }

        written, skipped = writer.insert_rows_idempotent(
            "quant_regime_daily",
            all_rows,
            pk_cols=["asof_date", "regime_version", "history_scope"],
            dry_run=dry_run,
            check_sha256=True,
        )

    rows_written = {"quant_regime_daily": written} if written > 0 else {}
    primary = scopes[-1]
    res_body: dict[str, Any] = (
        scope_summaries[primary] if len(scopes) == 1 else {"scopes": scope_summaries}
    )
    return {
        "asof": asof_date,
        "exit_code": resolve_exit_code(codes),
        "preregistration_sha256": prereg_report.expected_sha256,
        "rows_written": rows_written,
        "rows_skipped_idempotent": skipped,
        "warnings": warnings,
        "result": res_body,
    }


def _cmd_killswitch(args: argparse.Namespace, *, config_path: Path | None = None) -> dict[str, Any]:
    asof_date = _validate_iso_date(args.asof, "--asof")
    rearm_trigger = getattr(args, "rearm", None)
    rearm_reason = getattr(args, "reason", None)
    golden_dir = getattr(args, "golden_dir", None)
    anchor_date = getattr(args, "anchor", None) or "2026-12-19"
    dry_run = bool(getattr(args, "dry_run", False))
    universe = load_universe_config(config_path)

    with QuantWriter.open(args.db, verify_schema=True) as writer:
        layer_a_cal = load_layer_a_calendar(writer.conn)
        _validate_asof_spx_calendar(asof_date, layer_a_cal)

        bundle = _load_stitched_bundle(writer.conn, universe, asof_date)
        stitched = bundle["stitched_prices"]
        calendar = bundle["calendar"]
        eligible_tickers = _resolve_eligible_tickers(
            writer.conn, asof_date, stitched, universe.all_tickers, calendar
        )
        asset_rets = compute_simple_returns(stitched)
        basket_bundle = compute_basket_returns(
            stitched, universe.basket_members, eligible_tickers=eligible_tickers
        )

        # Calcula state_df apenas nos últimos 15 pregões para fallback de KS3 / rearm
        tail_dates = calendar[-15:] if len(calendar) >= 15 else list(calendar)
        state_df, _ = compute_daily_state_series(
            prices_df=stitched,
            asset_returns_df=asset_rets,
            basket_returns_df=basket_bundle.returns,
            basket_members=universe.basket_members,
            all_baskets=universe.all_baskets,
            central_baskets=universe.central_baskets,
            eligible_tickers=eligible_tickers,
            target_dates=tail_dates,
        )

        prereg_report = verify_preregistration_integrity(writer.conn, regime_version=REGIME_VERSION)

        if rearm_trigger is not None:
            rearm_out = attempt_rearm_killswitch(
                writer,
                asof_date=asof_date,
                trigger_code=str(rearm_trigger),
                reason=rearm_reason,
                calendar=calendar,
                prices_df=stitched,
                basket_returns_df=basket_bundle.returns,
                universe=universe,
                eligible_tickers=eligible_tickers,
                regime_version=REGIME_VERSION,
                state_df=state_df,
                golden_dir=golden_dir,
                anchor_date=anchor_date,
                dry_run=dry_run,
            )
            if not rearm_out["rearm_accepted"]:
                return {
                    "asof": asof_date,
                    "exit_code": int(ExitCode.KILLSWITCH),
                    "preregistration_sha256": prereg_report.expected_sha256,
                    "rows_written": {},
                    "rows_skipped_idempotent": 0,
                    "warnings": [],
                    "errors": [
                        {"code": rearm_out["error_code"], "detail": rearm_out["detail"]}
                    ],
                    "result": rearm_out,
                }
            still_active = len(rearm_out["active_triggers"]) > 0
            return {
                "asof": asof_date,
                "exit_code": int(ExitCode.KILLSWITCH) if still_active else int(ExitCode.OK),
                "preregistration_sha256": prereg_report.expected_sha256,
                "rows_written": rearm_out["rows_written"],
                "rows_skipped_idempotent": rearm_out["rows_skipped_idempotent"],
                "warnings": [],
                "result": rearm_out,
            }

        eval_out = evaluate_all_killswitches(
            writer,
            asof_date=asof_date,
            calendar=calendar,
            prices_df=stitched,
            basket_returns_df=basket_bundle.returns,
            universe=universe,
            eligible_tickers=eligible_tickers,
            regime_version=REGIME_VERSION,
            state_df=state_df,
            golden_dir=golden_dir,
            anchor_date=anchor_date,
            dry_run=dry_run,
        )

    codes: list[int] = [int(ExitCode.OK)]
    warnings: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    if not eval_out["prereg_ok"]:
        codes.append(int(ExitCode.PREREG_MISMATCH))
        errors.append(
            {
                "code": "PREREG_MISMATCH",
                "detail": eval_out["evaluations"]["KS5_PREREG"]["reason"],
            }
        )
    if eval_out["ks_active"]:
        codes.append(int(ExitCode.KILLSWITCH))
    ks3_detail = eval_out["evaluations"]["KS3_DRIFT"].get("detail", {})
    if ks3_detail.get("gap_detected"):
        codes.append(int(ExitCode.INCOMPLETO))
        warnings.append(
            {
                "code": "KS3_CALENDAR_GAP",
                "detail": (
                    f"Lacuna no calendário SPX detectada para KS3_DRIFT em {asof_date} "
                    f"(esperado={ks3_detail.get('expected_dates')}, encontrado={ks3_detail.get('found_dates')})."
                ),
            }
        )

    return {
        "asof": asof_date,
        "exit_code": resolve_exit_code(codes),
        "preregistration_sha256": eval_out["preregistration_sha256"],
        "rows_written": eval_out["rows_written"],
        "rows_skipped_idempotent": eval_out["rows_skipped_idempotent"],
        "warnings": warnings,
        "errors": errors,
        "result": eval_out,
    }


def _cmd_ceiling(args: argparse.Namespace) -> dict[str, Any]:
    asof_date = _validate_iso_date(args.asof, "--asof")
    dry_run = bool(getattr(args, "dry_run", False))

    with QuantWriter.open(args.db, verify_schema=True) as writer:
        layer_a_cal = load_layer_a_calendar(writer.conn)
        _validate_asof_spx_calendar(asof_date, layer_a_cal)

        prereg_report = verify_preregistration_integrity(writer.conn, regime_version=REGIME_VERSION)
        if not prereg_report.ok:
            ks_written = _trip_ks5_on_prereg_failure(
                writer,
                asof_date=asof_date,
                prereg_report=prereg_report,
                dry_run=dry_run,
            )
            return {
                "asof": asof_date,
                "exit_code": int(ExitCode.PREREG_MISMATCH),
                "preregistration_sha256": prereg_report.expected_sha256,
                "rows_written": ks_written,
                "rows_skipped_idempotent": 0,
                "warnings": [],
                "errors": [
                    {
                        "code": "PREREG_MISMATCH",
                        "detail": prereg_report.reason or "Integridade de pré-registro violada (KS5_PREREG).",
                    }
                ],
                "result": {
                    "ks5_tripped": prereg_report.expected_sha256 is not None,
                    "expected_sha256": prereg_report.expected_sha256,
                    "computed_sha256": prereg_report.computed_sha256,
                },
            }

        regime_row = load_regime_row(
            writer.conn,
            asof_date=asof_date,
            regime_version=REGIME_VERSION,
            history_scope="VALIDATED",
        )
        if regime_row is None:
            regime_row = load_regime_row(
                writer.conn,
                asof_date=asof_date,
                regime_version=REGIME_VERSION,
                history_scope="DESCRIPTIVE",
            )

        layer_b = load_layer_b_snapshot(writer.conn, asof_date)
        active_ks = load_active_ks_triggers(writer.conn)
        has_dep = has_deploy_for_date(
            writer.conn,
            regime_version=REGIME_VERSION,
            asof_date=asof_date,
        )

        decision_row = build_layer3_decision_row(
            asof_date=asof_date,
            regime_row=regime_row,
            layer_b=layer_b,
            active_ks_triggers=active_ks,
            preregistration_sha256=str(prereg_report.expected_sha256),
            has_deploy=has_dep,
            regime_version=REGIME_VERSION,
            signal_version=prereg_report.signal_version or SIGNAL_VERSION,
        )

        written, skipped = writer.insert_rows_idempotent(
            "quant_decision_daily",
            [decision_row],
            pk_cols=["asof_date", "regime_version"],
            dry_run=dry_run,
            check_sha256=True,
        )

    codes: list[int] = [int(ExitCode.OK)]
    warnings: list[dict[str, str]] = []
    if decision_row["ks_active"] == 1:
        codes.append(int(ExitCode.KILLSWITCH))
    if decision_row["ceiling_data"] != "PLENA":
        codes.append(int(ExitCode.INCOMPLETO))
        warnings.append(
            {
                "code": "CEILING_DATA_INCOMPLETE",
                "detail": f"ceiling_data={decision_row['ceiling_data']} em {asof_date}.",
            }
        )
    if decision_row["b_data_ref"] is None:
        warnings.append(
            {
                "code": "LAYER_B_SNAPSHOT_MISSING",
                "detail": f"Nenhum snapshot da Camada B com data_ref <= {asof_date} (regra B2 -> SUSPENSA).",
            }
        )
    elif decision_row["b_stale"] == 1:
        warnings.append(
            {
                "code": "LAYER_B_SNAPSHOT_STALE",
                "detail": f"Snapshot da Camada B ({decision_row['b_data_ref']}) obsoleto em {asof_date}.",
            }
        )

    rows_written = {"quant_decision_daily": written} if written > 0 else {}
    return {
        "asof": asof_date,
        "exit_code": resolve_exit_code(codes),
        "preregistration_sha256": prereg_report.expected_sha256,
        "rows_written": rows_written,
        "rows_skipped_idempotent": skipped,
        "warnings": warnings,
        "result": {
            "asof_date": decision_row["asof_date"],
            "regime_version": decision_row["regime_version"],
            "mode": decision_row["mode"],
            "ceiling_final": decision_row["ceiling_final"],
            "ceiling_regime": decision_row["ceiling_regime"],
            "ceiling_b": decision_row["ceiling_b"],
            "ceiling_data": decision_row["ceiling_data"],
            "ceiling_killswitch": decision_row["ceiling_killswitch"],
            "ks_active": decision_row["ks_active"],
            "tese_geral": decision_row["tese_geral"],
            "n_pilares_sem_cob": decision_row["n_pilares_sem_cob"],
            "n_regras_sem_cob": decision_row["n_regras_sem_cob"],
            "b_data_ref": decision_row["b_data_ref"],
            "b_stale": decision_row["b_stale"],
            "justification": json.loads(decision_row["justification_json"]),
            "invalidation_condition": decision_row["invalidation_condition"],
            "costs_modeled": decision_row["costs_modeled"],
            "in_sample": decision_row["in_sample"],
        },
    }


def _cmd_events(args: argparse.Namespace, *, config_path: Path | None = None) -> dict[str, Any]:
    asof_date = _validate_iso_date(args.asof, "--asof")
    backfill_from_raw = getattr(args, "backfill_from", None)
    backfill_from = _validate_iso_date(backfill_from_raw, "--backfill-from") if backfill_from_raw else None
    if backfill_from is not None and backfill_from > asof_date:
        raise QuantArgsError(f"--backfill-from ({backfill_from}) não pode ser posterior a --asof ({asof_date}).")

    flag_open = bool(getattr(args, "open", False))
    flag_close = bool(getattr(args, "close", False))
    if not flag_open and not flag_close:
        flag_open = True
        flag_close = True

    dry_run = bool(getattr(args, "dry_run", False))
    universe = load_universe_config(config_path)

    with QuantWriter.open(args.db, verify_schema=True) as writer:
        layer_a_cal = load_layer_a_calendar(writer.conn)
        _validate_asof_spx_calendar(asof_date, layer_a_cal)

        prereg_report = verify_preregistration_integrity(writer.conn, regime_version=REGIME_VERSION)
        if not prereg_report.ok or prereg_report.expected_sha256 is None:
            ks_written = _trip_ks5_on_prereg_failure(
                writer,
                asof_date=asof_date,
                prereg_report=prereg_report,
                dry_run=dry_run,
            )
            return {
                "asof": asof_date,
                "exit_code": int(ExitCode.PREREG_MISMATCH),
                "preregistration_sha256": prereg_report.expected_sha256,
                "rows_written": ks_written,
                "rows_skipped_idempotent": 0,
                "warnings": [],
                "errors": [
                    {
                        "code": "PREREG_MISMATCH",
                        "detail": prereg_report.reason or "Integridade de pré-registro violada (KS5_PREREG).",
                    }
                ],
                "result": {
                    "ks5_tripped": prereg_report.expected_sha256 is not None,
                    "expected_sha256": prereg_report.expected_sha256,
                    "computed_sha256": prereg_report.computed_sha256,
                },
            }

        rows_written: dict[str, int] = {}
        skipped_total = 0
        opened_out: dict[str, Any] | None = None
        closed_out: dict[str, Any] | None = None
        ts_utc = utc_now_iso()

        if flag_open:
            opened_out = open_events_for_transitions(
                writer,
                asof_date=asof_date,
                regime_version=REGIME_VERSION,
                signal_version=prereg_report.signal_version or SIGNAL_VERSION,
                preregistration_sha256=str(prereg_report.expected_sha256),
                backfill_from=backfill_from,
                history_scope="VALIDATED",
                computed_at_utc=ts_utc,
                dry_run=dry_run,
            )
            if opened_out["rows_written"] > 0:
                rows_written["quant_event"] = int(opened_out["rows_written"])
            skipped_total += int(opened_out["rows_skipped_idempotent"])

        if flag_close:
            bundle = _load_stitched_bundle(writer.conn, universe, asof_date)
            stitched = bundle["stitched_prices"]
            calendar = bundle["calendar"]
            eligible_tickers = _resolve_eligible_tickers(
                writer.conn, asof_date, stitched, universe.all_tickers, calendar
            )
            asset_rets = compute_simple_returns(stitched)
            basket_bundle = compute_basket_returns(
                stitched, universe.basket_members, eligible_tickers=eligible_tickers
            )
            cew_rets = compute_central_ew_returns(basket_bundle.returns, universe.central_baskets)
            rsp_rets = (
                asset_rets["RSP"]
                if "RSP" in asset_rets.columns
                else cew_rets.mul(float("nan"))
            )

            # Calcula ret63 apenas nas datas necessárias para eventos E3 pendentes (performance O(k))
            pending_e3 = writer.conn.execute(
                """
                SELECT e.open_date, e.horizon_h
                FROM quant_event e
                LEFT JOIN quant_event_outcome o ON o.event_id = e.event_id
                WHERE e.regime_version = ?
                  AND e.event_type = 'E3_ROTACAO'
                  AND e.open_date <= ?
                  AND o.event_id IS NULL
                """,
                (REGIME_VERSION, asof_date),
            ).fetchall()
            cal_pos = {d: i for i, d in enumerate(calendar)}
            e3_dates_needed: set[str] = set()
            for r_e3 in pending_e3:
                od = str(r_e3["open_date"])
                h = int(r_e3["horizon_h"])
                if od in cal_pos and (cal_pos[od] + h) < len(calendar):
                    e3_dates_needed.add(od)
                    e3_dates_needed.add(calendar[cal_pos[od] + h])

            if e3_dates_needed:
                ordered_e3_dates = [d for d in calendar if d in e3_dates_needed]
                _, ret63_df = compute_daily_state_series(
                    prices_df=stitched,
                    asset_returns_df=asset_rets,
                    basket_returns_df=basket_bundle.returns,
                    basket_members=universe.basket_members,
                    all_baskets=universe.all_baskets,
                    central_baskets=universe.central_baskets,
                    eligible_tickers=eligible_tickers,
                    target_dates=ordered_e3_dates,
                )
            else:
                ret63_df = basket_bundle.returns.iloc[0:0]

            closed_out = close_due_events(
                writer,
                asof_date=asof_date,
                calendar=calendar,
                cew_returns=cew_rets,
                rsp_returns=rsp_rets,
                ret63_df=ret63_df,
                frozen_params=prereg_report.params,
                regime_version=REGIME_VERSION,
                computed_at_utc=ts_utc,
                dry_run=dry_run,
            )
            if closed_out["rows_written"] > 0:
                rows_written["quant_event_outcome"] = int(closed_out["rows_written"])
            skipped_total += int(closed_out["rows_skipped_idempotent"])

    return {
        "asof": asof_date,
        "exit_code": int(ExitCode.OK),
        "preregistration_sha256": prereg_report.expected_sha256,
        "rows_written": rows_written,
        "rows_skipped_idempotent": skipped_total,
        "warnings": [],
        "result": {
            "open_enabled": flag_open,
            "close_enabled": flag_close,
            "opened": opened_out,
            "closed": closed_out,
        },
    }


def _cmd_validate(args: argparse.Namespace, *, config_path: Path | None = None) -> dict[str, Any]:
    asof_date = _validate_iso_date(args.asof, "--asof")
    dry_run = bool(getattr(args, "dry_run", False))
    universe = load_universe_config(config_path)

    with QuantWriter.open(args.db, verify_schema=True) as writer:
        layer_a_cal = load_layer_a_calendar(writer.conn)
        _validate_asof_spx_calendar(asof_date, layer_a_cal)

        prereg_report = verify_preregistration_integrity(writer.conn, regime_version=REGIME_VERSION)
        if not prereg_report.ok or prereg_report.expected_sha256 is None:
            ks_written = _trip_ks5_on_prereg_failure(
                writer,
                asof_date=asof_date,
                prereg_report=prereg_report,
                dry_run=dry_run,
            )
            return {
                "asof": asof_date,
                "exit_code": int(ExitCode.PREREG_MISMATCH),
                "preregistration_sha256": prereg_report.expected_sha256,
                "rows_written": ks_written,
                "rows_skipped_idempotent": 0,
                "warnings": [],
                "errors": [
                    {
                        "code": "PREREG_MISMATCH",
                        "detail": prereg_report.reason or "Integridade de pré-registro violada (KS5_PREREG).",
                    }
                ],
                "result": {
                    "ks5_tripped": prereg_report.expected_sha256 is not None,
                    "expected_sha256": prereg_report.expected_sha256,
                    "computed_sha256": prereg_report.computed_sha256,
                },
            }

        bundle = _load_stitched_bundle(writer.conn, universe, asof_date)
        stitched = bundle["stitched_prices"]
        calendar = bundle["calendar"]
        validated_start = bundle["validated_start"]
        eligible_tickers = _resolve_eligible_tickers(
            writer.conn, asof_date, stitched, universe.all_tickers, calendar
        )
        basket_bundle = compute_basket_returns(
            stitched, universe.basket_members, eligible_tickers=eligible_tickers
        )
        cew_rets = compute_central_ew_returns(basket_bundle.returns, universe.central_baskets)
        if validated_start is not None:
            cew_val = cew_rets.loc[[d for d in cew_rets.index if str(d) >= validated_start and str(d) <= asof_date]]
            cew_series = cew_val if int(cew_val.notna().sum()) >= 1 else cew_rets
        else:
            cew_series = cew_rets

        # VOL_C e CORR_C lidos de quant_regime_daily (VALIDATED preferencial; fallback DESCRIPTIVE)
        reg_state_rows = writer.conn.execute(
            """
            SELECT state_json
            FROM quant_regime_daily
            WHERE regime_version = ? AND history_scope = 'VALIDATED' AND asof_date <= ?
            ORDER BY asof_date ASC
            """,
            (REGIME_VERSION, asof_date),
        ).fetchall()
        if not reg_state_rows:
            reg_state_rows = writer.conn.execute(
                """
                SELECT state_json
                FROM quant_regime_daily
                WHERE regime_version = ? AND history_scope = 'DESCRIPTIVE' AND asof_date <= ?
                ORDER BY asof_date ASC
                """,
                (REGIME_VERSION, asof_date),
            ).fetchall()

        vol_c_vals: list[float] = []
        corr_c_vals: list[float] = []
        for r in reg_state_rows:
            st = json.loads(str(r["state_json"])) if r["state_json"] else {}
            if st.get("VOL_C") is not None:
                vol_c_vals.append(float(st["VOL_C"]))
            if st.get("CORR_C") is not None:
                corr_c_vals.append(float(st["CORR_C"]))

        neff_rows, neff_summary = build_neff_daily_rows(
            asof_date=asof_date,
            series_map={
                "CENTRAL_EW_RET": cew_series.to_numpy(dtype=float),
                "VOL_C": vol_c_vals,
                "CORR_C": corr_c_vals,
            },
            regime_version=REGIME_VERSION,
        )

        val_out = compute_validation_summary(
            writer.conn,
            asof_date=asof_date,
            frozen_params=prereg_report.params,
            preregistration_sha256=str(prereg_report.expected_sha256),
            regime_version=REGIME_VERSION,
        )

        w_neff, s_neff = writer.insert_rows_idempotent(
            "quant_neff_daily",
            neff_rows,
            pk_cols=["asof_date", "regime_version", "series_code"],
            dry_run=dry_run,
            check_sha256=True,
        )
        w_val, s_val = writer.insert_rows_idempotent(
            "quant_validation_summary",
            val_out["rows"],
            pk_cols=["asof_date", "regime_version", "event_type"],
            dry_run=dry_run,
            check_sha256=True,
        )

    rows_written: dict[str, int] = {}
    if w_neff > 0:
        rows_written["quant_neff_daily"] = w_neff
    if w_val > 0:
        rows_written["quant_validation_summary"] = w_val

    assessment = val_out["assessment"]
    return {
        "asof": asof_date,
        "exit_code": int(ExitCode.OK),
        "preregistration_sha256": prereg_report.expected_sha256,
        "rows_written": rows_written,
        "rows_skipped_idempotent": s_neff + s_val,
        "warnings": [],
        "result": {
            "reliability_status": assessment.reliability_status,
            "n_pregoes_oos": assessment.n_pregoes_oos,
            "n_trimestres_oos": assessment.n_trimestres_oos,
            "complete_oos_quarters": list(assessment.complete_oos_quarters),
            "criteria": assessment.criteria,
            "neff_daily": neff_summary,
            "events_summary": val_out["per_type"],
        },
    }


def _cmd_snapshot(args: argparse.Namespace, *, config_path: Path | None = None) -> dict[str, Any]:
    asof_date = _validate_iso_date(args.asof, "--asof")
    dry_run = bool(getattr(args, "dry_run", False))
    universe = load_universe_config(config_path)

    with QuantWriter.open(args.db, verify_schema=True) as writer:
        layer_a_cal = load_layer_a_calendar(writer.conn)
        _validate_asof_spx_calendar(asof_date, layer_a_cal)

        prereg_report = verify_preregistration_integrity(writer.conn, regime_version=REGIME_VERSION)
        if not prereg_report.ok:
            ks_written = _trip_ks5_on_prereg_failure(
                writer,
                asof_date=asof_date,
                prereg_report=prereg_report,
                dry_run=dry_run,
            )
            return {
                "asof": asof_date,
                "exit_code": int(ExitCode.PREREG_MISMATCH),
                "preregistration_sha256": prereg_report.expected_sha256,
                "rows_written": ks_written,
                "rows_skipped_idempotent": 0,
                "warnings": [],
                "errors": [
                    {
                        "code": "PREREG_MISMATCH",
                        "detail": prereg_report.reason or "Integridade de pré-registro violada (KS5_PREREG).",
                    }
                ],
                "result": {
                    "ks5_tripped": prereg_report.expected_sha256 is not None,
                    "expected_sha256": prereg_report.expected_sha256,
                    "computed_sha256": prereg_report.computed_sha256,
                },
            }

        payload_rows = build_all_viz_payload_rows(
            writer.conn,
            asof_date=asof_date,
            universe=universe,
            frozen_params=prereg_report.params,
            preregistration_sha256=prereg_report.expected_sha256,
            regime_version=REGIME_VERSION,
        )
        written, skipped = writer.upsert_viz_payloads(payload_rows, dry_run=dry_run)

    rows_written = {"quant_viz_payload": written} if written > 0 else {}
    sizes = {
        r["viz_id"]: {
            "asof_date": r["asof_date"],
            "size_bytes": int(r["size_bytes"]),
            "source_sha256": r["source_sha256"],
        }
        for r in payload_rows
    }
    total_bytes = sum(int(r["size_bytes"]) for r in payload_rows)
    return {
        "asof": asof_date,
        "exit_code": int(ExitCode.OK),
        "preregistration_sha256": prereg_report.expected_sha256,
        "rows_written": rows_written,
        "rows_skipped_idempotent": skipped,
        "warnings": [],
        "result": {
            "payloads": sizes,
            "total_size_bytes": total_bytes,
            "n_payloads": len(payload_rows),
        },
    }


def _cmd_deploy(args: argparse.Namespace) -> dict[str, Any]:
    tag = getattr(args, "tag", None)
    deploy_date = _validate_iso_date(getattr(args, "date", None), "--date")
    dry_run = bool(getattr(args, "dry_run", False))
    git_commit = getattr(args, "git_commit", None)
    notes = getattr(args, "notes", None)

    with QuantWriter.open(args.db, verify_schema=True) as writer:
        dep_out = register_deploy(
            writer,
            tag=str(tag or ""),
            deploy_date=deploy_date,
            regime_version=REGIME_VERSION,
            git_commit=git_commit,
            notes=notes,
            dry_run=dry_run,
        )

    return {
        "asof": dep_out["deploy_date"],
        "exit_code": int(ExitCode.OK),
        "preregistration_sha256": dep_out["preregistration_sha256"],
        "rows_written": dep_out["rows_written"],
        "rows_skipped_idempotent": dep_out["rows_skipped_idempotent"],
        "warnings": [],
        "result": {
            "entry_type": dep_out["entry_type"],
            "tag": dep_out["tag"],
            "deploy_date": dep_out["deploy_date"],
            "regime_version": dep_out["regime_version"],
            "signal_version": dep_out["signal_version"],
            "frozen_asof": dep_out["frozen_asof"],
            "preregistration_sha256": dep_out["preregistration_sha256"],
        },
    }


_NON_FATAL_STEP_CODES: frozenset[int] = frozenset(
    {int(ExitCode.OK), int(ExitCode.INCOMPLETO), int(ExitCode.KILLSWITCH)}
)


def _cmd_run_daily(args: argparse.Namespace, *, config_path: Path | None = None) -> dict[str, Any]:
    """Orquestra verify -> factors -> metrics -> regime -> killswitch -> ceiling -> events -> validate -> snapshot."""
    asof_date = _validate_iso_date(args.asof, "--asof")
    dry_run = bool(getattr(args, "dry_run", False))
    skip_verify = bool(getattr(args, "skip_verify", False))
    allow_missing_layer_b = bool(getattr(args, "allow_missing_layer_b", False))
    anchor_date = getattr(args, "anchor", None) or "2026-12-19"
    golden_dir = getattr(args, "golden_dir", None)
    migrations_dir = getattr(args, "migrations_dir", None)
    scope_arg = str(getattr(args, "scope", None) or "validated").strip().lower()

    def _step_ns(**overrides: Any) -> argparse.Namespace:
        base: dict[str, Any] = {
            "db": args.db,
            "asof": asof_date,
            "dry_run": dry_run,
            "run_id": getattr(args, "run_id", None),
            "scope": scope_arg,
            "basket": None,
            "backfill_from": None,
            "rearm": None,
            "reason": None,
            "anchor": anchor_date,
            "golden_dir": golden_dir,
            "migrations_dir": migrations_dir,
            "open": True,
            "close": True,
        }
        base.update(overrides)
        return argparse.Namespace(**base)

    def _run_ceiling_preflight() -> dict[str, Any]:
        if not allow_missing_layer_b:
            ro_conn = open_ro_connection(args.db)
            try:
                layer_b = load_layer_b_snapshot(ro_conn, asof_date)
            finally:
                ro_conn.close()
            if layer_b.b_data_ref is None:
                raise QuantArgsError(
                    f"Snapshot Camada B ausente até {asof_date}; rode evaluate-mvp2 --data-ref {asof_date} primeiro",
                    error_code="LAYER_B_SNAPSHOT_MISSING",
                )
        return _cmd_ceiling(_step_ns())

    pipeline: list[tuple[str, Callable[[], dict[str, Any]]]] = []
    if not skip_verify:
        pipeline.append(("verify", lambda: _cmd_verify(_step_ns(asof=anchor_date))))
    pipeline.extend(
        [
            ("factors", lambda: _cmd_factors(_step_ns(), config_path=config_path)),
            ("metrics", lambda: _cmd_metrics(_step_ns(), config_path=config_path)),
            ("regime", lambda: _cmd_regime(_step_ns(), config_path=config_path)),
            ("killswitch", lambda: _cmd_killswitch(_step_ns(), config_path=config_path)),
            ("ceiling", _run_ceiling_preflight),
            ("events", lambda: _cmd_events(_step_ns(), config_path=config_path)),
            ("validate", lambda: _cmd_validate(_step_ns(), config_path=config_path)),
            ("snapshot", lambda: _cmd_snapshot(_step_ns(), config_path=config_path)),
        ]
    )

    step_reports: list[dict[str, Any]] = []
    collected_codes: list[int] = [int(ExitCode.OK)]
    agg_written: dict[str, int] = {}
    agg_skipped = 0
    agg_warnings: list[dict[str, Any]] = []
    agg_errors: list[dict[str, Any]] = []
    prereg_sha: str | None = None
    stopped_at: str | None = None

    for step_name, fn in pipeline:
        t_step = time.perf_counter()
        try:
            out = fn()
            s_code = int(out["exit_code"])
            s_written = dict(out.get("rows_written") or {})
            s_skipped = int(out.get("rows_skipped_idempotent") or 0)
            s_warns = list(out.get("warnings") or [])
            s_errs = list(out.get("errors") or [])
            if out.get("preregistration_sha256"):
                prereg_sha = str(out["preregistration_sha256"])
        except QuantError as exc:
            s_code = int(exc.exit_code)
            s_written = {}
            s_skipped = 0
            s_warns = []
            s_errs = [{"code": exc.error_code, "detail": f"[{step_name}] {exc}"}]
        except Exception as exc:
            s_code = int(ExitCode.UNEXPECTED)
            s_written = {}
            s_skipped = 0
            s_warns = []
            s_errs = [{"code": type(exc).__name__, "detail": f"[{step_name}] {exc}"}]

        s_ms = int((time.perf_counter() - t_step) * 1000)
        collected_codes.append(s_code)
        for tbl, cnt in s_written.items():
            agg_written[tbl] = agg_written.get(tbl, 0) + int(cnt)
        agg_skipped += s_skipped
        for w in s_warns:
            agg_warnings.append({"step": step_name, **dict(w)})
        for e in s_errs:
            agg_errors.append({"step": step_name, **dict(e)})

        step_reports.append(
            {
                "step": step_name,
                "exit_code": s_code,
                "status": status_from_exit_code(s_code),
                "rows_written": s_written,
                "rows_skipped_idempotent": s_skipped,
                "elapsed_ms": s_ms,
            }
        )

        # Fail-fast em qualquer erro severo (mantém execução em OK=0, INCOMPLETO=3, KILLSWITCH=6)
        if s_code not in _NON_FATAL_STEP_CODES:
            stopped_at = step_name
            break

    final_code = resolve_exit_code(collected_codes)
    return {
        "asof": asof_date,
        "exit_code": final_code,
        "preregistration_sha256": prereg_sha,
        "rows_written": agg_written,
        "rows_skipped_idempotent": agg_skipped,
        "warnings": agg_warnings,
        "errors": agg_errors,
        "result": {
            "pipeline_order": [s[0] for s in pipeline],
            "steps_executed": len(step_reports),
            "stopped_at_step": stopped_at,
            "final_exit_code": final_code,
            "steps": step_reports,
        },
    }


def register_quant_subparsers(parent_subparsers: Any) -> None:
    """Registra o comando ``quant`` e todos os subcomandos (Blocos 4A, 4B e 4C) no parser principal."""
    p_quant = parent_subparsers.add_parser(
        "quant",
        help=(
            "Camada Quantitativa (Blocos 4A/4B/4C: collect, coverage, factors, metrics, preregister, "
            "regime, killswitch, ceiling, events, validate, snapshot, deploy, run-daily, verify, status)."
        ),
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

    p_pre = q_sub.add_parser(
        "preregister",
        help="Gera (opcional com --generate --asof) e registra pré-registro canônico (SHA256 + limiares congelados).",
    )
    _add_common(p_pre)
    p_pre.add_argument("--file", type=Path, required=True, help="Caminho do arquivo JSON de pré-registro (ex.: config/prereg_v1.json).")
    p_pre.add_argument("--tag", type=str, required=True, help="Tag imutável do pré-registro (ex.: prereg-v1).")
    p_pre.add_argument(
        "--generate",
        action="store_true",
        help="Gera o arquivo --file deterministicamente a partir do histórico DESCRIPTIVE até --asof antes de registrar.",
    )
    p_pre.add_argument("--supersedes", type=str, default=None, help="SHA256 da versão anterior (se aplicável).")
    p_pre.add_argument("--notes", type=str, default=None, help="Observações adicionais do registro.")

    p_reg = q_sub.add_parser(
        "regime",
        help="Classifica regime diário e executa histerese (2,5,5) em quant_regime_daily.",
    )
    _add_common(p_reg)
    p_reg.add_argument(
        "--backfill-from",
        dest="backfill_from",
        type=str,
        default=None,
        help="Data inicial (YYYY-MM-DD) para retro-cálculo sequencial até --asof.",
    )
    p_reg.add_argument(
        "--scope",
        type=str,
        default="validated",
        help="Escopo do histórico de regimes: descriptive|validated|both.",
    )

    p_ks = q_sub.add_parser(
        "killswitch",
        help="Avalia gatilhos KS1–KS6 em --asof ou executa rearme manual (--rearm --reason).",
    )
    _add_common(p_ks)
    p_ks.add_argument("--rearm", type=str, default=None, help="Gatilho KS a rearmar manualmente (ex.: KS1_INGESTAO).")
    p_ks.add_argument("--reason", type=str, default=None, help="Justificativa obrigatória para --rearm.")
    p_ks.add_argument("--golden-dir", type=Path, default=None, help="Diretório opcional de golden files para checagem KS2.")
    p_ks.add_argument("--anchor", type=str, default="2026-12-19", help="Data âncora da Camada B (YYYY-MM-DD).")

    p_ceil = q_sub.add_parser(
        "ceiling",
        help="Calcula teto operacional qualitativo (Camada 3) e grava quant_decision_daily.",
    )
    _add_common(p_ceil)

    p_ev = q_sub.add_parser(
        "events",
        help="Abre/fecha eventos E1–E5 em trocas confirmadas de regime (com seleção greedy e SUPERSEDE).",
    )
    _add_common(p_ev)
    p_ev.add_argument("--open", action="store_true", help="Abre novos eventos nas trocas confirmadas de regime.")
    p_ev.add_argument("--close", action="store_true", help="Fecha eventos vencidos no h-ésimo pregão real do SPX.")
    p_ev.add_argument(
        "--backfill-from",
        dest="backfill_from",
        type=str,
        default=None,
        help="Data inicial (YYYY-MM-DD) para abrir histórico de eventos in_sample=1 até --asof.",
    )

    p_val = q_sub.add_parser(
        "validate",
        help="Calcula n_eff (Bartlett), IC Wilson 95% (OOS) e critérios de confiabilidade em quant_validation_summary.",
    )
    _add_common(p_val)

    p_snap = q_sub.add_parser(
        "snapshot",
        help="Pré-computa os 4 payloads JSON (V1–V4, <=256 KB cada) via UPSERT em quant_viz_payload.",
    )
    _add_common(p_snap)

    p_dep = q_sub.add_parser(
        "deploy",
        help="Registra marco DEPLOY em preregistration_log (início da janela prospectiva in_sample=0).",
    )
    _add_common(p_dep)
    p_dep.add_argument("--tag", type=str, required=True, help="Tag imutável do deploy (ex.: quant-v1).")
    p_dep.add_argument("--date", type=str, required=True, help="Data do deploy (YYYY-MM-DD).")
    p_dep.add_argument("--git-commit", dest="git_commit", type=str, default=None, help="SHA de commit Git opcional.")
    p_dep.add_argument("--notes", type=str, default=None, help="Observações do registro de deploy.")

    p_daily = q_sub.add_parser(
        "run-daily",
        help="Orquestra verify -> factors -> metrics -> regime -> killswitch -> ceiling -> events -> validate -> snapshot.",
    )
    _add_common(p_daily)
    p_daily.add_argument("--scope", type=str, default="validated", help="Escopo diário (padrão: validated).")
    p_daily.add_argument("--anchor", type=str, default="2026-12-19", help="Data âncora para verify (YYYY-MM-DD).")
    p_daily.add_argument("--golden-dir", type=Path, default=None, help="Diretório dos golden files.")
    p_daily.add_argument("--migrations-dir", type=Path, default=None, help="Diretório das migrações SQL.")
    p_daily.add_argument(
        "--skip-verify",
        dest="skip_verify",
        action="store_true",
        help="Pula etapa verify (uso restrito a fixtures sintéticas sem golden files).",
    )
    p_daily.add_argument(
        "--allow-missing-layer-b",
        dest="allow_missing_layer_b",
        action="store_true",
        help="Permite executar ceiling sem snapshot da Camada B com data_ref <= --asof (emergência/testes sintéticos).",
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
    is_write_cmd = cmd in (
        "collect",
        "coverage",
        "factors",
        "metrics",
        "preregister",
        "regime",
        "killswitch",
        "ceiling",
        "events",
        "validate",
        "snapshot",
        "deploy",
        "run-daily",
    )
    dry_run = bool(getattr(args, "dry_run", False))

    exit_code = int(ExitCode.OK)
    rows_written: dict[str, int] = {}
    rows_skipped = 0
    warnings: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    result: Any = {}
    resolved_asof: str | None = asof_hint
    prereg_sha: str | None = None

    try:
        if cmd == "collect":
            out = _cmd_collect(args, downloader=downloader, config_path=config_path)
        elif cmd == "coverage":
            out = _cmd_coverage(args, config_path=config_path)
        elif cmd == "factors":
            out = _cmd_factors(args, config_path=config_path)
        elif cmd == "metrics":
            out = _cmd_metrics(args, config_path=config_path)
        elif cmd == "preregister":
            out = _cmd_preregister(args, config_path=config_path)
        elif cmd == "regime":
            out = _cmd_regime(args, config_path=config_path)
        elif cmd == "killswitch":
            out = _cmd_killswitch(args, config_path=config_path)
        elif cmd == "ceiling":
            out = _cmd_ceiling(args)
        elif cmd == "events":
            out = _cmd_events(args, config_path=config_path)
        elif cmd == "validate":
            out = _cmd_validate(args, config_path=config_path)
        elif cmd == "snapshot":
            out = _cmd_snapshot(args, config_path=config_path)
        elif cmd == "deploy":
            out = _cmd_deploy(args)
        elif cmd == "run-daily":
            out = _cmd_run_daily(args, config_path=config_path)
        elif cmd == "verify":
            out = _cmd_verify(args)
        elif cmd == "status":
            out = _cmd_status(args)
        else:
            raise QuantArgsError(f"Subcomando quant desconhecido: {cmd!r}")

        resolved_asof = out.get("asof", resolved_asof)
        exit_code = int(out["exit_code"])
        rows_written = dict(out.get("rows_written") or {})
        rows_skipped = int(out.get("rows_skipped_idempotent") or 0)
        warnings = list(out.get("warnings") or [])
        errors = list(out.get("errors") or [])
        result = out.get("result") or {}
        prereg_sha = out.get("preregistration_sha256")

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
        preregistration_sha256=prereg_sha,
    )
    return exit_code, envelope


def dispatch_quant_command(args: argparse.Namespace) -> int:
    """Executa o subcomando quant, imprime exatamente um JSON em stdout e retorna exit_code."""
    exit_code, envelope = run_quant_command(args)
    print(json.dumps(envelope, indent=2, ensure_ascii=False, default=str))
    return exit_code
