"""Abertura, fechamento, não-sobreposição greedy e SUPERSEDE de eventos E1–E5 (§4.1–§4.4 SPEC_QUANT.md)."""

from __future__ import annotations

import json
import math
from datetime import date, timedelta
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

from terminal.quant.contracts import (
    C_MIN_WINDOW_COV,
    EVENT_HORIZON,
    EVENT_MISSING_DATA_GRACE_DAYS,
    REGIME_TO_EVENT_TYPE,
    REGIME_VERSION,
    SIGNAL_VERSION,
    canonical_json,
    utc_now_iso,
)
from terminal.quant.io.adapters_ro import has_deploy_for_date
from terminal.quant.io.writer import QuantWriter
from terminal.quant.regime.hysteresis import determine_in_sample_flag

ANNUALIZATION_SQRT = math.sqrt(252.0)
_MIN_21 = math.ceil(C_MIN_WINDOW_COV * 21)
_E3_MIN_BASKETS = 8


def build_event_id(regime_version: str, event_type: str, open_date: str) -> str:
    """Identificador canônico determinístico de evento em ``quant_event``."""
    return f"{regime_version}:{event_type}:{open_date}"


def estimate_due_date(open_date: str, horizon_h: int) -> str:
    """Estimativa calendário (``horizon_h`` dias úteis seg-sex) para ``due_date_est > open_date``.

    Nota (§4.1): ``due_date_est`` é apenas estimativa na abertura; o fechamento real usa
    estritamente o ``h``-ésimo pregão real do calendário ``SPX``.
    """
    cur = date.fromisoformat(open_date)
    remaining = int(horizon_h)
    while remaining > 0:
        cur += timedelta(days=1)
        if cur.weekday() < 5:
            remaining -= 1
    return cur.isoformat()


def _spearman_corr_pair(x: np.ndarray, y: np.ndarray) -> float | None:
    if x.size < 2 or y.size < 2:
        return None
    rx = pd.Series(x).rank(method="average").to_numpy(dtype=np.float64)
    ry = pd.Series(y).rank(method="average").to_numpy(dtype=np.float64)
    sx = float(np.std(rx, ddof=1))
    sy = float(np.std(ry, ddof=1))
    if sx <= 0.0 or sy <= 0.0:
        return None
    c = float(np.corrcoef(rx, ry)[0, 1])
    return c if math.isfinite(c) else None


def select_nonoverlap_greedy(
    events: Sequence[Mapping[str, Any]],
    spx_pos: Mapping[str, int],
) -> dict[str, tuple[int, str | None]]:
    """Seleção greedy de eventos não-sobrepostos por ``(regime_version, event_type, in_sample)`` (§4.1).

    Em ordem crescente de ``open_date``:
    - Aceita evento se não houver anterior aceito ou ``pos(open_date) - pos(ultimo_aceito) >= horizon_h``.
    - Eventos sobrepostos recebem ``(0, ultimo_aceito_event_id)``.
    - Eventos com ``outcome == 'INVALIDADO_POR_VERSAO'`` sempre recebem ``(0, None)`` e não ocupam janela.
    """
    groups: dict[tuple[str, str, int], list[Mapping[str, Any]]] = {}
    for ev in events:
        key = (
            str(ev["regime_version"]),
            str(ev["event_type"]),
            int(ev.get("in_sample", 0)),
        )
        groups.setdefault(key, []).append(ev)

    decisions: dict[str, tuple[int, str | None]] = {}
    for _, grp in groups.items():
        ordered = sorted(grp, key=lambda e: (str(e["open_date"]), str(e["event_id"])))
        last_accepted_pos: int | None = None
        last_accepted_id: str | None = None

        for ev in ordered:
            eid = str(ev["event_id"])
            if str(ev.get("outcome") or "") == "INVALIDADO_POR_VERSAO":
                decisions[eid] = (0, None)
                continue

            open_dt = str(ev["open_date"])
            if open_dt not in spx_pos:
                decisions[eid] = (0, None)
                continue

            cur_pos = int(spx_pos[open_dt])
            h = int(ev["horizon_h"])
            if last_accepted_pos is None or (cur_pos - last_accepted_pos) >= h:
                decisions[eid] = (1, None)
                last_accepted_pos = cur_pos
                last_accepted_id = eid
            else:
                decisions[eid] = (0, last_accepted_id)

    return decisions


