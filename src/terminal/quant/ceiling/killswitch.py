"""Avaliação determinística e governança append-only do Kill-Switch KS1–KS6 (§3.5 SPEC_QUANT.md).

- Qualquer gatilho ativo (``last_action == 'TRIP'`` em ``v_quant_ks_state``) impõe
  ``ceiling_killswitch = 'SUSPENSA'`` e ``mode = 'SOMENTE_DIAGNOSTICO'``.
- Rearme é exclusivamente manual via ``--rearm <TRIGGER> --reason <TEXT>``, exigindo
  condição objetiva falsa por ``>= KS_REARM_CLEAN_DAYS`` (10) pregões consecutivos.
- ``KS4_FALSOS_ALARMES`` bloqueia rearme direto sem nova ``regime_version`` ou ``PROMOTE``.
"""

from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import pandas as pd

from terminal.quant.contracts import (
    C_MIN_CENTRAL,
    KS1_MISSING_ASSET_RATIO,
    KS3_DRIFT_CONSECUTIVE_DAYS,
    KS4_FALSE_ALARM_WINDOW,
    KS6_INVALID_CENTRAL_CONSECUTIVE_DAYS,
    KS_REARM_CLEAN_DAYS,
    KS_TRIGGERS,
    REGIME_VERSION,
    QuantArgsError,
    canonical_json,
    utc_now_iso,
)
from terminal.quant.io.adapters_ro import (
    UniverseSpec,
    check_pit_integrity_for_ks2,
    has_ks4_rearm_authorization,
    load_active_ks_triggers,
    load_closed_alarm_events,
    load_descriptive_calendar,
    load_ks_state,
    load_layer_a_calendar,
    load_latest_ks_trip,
    load_regime_rows_up_to,
)
from terminal.quant.io.writer import QuantWriter
from terminal.quant.stats.universe import min_valid_assets_floor
from terminal.quant.versioning import PreregIntegrityReport, verify_preregistration_integrity


@dataclass(frozen=True)
class TriggerEvaluation:
    """Resultado determinístico da avaliação de um gatilho KS em ``asof_date``."""

    trigger_code: str
    condition_true: bool
    reason: str
    detail: dict[str, Any]


def _eval_ks1_on_date(
    conn: sqlite3.Connection,
    *,
    target_date: str,
    prices_df: pd.DataFrame,
    universe: UniverseSpec,
    eligible_tickers: set[str] | frozenset[str] | None,
) -> TriggerEvaluation:
    """KS1_INGESTAO: benchmark sem close, >=20% dos 40 ativos sem close (>=8), ou exit 7 no run_log."""
    missing_benchmarks: list[str] = []
    has_date = target_date in prices_df.index

    for bm in ("SPX", "NDX", "RSP"):
        if not has_date or bm not in prices_df.columns:
            missing_benchmarks.append(bm)
        else:
            v = prices_df.loc[target_date, bm]
            if pd.isna(v) or float(v) <= 0.0:
                missing_benchmarks.append(bm)

    # CTRL_SEMIS_EX_CESTA: verifica cobertura dos componentes elegíveis na data
    ctrl_members = list(universe.basket_members.get("CTRL_SEMIS_EX_CESTA", []))
    ctrl_elig = [
        m for m in ctrl_members if eligible_tickers is None or m in eligible_tickers
    ]
    if not ctrl_elig:
        missing_benchmarks.append("CTRL_SEMIS_EX_CESTA")
    else:
        ctrl_valid = 0
        if has_date:
            for m in ctrl_elig:
                if m in prices_df.columns:
                    v = prices_df.loc[target_date, m]
                    if pd.notna(v) and float(v) > 0.0:
                        ctrl_valid += 1
        if ctrl_valid < min_valid_assets_floor(len(ctrl_elig)):
            missing_benchmarks.append("CTRL_SEMIS_EX_CESTA")

    missing_assets: list[str] = []
    for asset in universe.asset_tickers:
        if not has_date or asset not in prices_df.columns:
            missing_assets.append(asset)
        else:
            v = prices_df.loc[target_date, asset]
            if pd.isna(v) or float(v) <= 0.0:
                missing_assets.append(asset)

    n_assets_total = len(universe.asset_tickers)
    missing_limit = math.ceil(KS1_MISSING_ASSET_RATIO * n_assets_total) if n_assets_total > 0 else 1
    assets_breach = len(missing_assets) >= missing_limit

    # Exit 7 em quant_run_log na data
    run_exit7 = conn.execute(
        """
        SELECT run_id, command
        FROM quant_run_log
        WHERE asof_date = ? AND exit_code = 7
        ORDER BY started_at_utc DESC
        LIMIT 3
        """,
        (target_date,),
    ).fetchall()
    exit7_runs = [f"{r['command']}:{r['run_id']}" for r in run_exit7]

    tripped = bool(missing_benchmarks) or assets_breach or bool(exit7_runs)
    reasons: list[str] = []
    if missing_benchmarks:
        reasons.append(f"benchmarks_sem_close={missing_benchmarks}")
    if assets_breach:
        reasons.append(f"ativos_sem_close={len(missing_assets)}/{n_assets_total}>={missing_limit}")
    if exit7_runs:
        reasons.append(f"exit7_run_log={exit7_runs}")

    return TriggerEvaluation(
        trigger_code="KS1_INGESTAO",
        condition_true=tripped,
        reason="; ".join(reasons) if reasons else "OK",
        detail={
            "target_date": target_date,
            "missing_benchmarks": missing_benchmarks,
            "missing_assets_count": len(missing_assets),
            "missing_assets_limit": missing_limit,
            "missing_assets_sample": missing_assets[:10],
            "exit7_runs": exit7_runs,
        },
    )


