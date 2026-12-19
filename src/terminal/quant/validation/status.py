"""Avaliação determinística dos critérios de confiabilidade e persistência de ``quant_validation_summary`` (§3.4 & §4.3)."""

from __future__ import annotations

import calendar as cal_mod
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Mapping, Sequence

from terminal.quant.contracts import (
    CI_METHOD,
    EVENT_BASE_RATE_PARAM,
    EVENT_HORIZON,
    EVENT_TYPES,
    PRELIM_MIN_EVENTS_PER_TYPE,
    PRELIM_MIN_NONOVERLAP_TOTAL,
    PRELIM_MIN_OOS_DAYS,
    PRELIM_MIN_OOS_QUARTERS,
    PRELIM_MIN_TYPES_WITH_EVENTS,
    REGIME_VERSION,
    VALIDADO_MIN_EVENTS_PER_TYPE,
    VALIDADO_MIN_OOS_QUARTERS,
    VALIDADO_MIN_PASSING_TYPES,
    WILSON_Z_95,
    compute_row_sha256,
)
from terminal.quant.validation.wilson import WilsonEvaluation, evaluate_event_type_wilson


def _quarter_bounds(year: int, quarter: int) -> tuple[date, date]:
    start_month = (quarter - 1) * 3 + 1
    end_month = start_month + 2
    last_day = cal_mod.monthrange(year, end_month)[1]
    return date(year, start_month, 1), date(year, end_month, last_day)


def _last_weekday_of_quarter(year: int, quarter: int) -> date:
    _, q_end = _quarter_bounds(year, quarter)
    cur = q_end
    while cur.weekday() >= 5:
        cur -= timedelta(days=1)
    return cur