def evaluate_event_metric_at_due(
    *,
    event_type: str,
    pos_open: int,
    pos_due: int,
    cew_arr: np.ndarray,
    rsp_arr: np.ndarray,
    ret63_mat: np.ndarray,
    frozen_params: Mapping[str, float],
) -> tuple[str | None, str, float | None]:
    """Avalia o critério de confirmação/invalidação (§4.2) sobre a janela exata ``(pos_open, pos_due]``.

    Retorna ``(outcome, metric_name, metric_value)``.
    Quando faltam dados suficientes na janela, retorna ``(None, metric_name, None)``.
    """
    if event_type == "E1_ESTRESSE":
        metric_name = "FWD_VOL21"
        sl = cew_arr[pos_open + 1 : pos_due + 1]
        fin = sl[np.isfinite(sl)]
        if fin.size < _MIN_21:
            return None, metric_name, None
        val = float(np.std(fin, ddof=1) * ANNUALIZATION_SQRT)
        q75 = float(frozen_params["FWDVOL21_CEW.q75"])
        q50 = float(frozen_params["FWDVOL21_CEW.q50"])
        if val >= q75:
            outcome = "CONFIRMADO"
        elif val <= q50:
            outcome = "INVALIDADO"
        else:
            outcome = "INCONCLUSIVO"
        return outcome, metric_name, round(val, 10)

    if event_type == "E2_DETERIORACAO":
        metric_name = "FWD_MDD21"
        sl = cew_arr[pos_open + 1 : pos_due + 1]
        fin = sl[np.isfinite(sl)]
        if fin.size < _MIN_21:
            return None, metric_name, None
        val = float(np.min(np.cumprod(1.0 + fin) - 1.0))
        q25 = float(frozen_params["FWDMDD21_CEW.q25"])
        q50 = float(frozen_params["FWDMDD21_CEW.q50"])
        if val <= q25:
            outcome = "CONFIRMADO"
        elif val >= q50:
            outcome = "INVALIDADO"
        else:
            outcome = "INCONCLUSIVO"
        return outcome, metric_name, round(val, 10)

    if event_type == "E3_ROTACAO":
        metric_name = "SPEARMAN_RET63_T_T63"
        if pos_open >= ret63_mat.shape[0] or pos_due >= ret63_mat.shape[0]:
            return None, metric_name, None
        v0 = ret63_mat[pos_open, :]
        v1 = ret63_mat[pos_due, :]
        mask = np.isfinite(v0) & np.isfinite(v1)
        if int(mask.sum()) < _E3_MIN_BASKETS:
            return None, metric_name, None
        rho = _spearman_corr_pair(v0[mask], v1[mask])
        if rho is None:
            return None, metric_name, None
        outcome = "CONFIRMADO" if rho <= 0.50 else "INVALIDADO"
        return outcome, metric_name, round(float(rho), 10)

    if event_type == "E4_CONCENTRACAO":
        metric_name = "FWD_MDD21_DIFF_CEW_RSP"
        sl_cew = cew_arr[pos_open + 1 : pos_due + 1]
        sl_rsp = rsp_arr[pos_open + 1 : pos_due + 1]
        fin_cew = sl_cew[np.isfinite(sl_cew)]
        fin_rsp = sl_rsp[np.isfinite(sl_rsp)]
        if fin_cew.size < _MIN_21 or fin_rsp.size < _MIN_21:
            return None, metric_name, None
        mdd_cew = float(np.min(np.cumprod(1.0 + fin_cew) - 1.0))
        mdd_rsp = float(np.min(np.cumprod(1.0 + fin_rsp) - 1.0))
        diff = mdd_cew - mdd_rsp
        outcome = "CONFIRMADO" if diff < 0.0 else "INVALIDADO"
        return outcome, metric_name, round(diff, 10)

    if event_type == "E5_EXPANSAO":
        metric_name = "FWD_MDD21"
        sl = cew_arr[pos_open + 1 : pos_due + 1]
        fin = sl[np.isfinite(sl)]
        if fin.size < _MIN_21:
            return None, metric_name, None
        val = float(np.min(np.cumprod(1.0 + fin) - 1.0))
        q50 = float(frozen_params["FWDMDD21_CEW.q50"])
        q25 = float(frozen_params["FWDMDD21_CEW.q25"])
        if val >= q50:
            outcome = "CONFIRMADO"
        elif val <= q25:
            outcome = "INVALIDADO"
        else:
            outcome = "INCONCLUSIVO"
        return outcome, metric_name, round(val, 10)

    raise ValueError(f"Tipo de evento desconhecido: {event_type!r}")