def _eval_ks2_on_date(
    conn: sqlite3.Connection,
    *,
    target_date: str,
    golden_dir: Path | str | None = None,
    anchor_date: str = "2026-12-19",
) -> TriggerEvaluation:
    """KS2_PIT: violação PIT, falha dos guardas (a)–(c) ou do authorizer."""
    rep = check_pit_integrity_for_ks2(
        conn,
        target_date,
        golden_dir=golden_dir,
        anchor_date=anchor_date,
    )
    tripped = not rep["ok"]
    return TriggerEvaluation(
        trigger_code="KS2_PIT",
        condition_true=tripped,
        reason="; ".join(rep["violations"]) if tripped else "OK",
        detail={
            "target_date": target_date,
            "violations": rep["violations"],
        },
    )


@dataclass(frozen=True)
class _KS3StateWindow:
    """Janela de 2 pregões estritamente adjacentes (ou detalhe de lacuna SPX) para KS3_DRIFT."""

    states: list[tuple[str, dict[str, float | None]]]
    gap_info: dict[str, Any] | None = None


def _resolve_spx_expected_window(
    conn: sqlite3.Connection,
    *,
    target_date: str,
    calendar: Sequence[str] | None,
) -> list[str] | None:
    """Retorna os ``KS3_DRIFT_CONSECUTIVE_DAYS`` pregões SPX estritamente adjacentes terminando em ``target_date``."""
    if calendar is not None:
        cal_up_to = [str(d) for d in calendar if str(d) <= target_date]
    else:
        desc_cal, _ = load_descriptive_calendar(conn, end_date=target_date)
        cal_up_to = list(desc_cal) if desc_cal else [d for d in load_layer_a_calendar(conn) if d <= target_date]

    if len(cal_up_to) >= KS3_DRIFT_CONSECUTIVE_DAYS and cal_up_to[-1] == target_date:
        return cal_up_to[-KS3_DRIFT_CONSECUTIVE_DAYS:]
    return None


def _has_layer_a_spx_date(conn: sqlite3.Connection, trade_date: str) -> bool:
    row = conn.execute(
        """
        SELECT 1
        FROM precos_diarios
        WHERE ticker = 'SPX'
          AND data_pregao = ?
          AND close_bruto IS NOT NULL
          AND close_bruto > 0
        LIMIT 1
        """,
        (trade_date,),
    ).fetchone()
    return row is not None


