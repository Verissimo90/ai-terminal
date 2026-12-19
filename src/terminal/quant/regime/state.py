"""Cálculo diário das variáveis de estado S1–S7 (§3.4 SPEC_QUANT.md) sob universo constante.

Sem interpolação e sem forward-fill: qualquer janela com cobertura inferior a
``ceil(C_MIN_WINDOW_COV * W)`` ou número de cestas abaixo do piso retorna ``NaN``.
"""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

from terminal.quant.contracts import (
    C_MIN_BASKETS,
    C_MIN_CENTRAL,
    C_MIN_WINDOW_COV,
    REGIME_STATE_VARS,
)
from terminal.quant.stats.universe import min_valid_assets_floor

ANNUALIZATION_SQRT = math.sqrt(252.0)

_MIN_21 = math.ceil(C_MIN_WINDOW_COV * 21)
_MIN_63 = math.ceil(C_MIN_WINDOW_COV * 63)
_MIN_126 = math.ceil(C_MIN_WINDOW_COV * 126)
_MIN_200 = math.ceil(C_MIN_WINDOW_COV * 200)


def _cum_return(valid_rets: np.ndarray) -> float:
    return float(np.prod(1.0 + valid_rets) - 1.0)


def _dd_cur_from_valid(valid_rets: np.ndarray) -> float:
    idx_curve = np.concatenate(([1.0], np.cumprod(1.0 + valid_rets)))
    running_peaks = np.maximum.accumulate(idx_curve)
    return float((idx_curve[-1] / running_peaks[-1]) - 1.0)


def _median_with_min(vals: list[float], min_count: int) -> float:
    if len(vals) < min_count:
        return float("nan")
    return float(np.median(vals))