def open_events_for_transitions(
    writer: QuantWriter,
    *,
    asof_date: str,
    regime_version: str = REGIME_VERSION,
    signal_version: str = SIGNAL_VERSION,
    preregistration_sha256: str,
    backfill_from: str | None = None,
    history_scope: str = "VALIDATED",
    computed_at_utc: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Abre eventos ``E1``–``E5`` para trocas confirmadas de regime em ``quant_regime_daily`` (§4.1)."""
    ts_utc = computed_at_utc or utc_now_iso()
    scope_u = history_scope.upper()

    if backfill_from is not None:
        rows = writer.conn.execute(
            """
            SELECT asof_date, regime, regime_status, regime_since, positive_confirmation,
                   state_json, in_sample, signal_version, preregistration_sha256
            FROM quant_regime_daily
            WHERE regime_version = ?
              AND history_scope = ?
              AND asof_date >= ?
              AND asof_date <= ?
              AND regime_status = 'OK'
              AND regime_since = asof_date
            ORDER BY asof_date ASC
            """,
            (regime_version, scope_u, backfill_from, asof_date),
        ).fetchall()
    else:
        rows = writer.conn.execute(
            """
            SELECT asof_date, regime, regime_status, regime_since, positive_confirmation,
                   state_json, in_sample, signal_version, preregistration_sha256
            FROM quant_regime_daily
            WHERE regime_version = ?
              AND history_scope = ?
              AND asof_date = ?
              AND regime_status = 'OK'
              AND regime_since = asof_date
            ORDER BY asof_date ASC
            """,
            (regime_version, scope_u, asof_date),
        ).fetchall()

    event_rows: list[dict[str, Any]] = []
    skipped_unconfirmed_e5: list[str] = []

    for r in rows:
        open_dt = str(r["asof_date"])
        reg = str(r["regime"])
        pos_conf = int(r["positive_confirmation"] or 0)
        event_type = REGIME_TO_EVENT_TYPE.get(reg)
        if event_type is None:
            continue
        # E5 abre somente se positive_confirmation = 1 (§4.1)
        if event_type == "E5_EXPANSAO" and pos_conf != 1:
            skipped_unconfirmed_e5.append(open_dt)
            continue

        horizon_h = int(EVENT_HORIZON[event_type])
        due_est = estimate_due_date(open_dt, horizon_h)
        event_id = build_event_id(regime_version, event_type, open_dt)

        has_dep = has_deploy_for_date(
            writer.conn,
            regime_version=regime_version,
            asof_date=open_dt,
        )
        in_sample = determine_in_sample_flag(
            asof_date=open_dt,
            history_scope=scope_u,
            has_deploy=has_dep,
            computed_at_utc=ts_utc,
        )
        # Se a linha de regime já era in_sample=1 (ex. backfill histórico), preserva conservadoramente
        if int(r["in_sample"]) == 1:
            in_sample = 1

        prev_row = writer.conn.execute(
            """
            SELECT asof_date, regime
            FROM quant_regime_daily
            WHERE regime_version = ?
              AND history_scope = ?
              AND asof_date < ?
              AND regime IS NOT NULL
            ORDER BY asof_date DESC
            LIMIT 1
            """,
            (regime_version, scope_u, open_dt),
        ).fetchone()
        prev_regime = str(prev_row["regime"]) if prev_row is not None else None

        state_dict = json.loads(str(r["state_json"])) if r["state_json"] else {}
        context = {
            "from_regime": prev_regime,
            "history_scope": scope_u,
            "positive_confirmation": pos_conf,
            "state": state_dict,
            "to_regime": reg,
        }

        event_rows.append(
            {
                "event_id": event_id,
                "event_type": event_type,
                "regime_version": regime_version,
                "signal_version": str(r["signal_version"] or signal_version),
                "preregistration_sha256": str(r["preregistration_sha256"] or preregistration_sha256),
                "open_date": open_dt,
                "horizon_h": horizon_h,
                "due_date_est": due_est,
                "in_sample": int(in_sample),
                "context_json": canonical_json(context),
                "computed_at_utc": ts_utc,
            }
        )

    written, skipped = writer.insert_rows_idempotent(
        "quant_event",
        event_rows,
        pk_cols=["event_id"],
        dry_run=dry_run,
        check_sha256=False,
    )
    return {
        "opened_candidates": len(event_rows),
        "rows_written": written,
        "rows_skipped_idempotent": skipped,
        "skipped_unconfirmed_e5_dates": skipped_unconfirmed_e5,
        "events": [
            {
                "event_id": e["event_id"],
                "event_type": e["event_type"],
                "open_date": e["open_date"],
                "horizon_h": e["horizon_h"],
                "due_date_est": e["due_date_est"],
                "in_sample": e["in_sample"],
            }
            for e in event_rows
        ],
    }


def invalidate_pending_events_on_supersede(
    writer: QuantWriter,
    *,
    old_sha256: str,
    new_sha256: str,
    close_date: str,
    computed_at_utc: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Fecha eventos pendentes da versão substituída como ``INVALIDADO_POR_VERSAO`` (§4.4).

    Eventos já fechados em ``quant_event_outcome`` permanecem intocados (imutáveis).
    """
    ts_utc = computed_at_utc or utc_now_iso()
    pending_rows = writer.conn.execute(
        """
        SELECT e.event_id, e.event_type, e.regime_version, e.open_date
        FROM quant_event e
        LEFT JOIN quant_event_outcome o ON o.event_id = e.event_id
        WHERE e.preregistration_sha256 = ?
          AND o.event_id IS NULL
        ORDER BY e.open_date ASC, e.event_id ASC
        """,
        (old_sha256,),
    ).fetchall()

    outcome_rows: list[dict[str, Any]] = []
    for r in pending_rows:
        eff_close = max(str(close_date), str(r["open_date"]))
        outcome_rows.append(
            {
                "event_id": str(r["event_id"]),
                "close_date": eff_close,
                "outcome": "INVALIDADO_POR_VERSAO",
                "metric_name": None,
                "metric_value": None,
                "counted_nonoverlap": 0,
                "overlap_with_event_id": None,
                "superseded_by_sha256": str(new_sha256),
                "computed_at_utc": ts_utc,
            }
        )

    written, skipped = writer.insert_rows_idempotent(
        "quant_event_outcome",
        outcome_rows,
        pk_cols=["event_id"],
        dry_run=dry_run,
        check_sha256=False,
    )
    return {
        "n_invalidated": len(outcome_rows),
        "rows_written": written,
        "rows_skipped_idempotent": skipped,
        "invalidated_event_ids": [r["event_id"] for r in outcome_rows],
    }


def close_due_events(
    writer: QuantWriter,
    *,
    asof_date: str,
    calendar: Sequence[str],
    cew_returns: pd.Series,
    rsp_returns: pd.Series,
    ret63_df: pd.DataFrame,
    frozen_params: Mapping[str, float],
    regime_version: str = REGIME_VERSION,
    computed_at_utc: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Fecha eventos vencidos no ``h``-ésimo pregão real do SPX + seleção greedy + SUPERSEDE (§4.1–§4.4)."""
    ts_utc = computed_at_utc or utc_now_iso()
    cal_list = [str(d) for d in calendar]
    spx_pos = {d: i for i, d in enumerate(cal_list)}
    if asof_date not in spx_pos:
        raise ValueError(f"asof_date={asof_date} ausente no calendário SPX.")
    pos_asof = spx_pos[asof_date]

    # 1. Garante fechamento INVALIDADO_POR_VERSAO para qualquer SUPERSEDE registrado no log
    sup_rows = writer.conn.execute(
        """
        SELECT supersedes_sha256, preregistration_sha256, frozen_asof
        FROM preregistration_log
        WHERE entry_type = 'SUPERSEDE'
          AND supersedes_sha256 IS NOT NULL
        ORDER BY prereg_id ASC
        """
    ).fetchall()
    sup_written_total = 0
    sup_skipped_total = 0
    sup_invalidated_ids: list[str] = []
    for sr in sup_rows:
        sup_out = invalidate_pending_events_on_supersede(
            writer,
            old_sha256=str(sr["supersedes_sha256"]),
            new_sha256=str(sr["preregistration_sha256"]),
            close_date=min(asof_date, str(sr["frozen_asof"])) if str(sr["frozen_asof"]) <= asof_date else asof_date,
            computed_at_utc=ts_utc,
            dry_run=dry_run,
        )
        sup_written_total += sup_out["rows_written"]
        sup_skipped_total += sup_out["rows_skipped_idempotent"]
        sup_invalidated_ids.extend(sup_out["invalidated_event_ids"])

    # 2. Carrega todos os eventos da regime_version (fechados + pendentes) para seleção greedy exata
    all_ev_rows = [
        dict(r)
        for r in writer.conn.execute(
            """
            SELECT e.event_id, e.event_type, e.regime_version, e.open_date, e.horizon_h,
                   e.due_date_est, e.in_sample, o.outcome AS outcome
            FROM quant_event e
            LEFT JOIN quant_event_outcome o ON o.event_id = e.event_id
            WHERE e.regime_version = ?
              AND e.open_date <= ?
            ORDER BY e.open_date ASC, e.event_id ASC
            """,
            (regime_version, asof_date),
        ).fetchall()
    ]
    nonoverlap_map = select_nonoverlap_greedy(all_ev_rows, spx_pos)

    cew_arr = cew_returns.reindex(cal_list).to_numpy(dtype=np.float64)
    rsp_arr = rsp_returns.reindex(cal_list).to_numpy(dtype=np.float64)
    ret63_mat = ret63_df.reindex(cal_list).to_numpy(dtype=np.float64) if not ret63_df.empty else np.empty((len(cal_list), 0), dtype=np.float64)

    pending_events = [e for e in all_ev_rows if e["outcome"] is None]
    outcome_rows: list[dict[str, Any]] = []
    still_pending: list[str] = []
    waiting_missing_data: list[str] = []

    for ev in pending_events:
        eid = str(ev["event_id"])
        etype = str(ev["event_type"])
        open_dt = str(ev["open_date"])
        h = int(ev["horizon_h"])

        if open_dt not in spx_pos:
            still_pending.append(eid)
            continue

        pos_open = spx_pos[open_dt]
        pos_due = pos_open + h
        if pos_asof < pos_due:
            still_pending.append(eid)
            continue

        due_real_date = cal_list[pos_due]
        outcome, metric_name, metric_value = evaluate_event_metric_at_due(
            event_type=etype,
            pos_open=pos_open,
            pos_due=pos_due,
            cew_arr=cew_arr,
            rsp_arr=rsp_arr,
            ret63_mat=ret63_mat,
            frozen_params=frozen_params,
        )

        if outcome is None:
            days_past_due = pos_asof - pos_due
            if days_past_due < EVENT_MISSING_DATA_GRACE_DAYS:
                waiting_missing_data.append(eid)
                still_pending.append(eid)
                continue
            outcome = "INCONCLUSIVO"
            metric_value = None
            close_dt = cal_list[pos_due + EVENT_MISSING_DATA_GRACE_DAYS]
        else:
            close_dt = due_real_date

        counted_no, overlap_id = nonoverlap_map.get(eid, (0, None))
        outcome_rows.append(
            {
                "event_id": eid,
                "close_date": close_dt,
                "outcome": outcome,
                "metric_name": metric_name,
                "metric_value": metric_value,
                "counted_nonoverlap": int(counted_no),
                "overlap_with_event_id": overlap_id,
                "superseded_by_sha256": None,
                "computed_at_utc": ts_utc,
            }
        )

    written, skipped = writer.insert_rows_idempotent(
        "quant_event_outcome",
        outcome_rows,
        pk_cols=["event_id"],
        dry_run=dry_run,
        check_sha256=False,
    )

    return {
        "closed_candidates": len(outcome_rows),
        "rows_written": written + sup_written_total,
        "rows_skipped_idempotent": skipped + sup_skipped_total,
        "invalidated_by_version": sup_invalidated_ids,
        "waiting_missing_data": waiting_missing_data,
        "pending_remaining": len(still_pending),
        "outcomes": [
            {
                "event_id": o["event_id"],
                "close_date": o["close_date"],
                "outcome": o["outcome"],
                "metric_name": o["metric_name"],
                "metric_value": o["metric_value"],
                "counted_nonoverlap": o["counted_nonoverlap"],
                "overlap_with_event_id": o["overlap_with_event_id"],
            }
            for o in outcome_rows
        ],
    }