def _extract_state_vars_map_for_date(
    conn: sqlite3.Connection,
    *,
    target_date: str,
    regime_version: str,
    state_df: pd.DataFrame | None,
    calendar: Sequence[str] | None = None,
) -> _KS3StateWindow:
    """Retorna os últimos 2 pregões estritamente adjacentes no calendário SPX até ``target_date``.

    Se houver lacuna no histórico persistido em ``quant_regime_daily`` (ex.: ``D-2`` e ``D`` sem ``D-1``),
    retorna ``gap_info`` preenchido em vez de calcular drift silenciosamente sobre datas não adjacentes.
    """
    expected_dates = _resolve_spx_expected_window(conn, target_date=target_date, calendar=calendar)

    # Tenta primeiro quant_regime_daily (VALIDATED, depois DESCRIPTIVE) para respeitar registros persistidos
    for scope in ("VALIDATED", "DESCRIPTIVE"):
        rows = load_regime_rows_up_to(
            conn,
            asof_date=target_date,
            regime_version=regime_version,
            history_scope=scope,
            limit=KS3_DRIFT_CONSECUTIVE_DAYS,
        )
        if not rows or str(rows[-1]["asof_date"]) != target_date:
            continue

        if expected_dates is None:
            return _KS3StateWindow(states=[], gap_info=None)

        found_dates = [str(r["asof_date"]) for r in rows[-KS3_DRIFT_CONSECUTIVE_DAYS:]]
        if len(found_dates) >= KS3_DRIFT_CONSECUTIVE_DAYS:
            if found_dates != expected_dates:
                return _KS3StateWindow(
                    states=[],
                    gap_info={
                        "source": "quant_regime_daily",
                        "history_scope": scope,
                        "expected_dates": expected_dates,
                        "found_dates": found_dates,
                        "missing_prev_date": expected_dates[0],
                    },
                )
            out: list[tuple[str, dict[str, float | None]]] = []
            for r in rows[-KS3_DRIFT_CONSECUTIVE_DAYS:]:
                st = json.loads(str(r["state_json"]))
                out.append((str(r["asof_date"]), st))
            return _KS3StateWindow(states=out, gap_info=None)

        # len(rows) == 1 com asof_date == target_date:
        # Se o pregão imediatamente anterior pertence ao escopo, falta linha -> lacuna!
        prev_expected = expected_dates[0]
        if scope == "DESCRIPTIVE" or _has_layer_a_spx_date(conn, prev_expected):
            return _KS3StateWindow(
                states=[],
                gap_info={
                    "source": "quant_regime_daily",
                    "history_scope": scope,
                    "expected_dates": expected_dates,
                    "found_dates": found_dates,
                    "missing_prev_date": prev_expected,
                },
            )

    # Fallback para state_df em memória (ex.: antes de gravar quant_regime_daily ou 1º dia de VALIDATED)
    if state_df is not None and not state_df.empty:
        sub = state_df.loc[[d for d in state_df.index if str(d) <= target_date]]
        if not sub.empty and str(sub.index[-1]) == target_date:
            tail = sub.tail(KS3_DRIFT_CONSECUTIVE_DAYS)
            found_dates = [str(dt_raw) for dt_raw in tail.index]
            if (
                len(found_dates) >= KS3_DRIFT_CONSECUTIVE_DAYS
                and expected_dates is not None
                and found_dates != expected_dates
            ):
                return _KS3StateWindow(
                    states=[],
                    gap_info={
                        "source": "state_df",
                        "history_scope": None,
                        "expected_dates": expected_dates,
                        "found_dates": found_dates,
                        "missing_prev_date": expected_dates[0],
                    },
                )
            out = []
            for dt_raw, row in tail.iterrows():
                st = {
                    k: (float(row[k]) if pd.notna(row[k]) and math.isfinite(float(row[k])) else None)
                    for k in ("VOL_C", "CORR_C", "DISP63")
                    if k in row.index
                }
                out.append((str(dt_raw), st))
            return _KS3StateWindow(states=out, gap_info=None)

    return _KS3StateWindow(states=[], gap_info=None)