def compute_daily_state_series(
    *,
    prices_df: pd.DataFrame,
    asset_returns_df: pd.DataFrame,
    basket_returns_df: pd.DataFrame,
    basket_members: Mapping[str, Sequence[str]],
    all_baskets: Sequence[str],
    central_baskets: Sequence[str],
    eligible_tickers: set[str] | frozenset[str] | None = None,
    target_dates: Sequence[str] | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Computa a série diária de ``S1–S7`` (e matriz ``RET_63`` por cesta) sem interpolação.

    Retorna ``(state_df, ret63_df)`` indexados por ``target_dates`` (ou todo o índice de
    ``prices_df`` quando ``target_dates`` for ``None``).
    As colunas de ``state_df`` são exatamente ``REGIME_STATE_VARS``:
    ``VOL_C, CORR_C, BR63_C, BR200_C, DEPTH_C, DISP63, SPREAD63, IRSPX_C``.
    """
    all_dates = [str(d) for d in prices_df.index]
    n_dates = len(all_dates)
    all_b_list = sorted(all_baskets)
    central_list = [b for b in sorted(central_baskets) if b in all_b_list]

    if target_dates is None:
        eval_positions = list(range(n_dates))
        out_dates = all_dates
    else:
        pos_by_date = {d: i for i, d in enumerate(all_dates)}
        out_dates = [str(d) for d in target_dates if str(d) in pos_by_date]
        eval_positions = [pos_by_date[d] for d in out_dates]

    state_arr = np.full((len(eval_positions), len(REGIME_STATE_VARS)), np.nan, dtype=np.float64)
    ret63_arr = np.full((len(eval_positions), len(all_b_list)), np.nan, dtype=np.float64)

    if not eval_positions:
        return (
            pd.DataFrame(state_arr, index=pd.Index(out_dates, name="asof_date"), columns=list(REGIME_STATE_VARS)),
            pd.DataFrame(ret63_arr, index=pd.Index(out_dates, name="asof_date"), columns=all_b_list),
        )

    # Pré-extração de arrays NumPy para performance determinística
    b_ret_mat = np.full((n_dates, len(all_b_list)), np.nan, dtype=np.float64)
    for j, bid in enumerate(all_b_list):
        if bid in basket_returns_df.columns:
            b_ret_mat[:, j] = basket_returns_df[bid].reindex(all_dates).to_numpy(dtype=np.float64)

    basket_idx = {bid: j for j, bid in enumerate(all_b_list)}
    central_indices = [basket_idx[bid] for bid in central_list]

    spx_arr = (
        asset_returns_df["SPX"].reindex(all_dates).to_numpy(dtype=np.float64)
        if "SPX" in asset_returns_df.columns
        else np.full(n_dates, np.nan, dtype=np.float64)
    )
    ndx_arr = (
        asset_returns_df["NDX"].reindex(all_dates).to_numpy(dtype=np.float64)
        if "NDX" in asset_returns_df.columns
        else np.full(n_dates, np.nan, dtype=np.float64)
    )
    rsp_arr = (
        asset_returns_df["RSP"].reindex(all_dates).to_numpy(dtype=np.float64)
        if "RSP" in asset_returns_df.columns
        else np.full(n_dates, np.nan, dtype=np.float64)
    )

    # Pré-extração de preços para breadth (BR_MA63, BR_MA200) apenas das cestas centrais
    central_price_cols: list[str] = sorted(
        {
            str(m)
            for bid in central_list
            for m in basket_members.get(bid, [])
            if (eligible_tickers is None or str(m) in eligible_tickers) and str(m) in prices_df.columns
        }
    )
    px_col_idx = {t: i for i, t in enumerate(central_price_cols)}
    px_mat = (
        prices_df[central_price_cols].reindex(all_dates).to_numpy(dtype=np.float64)
        if central_price_cols
        else np.empty((n_dates, 0), dtype=np.float64)
    )
    px_valid = np.isfinite(px_mat) & (px_mat > 0.0)
    px_first_valid = np.full(len(central_price_cols), n_dates + 1, dtype=np.int64)
    for ci in range(len(central_price_cols)):
        nz = np.flatnonzero(px_valid[:, ci])
        if nz.size > 0:
            px_first_valid[ci] = int(nz[0])

    # Somas prefixadas de preços válidos para cálculo O(1) de média móvel 63d e 200d (sem interpolação)
    px_zero = np.where(px_valid, px_mat, 0.0)
    px_csum = np.vstack([np.zeros((1, len(central_price_cols)), dtype=np.float64), np.cumsum(px_zero, axis=0)])
    px_ccnt = np.vstack(
        [np.zeros((1, len(central_price_cols)), dtype=np.int64), np.cumsum(px_valid.astype(np.int64), axis=0)]
    )

    central_member_cidxs: dict[str, list[int]] = {
        bid: [
            px_col_idx[str(m)]
            for m in basket_members.get(bid, [])
            if str(m) in px_col_idx
        ]
        for bid in central_list
    }

    for out_i, pos in enumerate(eval_positions):
        s21 = max(0, pos - 21 + 1)
        s63 = max(0, pos - 63 + 1)
        s126 = max(0, pos - 126 + 1)
        s200 = max(0, pos - 200 + 1)

        # 1. RET_63 para todas as 12 cestas -> DISP63 (S5)
        ret63_vals: list[float] = []
        for j in range(len(all_b_list)):
            sl = b_ret_mat[s63 : pos + 1, j]
            fin = sl[np.isfinite(sl)]
            if fin.size >= _MIN_63:
                r63 = _cum_return(fin)
                ret63_arr[out_i, j] = r63
                ret63_vals.append(r63)

        if len(ret63_vals) >= C_MIN_BASKETS:
            disp63 = float(np.std(np.asarray(ret63_vals, dtype=np.float64), ddof=1))
        else:
            disp63 = float("nan")

        # 2. Variáveis sobre cestas centrais: VOL_21, DD_CUR_126, BR_MA63, BR_MA200, IR_63_SPX
        vol21_vals: list[float] = []
        depth_vals: list[float] = []
        br63_vals: list[float] = []
        br200_vals: list[float] = []
        irspx_vals: list[float] = []
        valid_corr_cols: list[int] = []

        spx_win = spx_arr[s63 : pos + 1]

        for bid, j in zip(central_list, central_indices):
            # VOL_21
            sl21 = b_ret_mat[s21 : pos + 1, j]
            fin21 = sl21[np.isfinite(sl21)]
            if fin21.size >= _MIN_21:
                vol21_vals.append(float(np.std(fin21, ddof=1) * ANNUALIZATION_SQRT))

            # DD_CUR_126 -> DEPTH_C = median(-DD_CUR_126)
            sl126 = b_ret_mat[s126 : pos + 1, j]
            if np.isfinite(b_ret_mat[pos, j]):
                fin126 = sl126[np.isfinite(sl126)]
                if fin126.size >= _MIN_126:
                    depth_vals.append(-_dd_cur_from_valid(fin126))

            # IR_63_SPX e elegibilidade para M5 correlação 63d
            sl63 = b_ret_mat[s63 : pos + 1, j]
            n63_b = int(np.isfinite(sl63).sum())
            if n63_b >= _MIN_63:
                valid_corr_cols.append(j)

            both_mask = np.isfinite(sl63) & np.isfinite(spx_win)
            if int(both_mask.sum()) >= _MIN_63:
                active = sl63[both_mask] - spx_win[both_mask]
                sd = float(np.std(active, ddof=1))
                if sd > 1e-15:
                    irspx_vals.append((float(np.mean(active)) / sd) * ANNUALIZATION_SQRT)

            # BR_MA63 e BR_MA200 (somente ativos elegíveis já listados até pos)
            cidxs = central_member_cidxs[bid]
            active_cidxs = [ci for ci in cidxs if px_first_valid[ci] <= pos]
            n_exp_t = len(active_cidxs)
            if n_exp_t > 0:
                floor_t = min_valid_assets_floor(n_exp_t)

                # BR_MA63
                above63 = 0
                den63 = 0
                for ci in active_cidxs:
                    if not px_valid[pos, ci]:
                        continue
                    cnt = int(px_ccnt[pos + 1, ci] - px_ccnt[s63, ci])
                    if cnt < _MIN_63:
                        continue
                    den63 += 1
                    ma_val = float(px_csum[pos + 1, ci] - px_csum[s63, ci]) / float(cnt)
                    if float(px_mat[pos, ci]) > ma_val:
                        above63 += 1
                if den63 >= floor_t:
                    br63_vals.append(float(above63 / den63))

                # BR_MA200
                above200 = 0
                den200 = 0
                for ci in active_cidxs:
                    if not px_valid[pos, ci]:
                        continue
                    cnt = int(px_ccnt[pos + 1, ci] - px_ccnt[s200, ci])
                    if cnt < _MIN_200:
                        continue
                    den200 += 1
                    ma_val = float(px_csum[pos + 1, ci] - px_csum[s200, ci]) / float(cnt)
                    if float(px_mat[pos, ci]) > ma_val:
                        above200 += 1
                if den200 >= floor_t:
                    br200_vals.append(float(above200 / den200))

        # 3. M5 CORR_C (Pearson 63d entre cestas centrais válidas)
        corr_c = float("nan")
        if len(valid_corr_cols) >= C_MIN_CENTRAL:
            sub63 = b_ret_mat[s63 : pos + 1, valid_corr_cols]
            pair_corrs: list[float] = []
            k_c = len(valid_corr_cols)
            for i in range(k_c):
                xi = sub63[:, i]
                fi = np.isfinite(xi)
                for j2 in range(i + 1, k_c):
                    xj = sub63[:, j2]
                    mask = fi & np.isfinite(xj)
                    if int(mask.sum()) < _MIN_63:
                        continue
                    xv = xi[mask]
                    yv = xj[mask]
                    sx = float(np.std(xv, ddof=1))
                    sy = float(np.std(yv, ddof=1))
                    if sx <= 0.0 or sy <= 0.0:
                        continue
                    c = float(np.corrcoef(xv, yv)[0, 1])
                    if math.isfinite(c):
                        pair_corrs.append(c)
            if pair_corrs:
                corr_c = float(np.mean(pair_corrs))

        # 4. S6 SPREAD63 = C_{NDX,63} - C_{RSP,63}
        ndx_fin = ndx_arr[s63 : pos + 1]
        ndx_fin = ndx_fin[np.isfinite(ndx_fin)]
        rsp_fin = rsp_arr[s63 : pos + 1]
        rsp_fin = rsp_fin[np.isfinite(rsp_fin)]
        if ndx_fin.size >= _MIN_63 and rsp_fin.size >= _MIN_63:
            spread63 = _cum_return(ndx_fin) - _cum_return(rsp_fin)
        else:
            spread63 = float("nan")

        state_arr[out_i, 0] = _median_with_min(vol21_vals, C_MIN_CENTRAL)
        state_arr[out_i, 1] = corr_c
        state_arr[out_i, 2] = _median_with_min(br63_vals, C_MIN_CENTRAL)
        state_arr[out_i, 3] = _median_with_min(br200_vals, C_MIN_CENTRAL)
        state_arr[out_i, 4] = _median_with_min(depth_vals, C_MIN_CENTRAL)
        state_arr[out_i, 5] = disp63
        state_arr[out_i, 6] = spread63
        state_arr[out_i, 7] = _median_with_min(irspx_vals, C_MIN_CENTRAL)

    state_df = pd.DataFrame(
        state_arr,
        index=pd.Index(out_dates, name="asof_date"),
        columns=list(REGIME_STATE_VARS),
    )
    ret63_df = pd.DataFrame(
        ret63_arr,
        index=pd.Index(out_dates, name="asof_date"),
        columns=all_b_list,
    )
    return state_df, ret63_df


def state_row_to_dict(row: Mapping[str, Any]) -> dict[str, float | None]:
    """Converte uma linha de estado (Series ou dict) para dict serializável (NaN -> None)."""
    out: dict[str, float | None] = {}
    for k in REGIME_STATE_VARS:
        v = row.get(k)
        if v is None:
            out[k] = None
        else:
            fv = float(v)
            out[k] = fv if math.isfinite(fv) else None
    return out
