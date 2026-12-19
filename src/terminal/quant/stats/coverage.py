"""Auditoria de cobertura descritiva 5a e verificação de costura (``descriptive_history_coverage``)."""

from __future__ import annotations

from typing import Any, Sequence

import numpy as np
import pandas as pd

from terminal.quant.contracts import (
    CALC_VERSION,
    MIN_ELIGIBLE_N,
    SEAM_RET_DIFF_THRESHOLD,
    STALE_TRAILING_GAP_DAYS,
    compute_row_sha256,
    utc_now_iso,
)


def _compute_gaps(calendar_from_first: Sequence[str], valid_date_set: set[str]) -> tuple[int, int, int]:
    """Retorna ``(n_gaps, max_gap_days, trailing_gaps)`` sobre o calendário SPX a partir do 1º pregão."""
    n_gaps = 0
    max_gap = 0
    cur_gap = 0
    for d in calendar_from_first:
        if d in valid_date_set:
            cur_gap = 0
        else:
            n_gaps += 1
            cur_gap += 1
            if cur_gap > max_gap:
                max_gap = cur_gap
    trailing_gaps = cur_gap
    return n_gaps, max_gap, trailing_gaps


def _compute_seam_audit(
    *,
    ticker: str,
    layer_a_prices: pd.DataFrame,
    crosscheck_prices: pd.DataFrame,
    desc_prices: pd.DataFrame,
    validated_start: str | None,
    asof_date: str,
    spx_validated_cal: Sequence[str],
) -> tuple[int | None, float | None, int]:
    """Audita costura entre ``quant_price_raw (CROSSCHECK)`` e Camada A (``>= validated_start``)."""
    has_layer_a = (
        layer_a_prices is not None
        and not layer_a_prices.empty
        and ticker in layer_a_prices.columns
        and layer_a_prices[ticker].dropna().loc[:asof_date].shape[0] > 0
    )
    has_desc = (
        desc_prices is not None
        and not desc_prices.empty
        and ticker in desc_prices.columns
        and desc_prices[ticker].dropna().loc[:asof_date].shape[0] > 0
    )
    has_xcheck = (
        crosscheck_prices is not None
        and not crosscheck_prices.empty
        and ticker in crosscheck_prices.columns
        and crosscheck_prices[ticker].dropna().loc[:asof_date].shape[0] > 0
    )

    if not has_layer_a or not has_xcheck:
        if has_desc and has_layer_a:
            return 0, None, 1
        return 0 if (has_layer_a or has_xcheck) else None, None, 0

    s_lay = layer_a_prices[ticker].dropna()
    s_lay = s_lay.loc[(s_lay.index <= asof_date)]
    if validated_start is not None:
        s_lay = s_lay.loc[s_lay.index >= validated_start]

    s_xc = crosscheck_prices[ticker].dropna()
    s_xc = s_xc.loc[(s_xc.index <= asof_date)]
    if validated_start is not None:
        s_xc = s_xc.loc[s_xc.index >= validated_start]

    overlap_dates = sorted(set(s_lay.index) & set(s_xc.index))
    overlap_n = len(overlap_dates)
    if overlap_n < 2:
        seam_flag = 1 if (has_desc and has_layer_a and overlap_n == 0) else 0
        return overlap_n, None, seam_flag

    # Compara retornos simples apenas em pares de pregões SPX consecutivos dentro da sobreposição
    cal_pos = {d: i for i, d in enumerate(spx_validated_cal)}
    diffs: list[float] = []
    for d_prev, d_curr in zip(overlap_dates, overlap_dates[1:]):
        if cal_pos and (d_prev in cal_pos and d_curr in cal_pos):
            if cal_pos[d_curr] - cal_pos[d_prev] != 1:
                continue
        p_lay_0, p_lay_1 = float(s_lay.loc[d_prev]), float(s_lay.loc[d_curr])
        p_xc_0, p_xc_1 = float(s_xc.loc[d_prev]), float(s_xc.loc[d_curr])
        if p_lay_0 > 0 and p_lay_1 > 0 and p_xc_0 > 0 and p_xc_1 > 0:
            r_lay = (p_lay_1 / p_lay_0) - 1.0
            r_xc = (p_xc_1 / p_xc_0) - 1.0
            diff = abs(r_xc - r_lay)
            if np.isfinite(diff):
                diffs.append(float(diff))

    if not diffs:
        return overlap_n, None, 0

    max_diff = round(max(diffs), 8)
    seam_flag = 1 if max_diff > SEAM_RET_DIFF_THRESHOLD else 0
    return overlap_n, max_diff, seam_flag


def compute_descriptive_coverage(
    *,
    asof_date: str,
    tickers: Sequence[str],
    stitched_prices: pd.DataFrame,
    layer_a_prices: pd.DataFrame,
    desc_prices: pd.DataFrame,
    crosscheck_prices: pd.DataFrame,
    calendar: Sequence[str],
    validated_start: str | None,
) -> list[dict[str, Any]]:
    """Calcula linhas de ``descriptive_history_coverage`` para todos os tickers até ``asof_date``."""
    cal_asof = [d for d in calendar if d <= asof_date]
    spx_val_cal = [d for d in cal_asof if validated_start is None or d >= validated_start]
    computed_at = utc_now_iso()
    rows: list[dict[str, Any]] = []

    for ticker in sorted(tickers):
        if stitched_prices.empty or ticker not in stitched_prices.columns:
            valid_dates: list[str] = []
        else:
            s = stitched_prices.loc[cal_asof, ticker].dropna()
            valid_dates = [str(d) for d in s.index]

        n_valid = len(valid_dates)
        seam_overlap_days, seam_max_abs_ret_diff, seam_flag = _compute_seam_audit(
            ticker=ticker,
            layer_a_prices=layer_a_prices,
            crosscheck_prices=crosscheck_prices,
            desc_prices=desc_prices,
            validated_start=validated_start,
            asof_date=asof_date,
            spx_validated_cal=spx_val_cal,
        )

        if n_valid == 0:
            first_valid = None
            last_valid = None
            n_expected = len(cal_asof)
            n_gaps = len(cal_asof)
            max_gap_days = len(cal_asof)
            eligible = 0
            reason = "NO_DATA"
        else:
            first_valid = valid_dates[0]
            last_valid = valid_dates[-1]
            cal_from_first = [d for d in cal_asof if d >= first_valid]
            n_expected = len(cal_from_first)
            n_gaps, max_gap_days, trailing_gaps = _compute_gaps(cal_from_first, set(valid_dates))

            if trailing_gaps > STALE_TRAILING_GAP_DAYS:
                eligible = 0
                reason = "STALE"
            elif n_valid < MIN_ELIGIBLE_N:
                eligible = 0
                reason = "EXCLUDED_SHORT"
            else:
                eligible = 1
                reason = "OK"

        semantic = {
            "asof_date": asof_date,
            "ticker": ticker,
            "first_valid_date": first_valid,
            "last_valid_date": last_valid,
            "n_valid": n_valid,
            "n_expected": n_expected,
            "n_gaps": n_gaps,
            "max_gap_days": max_gap_days,
            "eligible": eligible,
            "eligibility_reason": reason,
            "seam_overlap_days": seam_overlap_days,
            "seam_max_abs_ret_diff": seam_max_abs_ret_diff,
            "seam_flag": seam_flag,
            "calc_version": CALC_VERSION,
        }
        rows.append(
            {
                **semantic,
                "computed_at_utc": computed_at,
                "row_sha256": compute_row_sha256(semantic),
            }
        )

    return rows