def _eval_ks3_on_date(
    conn: sqlite3.Connection,
    *,
    target_date: str,
    regime_version: str,
    frozen_params: Mapping[str, float],
    state_df: pd.DataFrame | None = None,
    calendar: Sequence[str] | None = None,
) -> TriggerEvaluation:
    """KS3_DRIFT: VOL_C, CORR_C ou DISP63 > máximo descritivo congelado por 2 pregões consecutivos."""
    max_keys = {
        "VOL_C": "VOL_C.max",
        "CORR_C": "CORR_C.max",
        "DISP63": "DISP63.max",
    }
    if any(k not in frozen_params for k in max_keys.values()):
        return TriggerEvaluation(
            trigger_code="KS3_DRIFT",
            condition_true=False,
            reason="PARAMETROS_MAX_AUSENTES",
            detail={"target_date": target_date, "missing_max_keys": [k for k in max_keys.values() if k not in frozen_params]},
        )

    extracted = _extract_state_vars_map_for_date(
        conn,
        target_date=target_date,
        regime_version=regime_version,
        state_df=state_df,
        calendar=calendar,
    )
    frozen_max = {m: float(frozen_params[pk]) for m, pk in max_keys.items()}

    if extracted.gap_info is not None:
        return TriggerEvaluation(
            trigger_code="KS3_DRIFT",
            condition_true=False,
            reason="INCONSISTENCIA_LACUNA_CALENDARIO_SPX",
            detail={
                "target_date": target_date,
                "inconsistency": True,
                "gap_detected": True,
                "source": extracted.gap_info["source"],
                "history_scope": extracted.gap_info["history_scope"],
                "expected_dates": extracted.gap_info["expected_dates"],
                "found_dates": extracted.gap_info["found_dates"],
                "missing_prev_date": extracted.gap_info["missing_prev_date"],
                "dates_checked": [],
                "frozen_max": frozen_max,
                "breached_metrics": [],
            },
        )

    window_states = extracted.states

    if len(window_states) < KS3_DRIFT_CONSECUTIVE_DAYS:
        cur_vals = window_states[-1][1] if window_states else {}
        return TriggerEvaluation(
            trigger_code="KS3_DRIFT",
            condition_true=False,
            reason="MENOS_DE_2_PREGOES_DISPONIVEIS",
            detail={
                "target_date": target_date,
                "dates_checked": [d for d, _ in window_states],
                "frozen_max": frozen_max,
                "asof_values": {m: cur_vals.get(m) for m in max_keys},
            },
        )

    dates_checked = [d for d, _ in window_states]
    breached_metrics: list[str] = []
    ratios_asof: dict[str, float | None] = {}
    asof_vals: dict[str, float | None] = {}
    prev_vals: dict[str, float | None] = {}

    for metric, lim in frozen_max.items():
        vals_seq = [st.get(metric) for _, st in window_states]
        prev_v = float(vals_seq[-2]) if vals_seq[-2] is not None and math.isfinite(float(vals_seq[-2])) else None
        asof_v = float(vals_seq[-1]) if vals_seq[-1] is not None and math.isfinite(float(vals_seq[-1])) else None
        prev_vals[metric] = prev_v
        asof_vals[metric] = asof_v
        ratios_asof[metric] = round(asof_v / lim, 6) if (asof_v is not None and lim != 0.0) else None

        if all(
            v is not None and math.isfinite(float(v)) and float(v) > lim
            for v in vals_seq
        ):
            breached_metrics.append(metric)

    tripped = len(breached_metrics) > 0
    reason = (
        f"drift_2d_acima_max={breached_metrics}"
        if tripped
        else "OK"
    )
    return TriggerEvaluation(
        trigger_code="KS3_DRIFT",
        condition_true=tripped,
        reason=reason,
        detail={
            "target_date": target_date,
            "dates_checked": dates_checked,
            "frozen_max": frozen_max,
            "prev_values": prev_vals,
            "asof_values": asof_vals,
            "ratios_to_max": ratios_asof,
            "breached_metrics": breached_metrics,
        },
    )