def count_complete_oos_quarters(
    *,
    oos_dates: Sequence[str],
    insample_dates: Sequence[str],
    asof_date: str,
) -> tuple[int, list[str]]:
    """Conta trimestres civis **completos** cobertos por ``in_sample = 0`` até ``asof_date``.

    Um trimestre civil ``(Y, Q)`` conta como completo se e somente se:
    1. Possui observações OOS cobrindo início (primeiro dia OOS <= ``q_start + 5d`` e nenhum
       ``in_sample = 1`` antes dele no mesmo trimestre) e fim (último dia OOS >= ``q_end - 4d``);
    2. O trimestre já encerrou até ``asof_date`` (``asof_date >= último dia útil do trimestre``);
    3. Possui ao menos 40 pregões OOS (um trimestre civil real tem ~60–65 pregões).
    """
    if not oos_dates:
        return 0, []

    asof_d = date.fromisoformat(asof_date)
    by_q: dict[tuple[int, int], list[date]] = {}
    for raw in oos_dates:
        d = date.fromisoformat(str(raw))
        if d > asof_d:
            continue
        q = ((d.month - 1) // 3) + 1
        by_q.setdefault((d.year, q), []).append(d)

    in_by_q: dict[tuple[int, int], list[date]] = {}
    for raw in insample_dates:
        d = date.fromisoformat(str(raw))
        if d > asof_d:
            continue
        q = ((d.month - 1) // 3) + 1
        in_by_q.setdefault((d.year, q), []).append(d)

    complete_labels: list[str] = []
    for (yr, q) in sorted(by_q.keys()):
        q_dates = sorted(set(by_q[(yr, q)]))
        if len(q_dates) < 40:
            continue
        q_start, q_end = _quarter_bounds(yr, q)
        last_bday = _last_weekday_of_quarter(yr, q)
        if asof_d < last_bday:
            continue

        first_d = q_dates[0]
        last_d = q_dates[-1]
        if (first_d - q_start).days > 5:
            continue
        if (q_end - last_d).days > 4:
            continue

        in_q = in_by_q.get((yr, q), [])
        if any(d < first_d for d in in_q):
            continue

        complete_labels.append(f"{yr}Q{q}")

    return len(complete_labels), complete_labels


@dataclass(frozen=True)
class ReliabilityAssessment:
    """Avaliação determinística dos critérios (i)–(v) de ``VALIDACAO_PRELIMINAR`` e trava de ``VALIDADO``."""

    reliability_status: str
    preliminary_passed: bool
    criteria: dict[str, dict[str, Any]]
    has_manual_promote: bool
    validado_quantitative_ready: bool
    n_pregoes_oos: int
    n_trimestres_oos: int
    complete_oos_quarters: tuple[str, ...]


def evaluate_reliability_criteria(
    *,
    n_pregoes_oos: int,
    n_trimestres_oos: int,
    complete_oos_quarters: Sequence[str],
    per_type_evals: Mapping[str, WilsonEvaluation],
    ks4_active: bool,
    n_invalidated_by_version: int,
    has_manual_promote: bool = False,
) -> ReliabilityAssessment:
    """Avalia os 5 critérios (i)–(v) de ``VALIDACAO_PRELIMINAR`` (§3.4 SPEC_QUANT.md).

    Regra de governança inegociável: ``VALIDADO`` **nunca** é automático — exige registro
    manual ``PROMOTE`` em ``preregistration_log`` além dos requisitos quantitativos.
    """
    total_nonoverlap = sum(int(ev.n_nonoverlap) for ev in per_type_evals.values())
    types_ge3 = sorted(
        et for et, ev in per_type_evals.items() if int(ev.n_nonoverlap) >= PRELIM_MIN_EVENTS_PER_TYPE
    )

    c1_ok = (int(n_trimestres_oos) >= PRELIM_MIN_OOS_QUARTERS) and (int(n_pregoes_oos) >= PRELIM_MIN_OOS_DAYS)
    c2_ok = total_nonoverlap >= PRELIM_MIN_NONOVERLAP_TOTAL
    c3_ok = len(types_ge3) >= PRELIM_MIN_TYPES_WITH_EVENTS
    c4_ok = not bool(ks4_active)
    c5_ok = int(n_invalidated_by_version) == 0

    prelim_ok = c1_ok and c2_ok and c3_ok and c4_ok and c5_ok

    # Critérios quantitativos para VALIDADO (§3.4): >=8 trimestres, >=2 tipos com >=8 eventos e ci_low > base_rate
    passing_types_ge8 = sorted(
        et
        for et, ev in per_type_evals.items()
        if int(ev.n_nonoverlap) >= VALIDADO_MIN_EVENTS_PER_TYPE
        and ev.ci_low is not None
        and float(ev.ci_low) > float(ev.base_rate)
    )
    validado_quant_ready = (
        prelim_ok
        and int(n_trimestres_oos) >= VALIDADO_MIN_OOS_QUARTERS
        and len(passing_types_ge8) >= VALIDADO_MIN_PASSING_TYPES
    )

    # VALIDADO nunca é automático: exige linha manual PROMOTE em preregistration_log
    if validado_quant_ready and bool(has_manual_promote):
        rel_status = "VALIDADO"
    elif prelim_ok:
        rel_status = "VALIDACAO_PRELIMINAR"
    else:
        rel_status = "PRE_VALIDACAO"

    criteria = {
        "i_oos_horizon": {
            "passed": c1_ok,
            "n_trimestres_oos": int(n_trimestres_oos),
            "required_trimestres": PRELIM_MIN_OOS_QUARTERS,
            "n_pregoes_oos": int(n_pregoes_oos),
            "required_pregoes": PRELIM_MIN_OOS_DAYS,
            "complete_quarters": list(complete_oos_quarters),
        },
        "ii_total_nonoverlap": {
            "passed": c2_ok,
            "n_nonoverlap_total": total_nonoverlap,
            "required": PRELIM_MIN_NONOVERLAP_TOTAL,
        },
        "iii_distinct_types": {
            "passed": c3_ok,
            "n_types_with_ge_3": len(types_ge3),
            "types_with_ge_3": types_ge3,
            "required_types": PRELIM_MIN_TYPES_WITH_EVENTS,
            "required_per_type": PRELIM_MIN_EVENTS_PER_TYPE,
        },
        "iv_no_ks4_active": {
            "passed": c4_ok,
            "ks4_active": bool(ks4_active),
        },
        "v_no_invalidated_by_version": {
            "passed": c5_ok,
            "n_invalidated_by_version": int(n_invalidated_by_version),
        },
        "validado_manual_gate": {
            "manual_promote_present": bool(has_manual_promote),
            "quantitative_ready": validado_quant_ready,
            "passing_types_ge_8": passing_types_ge8,
            "required_quarters": VALIDADO_MIN_OOS_QUARTERS,
            "required_passing_types": VALIDADO_MIN_PASSING_TYPES,
            "required_events_per_type": VALIDADO_MIN_EVENTS_PER_TYPE,
        },
    }

    return ReliabilityAssessment(
        reliability_status=rel_status,
        preliminary_passed=prelim_ok,
        criteria=criteria,
        has_manual_promote=bool(has_manual_promote),
        validado_quantitative_ready=validado_quant_ready,
        n_pregoes_oos=int(n_pregoes_oos),
        n_trimestres_oos=int(n_trimestres_oos),
        complete_oos_quarters=tuple(complete_oos_quarters),
    )


def compute_validation_summary(
    conn: sqlite3.Connection,
    *,
    asof_date: str,
    frozen_params: Mapping[str, float],
    preregistration_sha256: str,
    regime_version: str = REGIME_VERSION,
) -> dict[str, Any]:
    """Calcula estatísticas OOS (``in_sample = 0``), IC Wilson 95% e linhas de ``quant_validation_summary``."""
    z_95 = float(frozen_params.get("WILSON_Z_95", WILSON_Z_95))

    # 1. Contadores OOS (in_sample = 0) em quant_regime_daily (escopo VALIDATED)
    reg_rows = conn.execute(
        """
        SELECT asof_date, in_sample
        FROM quant_regime_daily
        WHERE regime_version = ?
          AND history_scope = 'VALIDATED'
          AND asof_date <= ?
        ORDER BY asof_date ASC
        """,
        (regime_version, asof_date),
    ).fetchall()
    oos_dates = [str(r["asof_date"]) for r in reg_rows if int(r["in_sample"]) == 0]
    insample_dates = [str(r["asof_date"]) for r in reg_rows if int(r["in_sample"]) == 1]
    n_pregoes_oos = len(oos_dates)
    n_trimestres_oos, complete_quarters = count_complete_oos_quarters(
        oos_dates=oos_dates,
        insample_dates=insample_dates,
        asof_date=asof_date,
    )

    # 2. Eventos OOS (in_sample = 0) da regime_version atual até asof_date
    ev_rows = conn.execute(
        """
        SELECT e.event_id, e.event_type, e.open_date, e.horizon_h,
               o.close_date, o.outcome, o.counted_nonoverlap
        FROM quant_event e
        LEFT JOIN quant_event_outcome o
          ON o.event_id = e.event_id AND o.close_date <= ?
        WHERE e.regime_version = ?
          AND e.in_sample = 0
          AND e.open_date <= ?
        ORDER BY e.open_date ASC, e.event_id ASC
        """,
        (asof_date, regime_version, asof_date),
    ).fetchall()

    # 3. Verifica KS4 ativo e INVALIDADO_POR_VERSAO na versão corrente (critérios iv e v)
    ks4_row = conn.execute(
        """
        SELECT last_action
        FROM v_quant_ks_state
        WHERE trigger_code = 'KS4_FALSOS_ALARMES'
        """
    ).fetchone()
    ks4_active = ks4_row is not None and str(ks4_row["last_action"]) == "TRIP"

    inv_row = conn.execute(
        """
        SELECT COUNT(*) AS n
        FROM quant_event e
        JOIN quant_event_outcome o ON o.event_id = e.event_id
        WHERE e.regime_version = ?
          AND o.outcome = 'INVALIDADO_POR_VERSAO'
          AND o.close_date <= ?
        """,
        (regime_version, asof_date),
    ).fetchone()
    n_invalidated_by_version = int(inv_row["n"] or 0) if inv_row is not None else 0

    # 4. Verifica se existe linha manual PROMOTE em preregistration_log (nunca automática)
    prom_row = conn.execute(
        """
        SELECT 1
        FROM preregistration_log
        WHERE entry_type = 'PROMOTE'
          AND regime_version = ?
          AND preregistration_sha256 = ?
        LIMIT 1
        """,
        (regime_version, preregistration_sha256),
    ).fetchone()
    has_manual_promote = prom_row is not None

    # 5. Agrega por tipo de evento E1..E5 (estritamente in_sample = 0)
    by_type_counts: dict[str, dict[str, int]] = {
        et: {"n_total": 0, "n_closed": 0, "n_nonoverlap": 0, "n_confirmed": 0}
        for et in EVENT_TYPES
    }
    for r in ev_rows:
        et = str(r["event_type"])
        if et not in by_type_counts:
            continue
        c = by_type_counts[et]
        c["n_total"] += 1
        if r["outcome"] is not None:
            c["n_closed"] += 1
            if int(r["counted_nonoverlap"] or 0) == 1:
                c["n_nonoverlap"] += 1
                if str(r["outcome"]) == "CONFIRMADO":
                    c["n_confirmed"] += 1

    per_type_evals: dict[str, WilsonEvaluation] = {}
    for et in EVENT_TYPES:
        c = by_type_counts[et]
        br_key = EVENT_BASE_RATE_PARAM[et]
        base_rate = float(frozen_params[br_key])
        per_type_evals[et] = evaluate_event_type_wilson(
            n_confirmed=c["n_confirmed"],
            n_nonoverlap=c["n_nonoverlap"],
            base_rate=base_rate,
            z=z_95,
        )

    assessment = evaluate_reliability_criteria(
        n_pregoes_oos=n_pregoes_oos,
        n_trimestres_oos=n_trimestres_oos,
        complete_oos_quarters=complete_quarters,
        per_type_evals=per_type_evals,
        ks4_active=ks4_active,
        n_invalidated_by_version=n_invalidated_by_version,
        has_manual_promote=has_manual_promote,
    )

    summary_rows: list[dict[str, Any]] = []
    for et in EVENT_TYPES:
        c = by_type_counts[et]
        ev = per_type_evals[et]
        semantic = {
            "asof_date": asof_date,
            "regime_version": regime_version,
            "event_type": et,
            "horizon_h": int(EVENT_HORIZON[et]),
            "n_total": int(c["n_total"]),
            "n_closed": int(c["n_closed"]),
            "n_nonoverlap": int(ev.n_nonoverlap),
            "n_confirmed": int(ev.n_confirmed),
            "hit_rate": ev.hit_rate,
            "ci_method": CI_METHOD,
            "ci_low": ev.ci_low,
            "ci_high": ev.ci_high,
            "base_rate": round(float(ev.base_rate), 10),
            "status": ev.status,
            "reliability_status": assessment.reliability_status,
            "n_pregoes_oos": int(assessment.n_pregoes_oos),
            "n_trimestres_oos": int(assessment.n_trimestres_oos),
            "preregistration_sha256": preregistration_sha256,
        }
        summary_rows.append(
            {
                **semantic,
                "row_sha256": compute_row_sha256(semantic),
            }
        )

    return {
        "rows": summary_rows,
        "assessment": assessment,
        "per_type": {
            r["event_type"]: {
                "horizon_h": r["horizon_h"],
                "n_total": r["n_total"],
                "n_closed": r["n_closed"],
                "n_nonoverlap": r["n_nonoverlap"],
                "n_confirmed": r["n_confirmed"],
                "hit_rate": r["hit_rate"],
                "ci_method": r["ci_method"],
                "ci_low": r["ci_low"],
                "ci_high": r["ci_high"],
                "base_rate": r["base_rate"],
                "status": r["status"],
            }
            for r in summary_rows
        },
    }