def _eval_ks4_on_date(
    conn: sqlite3.Connection,
    *,
    target_date: str,
    regime_version: str,
) -> TriggerEvaluation:
    """KS4_FALSOS_ALARMES: 3 últimos eventos fechados OOS (in_sample=0, counted_nonoverlap=1) E1/E2 (INCONCLUSIVO ignorado) todos INVALIDADO."""
    events = load_closed_alarm_events(
        conn,
        regime_version=regime_version,
        asof_date=target_date,
        limit=KS4_FALSE_ALARM_WINDOW,
    )
    tripped = len(events) == KS4_FALSE_ALARM_WINDOW and all(
        str(e["outcome"]) == "INVALIDADO" for e in events
    )
    return TriggerEvaluation(
        trigger_code="KS4_FALSOS_ALARMES",
        condition_true=tripped,
        reason=(
            f"ultimos_{KS4_FALSE_ALARM_WINDOW}_alarmes_E1_E2_invalidados"
            if tripped
            else "OK"
        ),
        detail={
            "target_date": target_date,
            "n_closed_alarms_checked": len(events),
            "required_window": KS4_FALSE_ALARM_WINDOW,
            "events": [
                {
                    "event_id": e["event_id"],
                    "event_type": e["event_type"],
                    "close_date": e["close_date"],
                    "outcome": e["outcome"],
                }
                for e in events
            ],
        },
    )


def _eval_ks5(prereg_report: PreregIntegrityReport) -> TriggerEvaluation:
    """KS5_PREREG: SHA256 de regime_definitions/quant_param_frozen != preregistration_log."""
    tripped = not prereg_report.ok
    return TriggerEvaluation(
        trigger_code="KS5_PREREG",
        condition_true=tripped,
        reason=prereg_report.reason or "OK",
        detail={
            "regime_version": prereg_report.regime_version,
            "expected_sha256": prereg_report.expected_sha256,
            "computed_sha256": prereg_report.computed_sha256,
        },
    )


def _eval_ks6_on_date(
    *,
    target_date: str,
    calendar: Sequence[str],
    basket_returns_df: pd.DataFrame,
    central_baskets: Sequence[str],
) -> TriggerEvaluation:
    """KS6_COBERTURA: qualquer cesta central com retorno inválido por 5 pregões consecutivos, ou |C| < 4."""
    central_list = sorted(central_baskets)
    cal_up_to = [str(d) for d in calendar if str(d) <= target_date]
    win5 = cal_up_to[-KS6_INVALID_CENTRAL_CONSECUTIVE_DAYS:]

    invalid_5d: list[str] = []
    valid_at_asof = 0

    for bid in central_list:
        if bid not in basket_returns_df.columns:
            invalid_5d.append(bid)
            continue
        if target_date in basket_returns_df.index and pd.notna(basket_returns_df.loc[target_date, bid]):
            valid_at_asof += 1
        if len(win5) >= KS6_INVALID_CENTRAL_CONSECUTIVE_DAYS:
            sub = basket_returns_df[bid].reindex(win5)
            if sub.isna().all():
                invalid_5d.append(bid)

    too_few_defined = len(central_list) < C_MIN_CENTRAL
    too_few_valid_today = valid_at_asof < C_MIN_CENTRAL
    tripped = too_few_defined or too_few_valid_today or bool(invalid_5d)

    reasons: list[str] = []
    if too_few_defined:
        reasons.append(f"n_central_defined={len(central_list)}<{C_MIN_CENTRAL}")
    if too_few_valid_today:
        reasons.append(f"n_central_valid_asof={valid_at_asof}<{C_MIN_CENTRAL}")
    if invalid_5d:
        reasons.append(f"cestas_centrais_invalidas_5d={invalid_5d}")

    return TriggerEvaluation(
        trigger_code="KS6_COBERTURA",
        condition_true=tripped,
        reason="; ".join(reasons) if reasons else "OK",
        detail={
            "target_date": target_date,
            "n_central_defined": len(central_list),
            "n_central_valid_asof": valid_at_asof,
            "min_central_required": C_MIN_CENTRAL,
            "window_5d": win5,
            "invalid_5d_baskets": invalid_5d,
        },
    )


def record_ks_trip_if_inactive(
    writer: QuantWriter,
    *,
    asof_date: str,
    trigger_code: str,
    regime_version: str,
    reason: str,
    detail: Mapping[str, Any],
    dry_run: bool = False,
) -> tuple[int, int]:
    """Registra ``TRIP`` em ``quant_killswitch_log`` caso o gatilho não esteja atualmente ativo."""
    state = load_ks_state(writer.conn)
    cur = state.get(trigger_code)
    if cur is not None and str(cur["last_action"]) == "TRIP":
        return 0, 1

    row = {
        "asof_date": asof_date,
        "trigger_code": trigger_code,
        "action": "TRIP",
        "regime_version": regime_version,
        "reason": reason,
        "detail_json": canonical_json(detail),
        "created_at_utc": utc_now_iso(),
    }
    return writer.insert_rows_idempotent(
        "quant_killswitch_log",
        [row],
        pk_cols=["asof_date", "trigger_code", "action"],
        dry_run=dry_run,
        check_sha256=False,
    )


def evaluate_all_killswitches(
    writer: QuantWriter,
    *,
    asof_date: str,
    calendar: Sequence[str],
    prices_df: pd.DataFrame,
    basket_returns_df: pd.DataFrame,
    universe: UniverseSpec,
    eligible_tickers: set[str] | frozenset[str] | None,
    regime_version: str = REGIME_VERSION,
    state_df: pd.DataFrame | None = None,
    golden_dir: Path | str | None = None,
    anchor_date: str = "2026-12-19",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Avalia KS1–KS6 em ``asof_date``, registra ``TRIP`` quando necessário e retorna estado atual."""
    prereg_report = verify_preregistration_integrity(writer.conn, regime_version=regime_version)

    evals: list[TriggerEvaluation] = [
        _eval_ks1_on_date(
            writer.conn,
            target_date=asof_date,
            prices_df=prices_df,
            universe=universe,
            eligible_tickers=eligible_tickers,
        ),
        _eval_ks2_on_date(
            writer.conn,
            target_date=asof_date,
            golden_dir=golden_dir,
            anchor_date=anchor_date,
        ),
        _eval_ks3_on_date(
            writer.conn,
            target_date=asof_date,
            regime_version=regime_version,
            frozen_params=prereg_report.params,
            state_df=state_df,
            calendar=calendar,
        ),
        _eval_ks4_on_date(
            writer.conn,
            target_date=asof_date,
            regime_version=regime_version,
        ),
        _eval_ks5(prereg_report),
        _eval_ks6_on_date(
            target_date=asof_date,
            calendar=calendar,
            basket_returns_df=basket_returns_df,
            central_baskets=universe.central_baskets,
        ),
    ]

    written_total = 0
    skipped_total = 0
    newly_tripped: list[str] = []

    for ev in evals:
        if ev.condition_true:
            w, s = record_ks_trip_if_inactive(
                writer,
                asof_date=asof_date,
                trigger_code=ev.trigger_code,
                regime_version=regime_version,
                reason=ev.reason,
                detail=ev.detail,
                dry_run=dry_run,
            )
            written_total += w
            skipped_total += s
            if w > 0:
                newly_tripped.append(ev.trigger_code)

    ks_state = load_ks_state(writer.conn)
    active_triggers = load_active_ks_triggers(writer.conn)
    if dry_run:
        # Em dry-run, reflete no estado retornado os gatilhos que seriam disparados
        active_set = set(active_triggers) | {ev.trigger_code for ev in evals if ev.condition_true}
        active_triggers = sorted(active_set)

    return {
        "asof_date": asof_date,
        "regime_version": regime_version,
        "prereg_ok": prereg_report.ok,
        "preregistration_sha256": prereg_report.expected_sha256,
        "ks_active": len(active_triggers) > 0,
        "active_triggers": active_triggers,
        "newly_tripped": newly_tripped,
        "evaluations": {
            ev.trigger_code: {
                "condition_true": ev.condition_true,
                "active_in_state": ev.trigger_code in active_triggers,
                "reason": ev.reason,
                "detail": ev.detail,
            }
            for ev in evals
        },
        "v_quant_ks_state": ks_state,
        "rows_written": {"quant_killswitch_log": written_total} if written_total > 0 else {},
        "rows_skipped_idempotent": skipped_total,
    }


def attempt_rearm_killswitch(
    writer: QuantWriter,
    *,
    asof_date: str,
    trigger_code: str,
    reason: str | None,
    calendar: Sequence[str],
    prices_df: pd.DataFrame,
    basket_returns_df: pd.DataFrame,
    universe: UniverseSpec,
    eligible_tickers: set[str] | frozenset[str] | None,
    regime_version: str = REGIME_VERSION,
    state_df: pd.DataFrame | None = None,
    golden_dir: Path | str | None = None,
    anchor_date: str = "2026-12-19",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Tenta rearmar manualmente ``trigger_code`` validando ``reason``, KS4 e ``>= 10`` pregões limpos."""
    trig = str(trigger_code).strip().upper()
    if trig not in KS_TRIGGERS:
        raise QuantArgsError(f"Gatilho --rearm inválido: {trigger_code!r}. Válidos: {list(KS_TRIGGERS)}.")
    clean_reason = str(reason or "").strip()
    if not clean_reason:
        raise QuantArgsError("--reason obrigatório e não vazio para --rearm.")

    ks_state = load_ks_state(writer.conn)
    cur_entry = ks_state.get(trig)
    if cur_entry is None or str(cur_entry["last_action"]) != "TRIP":
        raise QuantArgsError(f"Gatilho {trig} não está ativo (TRIP) em v_quant_ks_state.")

    trip_row = load_latest_ks_trip(writer.conn, trig)
    if trip_row is None:
        raise QuantArgsError(f"Registro TRIP anterior não encontrado para {trig}.")

    trip_asof = str(trip_row["asof_date"])
    trip_version = str(trip_row["regime_version"])
    trip_created = str(trip_row["created_at_utc"])

    # Regra específica KS4: bloqueia rearme direto sem nova regime_version ou PROMOTE
    if trig == "KS4_FALSOS_ALARMES":
        authorized = has_ks4_rearm_authorization(
            writer.conn,
            trip_regime_version=trip_version,
            trip_created_at_utc=trip_created,
        )
        if not authorized:
            return {
                "rearm_accepted": False,
                "trigger_code": trig,
                "error_code": "KS4_REARM_BLOCKED",
                "detail": (
                    "KS4_FALSOS_ALARMES não pode ser rearmado diretamente sem nova regime_version "
                    "(PREREG/SUPERSEDE) ou registro PROMOTE em preregistration_log."
                ),
                "clean_days_verified": 0,
                "required_clean_days": KS_REARM_CLEAN_DAYS,
                "active_triggers": load_active_ks_triggers(writer.conn),
                "rows_written": {},
                "rows_skipped_idempotent": 0,
            }

    # Verifica janela de >= KS_REARM_CLEAN_DAYS (10) pregões limpos consecutivos após o TRIP
    cal_up_to = [str(d) for d in calendar if str(d) <= asof_date]
    days_after_trip = [d for d in cal_up_to if d > trip_asof]
    if len(days_after_trip) < KS_REARM_CLEAN_DAYS:
        return {
            "rearm_accepted": False,
            "trigger_code": trig,
            "error_code": "KS_REARM_INSUFFICIENT_CLEAN_DAYS",
            "detail": (
                f"Rearme de {trig} recusado: apenas {len(days_after_trip)} pregões após o TRIP ({trip_asof}); "
                f"exigidos >= {KS_REARM_CLEAN_DAYS} pregões limpos consecutivos."
            ),
            "clean_days_verified": len(days_after_trip),
            "required_clean_days": KS_REARM_CLEAN_DAYS,
            "active_triggers": load_active_ks_triggers(writer.conn),
            "rows_written": {},
            "rows_skipped_idempotent": 0,
        }

    check_window = days_after_trip[-KS_REARM_CLEAN_DAYS:]
    prereg_report = verify_preregistration_integrity(writer.conn, regime_version=regime_version)

    dirty_dates: list[str] = []
    for d in check_window:
        if trig == "KS1_INGESTAO":
            ev = _eval_ks1_on_date(
                writer.conn,
                target_date=d,
                prices_df=prices_df,
                universe=universe,
                eligible_tickers=eligible_tickers,
            )
        elif trig == "KS2_PIT":
            ev = _eval_ks2_on_date(
                writer.conn,
                target_date=d,
                golden_dir=golden_dir,
                anchor_date=anchor_date,
            )
        elif trig == "KS3_DRIFT":
            ev = _eval_ks3_on_date(
                writer.conn,
                target_date=d,
                regime_version=regime_version,
                frozen_params=prereg_report.params,
                state_df=state_df,
                calendar=calendar,
            )
        elif trig == "KS4_FALSOS_ALARMES":
            ev = _eval_ks4_on_date(
                writer.conn,
                target_date=d,
                regime_version=regime_version,
            )
        elif trig == "KS5_PREREG":
            ev = _eval_ks5(prereg_report)
        elif trig == "KS6_COBERTURA":
            ev = _eval_ks6_on_date(
                target_date=d,
                calendar=calendar,
                basket_returns_df=basket_returns_df,
                central_baskets=universe.central_baskets,
            )
        else:
            raise QuantArgsError(f"Gatilho desconhecido: {trig}")

        if ev.condition_true or ev.detail.get("gap_detected"):
            dirty_dates.append(d)

    if dirty_dates:
        return {
            "rearm_accepted": False,
            "trigger_code": trig,
            "error_code": "KS_REARM_CONDITION_STILL_TRUE",
            "detail": (
                f"Rearme de {trig} recusado: condição objetiva permaneceu verdadeira em "
                f"{dirty_dates} dentro da janela de {KS_REARM_CLEAN_DAYS} pregões."
            ),
            "dirty_dates": dirty_dates,
            "clean_days_verified": KS_REARM_CLEAN_DAYS - len(dirty_dates),
            "required_clean_days": KS_REARM_CLEAN_DAYS,
            "active_triggers": load_active_ks_triggers(writer.conn),
            "rows_written": {},
            "rows_skipped_idempotent": 0,
        }

    # Condição objetiva limpa por >= 10 pregões consecutivos -> grava REARM append-only
    rearm_detail = {
        "rearmed_from_trip_ks_id": int(trip_row["ks_id"]),
        "rearmed_from_trip_asof": trip_asof,
        "clean_window_start": check_window[0],
        "clean_window_end": check_window[-1],
        "clean_days_verified": len(check_window),
    }
    row = {
        "asof_date": asof_date,
        "trigger_code": trig,
        "action": "REARM",
        "regime_version": regime_version,
        "reason": clean_reason,
        "detail_json": canonical_json(rearm_detail),
        "created_at_utc": utc_now_iso(),
    }
    written, skipped = writer.insert_rows_idempotent(
        "quant_killswitch_log",
        [row],
        pk_cols=["asof_date", "trigger_code", "action"],
        dry_run=dry_run,
        check_sha256=False,
    )
    active_after = load_active_ks_triggers(writer.conn)
    if dry_run:
        active_after = [t for t in active_after if t != trig]

    return {
        "rearm_accepted": True,
        "trigger_code": trig,
        "reason": clean_reason,
        "clean_days_verified": len(check_window),
        "required_clean_days": KS_REARM_CLEAN_DAYS,
        "active_triggers": active_after,
        "rows_written": {"quant_killswitch_log": written} if written > 0 else {},
        "rows_skipped_idempotent": skipped,
    }
