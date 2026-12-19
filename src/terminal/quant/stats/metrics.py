"""Camada 1 — Métricas diagnósticas fixas M1–M5 e variáveis de estado S1–S7 (§3.3 SPEC_QUANT.md).

Sem interpolação: janelas abaixo de ``ceil(C_MIN_WINDOW_COV * W)`` produzem
``value = None, status = 'INSUFICIENTE'``.
Variantes ``_252`` (``DD_CUR_252``, ``MDD_WIN_252``) são emitidas exclusivamente em ``DESCRIPTIVE``.
"""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

from terminal.quant.contracts import (
    CALC_VERSION,
    C_MIN_BASKETS,
    C_MIN_CENTRAL,
    C_MIN_WINDOW_COV,
    compute_row_sha256,
)
from terminal.quant.stats.universe import min_valid_assets_floor, window_crosses_seam

ANNUALIZATION_SQRT = math.sqrt(252.0)


def _cum_return(valid_rets: np.ndarray) -> float:
    return float(np.prod(1.0 + valid_rets) - 1.0)


def _ann_vol(valid_rets: np.ndarray) -> float:
    return float(np.std(valid_rets, ddof=1) * ANNUALIZATION_SQRT)


def _drawdown_window(rets_slice: pd.Series) -> tuple[float | None, float | None, int]:
    """Calcula ``(DD_CUR_W, MDD_WIN_W, n_valid)`` sobre os retornos de uma janela de tamanho W."""
    if rets_slice.empty:
        return None, None, 0
    valid = rets_slice.dropna().to_numpy(dtype=np.float64)
    n_valid = int(valid.shape[0])
    if n_valid == 0:
        return None, None, 0
    # Índice acumulado da janela começando em 1.0 antes do 1º retorno da janela
    idx_curve = np.concatenate(([1.0], np.cumprod(1.0 + valid)))
    running_peaks = np.maximum.accumulate(idx_curve)
    dd_series = (idx_curve / running_peaks) - 1.0
    # Ignora o ponto inicial sintético 1.0 apenas para DD_CUR (usa o ponto final)
    dd_cur = float(dd_series[-1])
    mdd_win = float(np.min(dd_series[1:]))
    return dd_cur, mdd_win, n_valid


def _compute_breadth(
    *,
    prices_df: pd.DataFrame,
    window_dates: Sequence[str],
    members: Sequence[str],
    eligible_tickers: set[str] | frozenset[str] | None,
    window_len: int,
) -> tuple[float | None, int, int]:
    """M2 — Breadth interno: % de ativos elegíveis com ``close(asof) > mean(W)``."""
    elig_members = [
        m
        for m in members
        if (eligible_tickers is None or m in eligible_tickers) and m in prices_df.columns
    ]
    n_expected = len(elig_members)
    if n_expected == 0 or not window_dates:
        return None, 0, n_expected

    asof_dt = window_dates[-1]
    min_asset_days = math.ceil(C_MIN_WINDOW_COV * window_len)
    sub = prices_df.loc[list(window_dates), elig_members]

    above_count = 0
    valid_den = 0
    for ticker in elig_members:
        s = sub[ticker].dropna()
        if asof_dt not in s.index or len(s) < min_asset_days:
            continue
        valid_den += 1
        close_now = float(s.loc[asof_dt])
        ma_val = float(s.mean())
        if close_now > ma_val:
            above_count += 1

    floor = min_valid_assets_floor(n_expected)
    if valid_den < floor:
        return None, valid_den, n_expected
    return float(above_count / valid_den), valid_den, n_expected


def _compute_ir_te(
    basket_slice: pd.Series,
    ref_slice: pd.Series,
    window_len: int,
) -> tuple[float | None, float | None, int]:
    """M4 — Information Ratio e Tracking Error anualizados em janela ``window_len`` (63d)."""
    min_req = math.ceil(C_MIN_WINDOW_COV * window_len)
    aligned = pd.concat([basket_slice.rename("b"), ref_slice.rename("r")], axis=1).dropna(how="any")
    n_valid = int(len(aligned))
    if n_valid < min_req:
        return None, None, n_valid

    active = (aligned["b"] - aligned["r"]).to_numpy(dtype=np.float64)
    sd = float(np.std(active, ddof=1))
    te = sd * ANNUALIZATION_SQRT
    if sd <= 1e-15:
        return None, 0.0, n_valid
    ir = (float(np.mean(active)) / sd) * ANNUALIZATION_SQRT
    return ir, te, n_valid


def _pairwise_mean_corr(
    basket_returns_df: pd.DataFrame,
    window_dates: Sequence[str],
    central_baskets: Sequence[str],
    *,
    method: str,
    window_len: int = 63,
) -> tuple[float | None, int]:
    """M5 — Média dos pares fora da diagonal de correlação (Pearson ou Spearman) em ``window_len``."""
    min_req = math.ceil(C_MIN_WINDOW_COV * window_len)
    cols = [c for c in central_baskets if c in basket_returns_df.columns]
    if not cols or not window_dates:
        return None, 0

    sub = basket_returns_df.loc[list(window_dates), cols]
    valid_cols = [c for c in cols if int(sub[c].notna().sum()) >= min_req]
    n_baskets = len(valid_cols)
    if n_baskets < C_MIN_CENTRAL:
        return None, n_baskets

    pair_corrs: list[float] = []
    for i in range(n_baskets):
        for j in range(i + 1, n_baskets):
            pair = sub[[valid_cols[i], valid_cols[j]]].dropna(how="any")
            if len(pair) < min_req:
                continue
            x = pair.iloc[:, 0]
            y = pair.iloc[:, 1]
            if method == "spearman":
                x = x.rank(method="average")
                y = y.rank(method="average")
            xv = x.to_numpy(dtype=np.float64)
            yv = y.to_numpy(dtype=np.float64)
            sx = float(np.std(xv, ddof=1))
            sy = float(np.std(yv, ddof=1))
            if sx <= 0.0 or sy <= 0.0:
                continue
            c = float(np.corrcoef(xv, yv)[0, 1])
            if math.isfinite(c):
                pair_corrs.append(c)

    if not pair_corrs:
        return None, n_baskets
    return float(np.mean(pair_corrs)), n_baskets


def _make_basket_metric_row(
    *,
    asof_date: str,
    basket_id: str,
    metric_code: str,
    history_scope: str,
    value: float | None,
    n_valid: int,
    n_expected: int,
    seam_flag: int,
) -> dict[str, Any]:
    clean_val = float(value) if (value is not None and math.isfinite(float(value))) else None
    status = "OK" if clean_val is not None else "INSUFICIENTE"
    semantic = {
        "asof_date": asof_date,
        "basket_id": basket_id,
        "metric_code": metric_code,
        "history_scope": history_scope,
        "value": clean_val,
        "n_valid": int(n_valid),
        "n_expected": int(n_expected),
        "status": status,
        "seam_flag": int(seam_flag),
        "calc_version": CALC_VERSION,
    }
    return {**semantic, "row_sha256": compute_row_sha256(semantic)}


def _make_cross_metric_row(
    *,
    asof_date: str,
    metric_code: str,
    horizon: int,
    scope_key: str,
    history_scope: str,
    value: float | None,
    n_baskets: int,
) -> dict[str, Any]:
    clean_val = float(value) if (value is not None and math.isfinite(float(value))) else None
    status = "OK" if clean_val is not None else "INSUFICIENTE"
    semantic = {
        "asof_date": asof_date,
        "metric_code": metric_code,
        "horizon": int(horizon),
        "scope_key": scope_key,
        "history_scope": history_scope,
        "value": clean_val,
        "n_baskets": int(n_baskets),
        "status": status,
        "calc_version": CALC_VERSION,
    }
    return {**semantic, "row_sha256": compute_row_sha256(semantic)}


def _safe_median(vals: Sequence[float | None]) -> float | None:
    clean = [float(v) for v in vals if v is not None and math.isfinite(float(v))]
    if not clean:
        return None
    return float(np.median(clean))


def compute_layer1_metrics(
    *,
    asof_date: str,
    history_scope: str,
    prices_df: pd.DataFrame,
    asset_returns_df: pd.DataFrame,
    basket_returns_df: pd.DataFrame,
    basket_members: Mapping[str, Sequence[str]],
    all_baskets: Sequence[str],
    central_baskets: Sequence[str],
    eligible_tickers: set[str] | frozenset[str] | None,
    validated_start: str | None,
    filter_basket: str | None = None,
) -> dict[str, Any]:
    """Computa todas as métricas M1–M5 para ``asof_date`` e ``history_scope`` (+ variáveis S1–S7)."""
    scope_u = history_scope.upper()
    if scope_u not in ("VALIDATED", "DESCRIPTIVE"):
        raise ValueError(f"history_scope inválido: {history_scope!r}")

    cal_asof = [str(d) for d in prices_df.index if str(d) <= asof_date]
    if not cal_asof or cal_asof[-1] != asof_date:
        raise ValueError(f"Data asof {asof_date} não encontrada no calendário de preços.")

    def _window_dates(w: int) -> list[str]:
        return cal_asof[-w:] if len(cal_asof) >= w else list(cal_asof)

    def _seam_for(w: int) -> int:
        # Lookback de retornos de tamanho W precisa do preço em t-W (um pregão antes do 1º retorno)
        needed = cal_asof[-(w + 1) :] if len(cal_asof) >= (w + 1) else list(cal_asof)
        return window_crosses_seam(needed, validated_start, scope_u)

    def _seam_price_for(w: int) -> int:
        return window_crosses_seam(_window_dates(w), validated_start, scope_u)

    win21 = _window_dates(21)
    win63 = _window_dates(63)
    win126 = _window_dates(126)
    win200 = _window_dates(200)
    win252 = _window_dates(252)

    spx_63 = asset_returns_df["SPX"].reindex(win63) if "SPX" in asset_returns_df.columns else pd.Series(dtype=float)
    rsp_63 = asset_returns_df["RSP"].reindex(win63) if "RSP" in asset_returns_df.columns else pd.Series(dtype=float)
    ndx_63 = asset_returns_df["NDX"].reindex(win63) if "NDX" in asset_returns_df.columns else pd.Series(dtype=float)

    target_baskets = [filter_basket] if filter_basket else sorted(all_baskets)
    basket_rows: list[dict[str, Any]] = []
    metric_lookup: dict[str, dict[str, float | None]] = {}

    for bid in sorted(all_baskets):
        b_metrics: dict[str, float | None] = {}
        b_series = (
            basket_returns_df[bid]
            if bid in basket_returns_df.columns
            else pd.Series(np.nan, index=prices_df.index, dtype=float)
        )

        # RET_21, VOL_21
        r21_slice = b_series.reindex(win21).dropna().to_numpy(dtype=np.float64)
        n21 = int(len(r21_slice))
        min21 = math.ceil(C_MIN_WINDOW_COV * 21)
        ret21 = _cum_return(r21_slice) if n21 >= min21 else None
        vol21 = _ann_vol(r21_slice) if n21 >= min21 else None
        seam21 = _seam_for(21)

        # RET_63, VOL_63
        r63_slice = b_series.reindex(win63).dropna().to_numpy(dtype=np.float64)
        n63 = int(len(r63_slice))
        min63 = math.ceil(C_MIN_WINDOW_COV * 63)
        ret63 = _cum_return(r63_slice) if n63 >= min63 else None
        vol63 = _ann_vol(r63_slice) if n63 >= min63 else None
        seam63 = _seam_for(63)

        # DD_CUR_126, MDD_WIN_126
        min126 = math.ceil(C_MIN_WINDOW_COV * 126)
        dd126, mdd126, n126 = _drawdown_window(b_series.reindex(win126))
        if n126 < min126 or pd.isna(b_series.loc[asof_date]):
            dd126, mdd126 = None, None
        seam126 = _seam_for(126)

        # BR_MA63, BR_MA200
        members = basket_members.get(bid, [])
        br63, n_br63, exp_br63 = _compute_breadth(
            prices_df=prices_df,
            window_dates=win63,
            members=members,
            eligible_tickers=eligible_tickers,
            window_len=63,
        )
        br200, n_br200, exp_br200 = _compute_breadth(
            prices_df=prices_df,
            window_dates=win200,
            members=members,
            eligible_tickers=eligible_tickers,
            window_len=200,
        )
        seam_br63 = _seam_price_for(63)
        seam_br200 = _seam_price_for(200)

        # IR_63 / TE_63 vs SPX e RSP
        ir_spx, te_spx, n_ir_spx = _compute_ir_te(b_series.reindex(win63), spx_63, 63)
        ir_rsp, te_rsp, n_ir_rsp = _compute_ir_te(b_series.reindex(win63), rsp_63, 63)

        b_metrics.update(
            {
                "RET_21": ret21,
                "RET_63": ret63,
                "VOL_21": vol21,
                "VOL_63": vol63,
                "DD_CUR_126": dd126,
                "MDD_WIN_126": mdd126,
                "BR_MA63": br63,
                "BR_MA200": br200,
                "IR_63_SPX": ir_spx,
                "IR_63_RSP": ir_rsp,
                "TE_63_SPX": te_spx,
                "TE_63_RSP": te_rsp,
            }
        )

        spec_rows = [
            ("RET_21", ret21, n21, 21, seam21),
            ("RET_63", ret63, n63, 63, seam63),
            ("VOL_21", vol21, n21, 21, seam21),
            ("VOL_63", vol63, n63, 63, seam63),
            ("DD_CUR_126", dd126, n126, 126, seam126),
            ("MDD_WIN_126", mdd126, n126, 126, seam126),
            ("BR_MA63", br63, n_br63, exp_br63, seam_br63),
            ("BR_MA200", br200, n_br200, exp_br200, seam_br200),
            ("IR_63_SPX", ir_spx, n_ir_spx, 63, seam63),
            ("IR_63_RSP", ir_rsp, n_ir_rsp, 63, seam63),
            ("TE_63_SPX", te_spx, n_ir_spx, 63, seam63),
            ("TE_63_RSP", te_rsp, n_ir_rsp, 63, seam63),
        ]

        if scope_u == "DESCRIPTIVE":
            min252 = math.ceil(C_MIN_WINDOW_COV * 252)
            dd252, mdd252, n252 = _drawdown_window(b_series.reindex(win252))
            if n252 < min252 or pd.isna(b_series.loc[asof_date]):
                dd252, mdd252 = None, None
            b_metrics["DD_CUR_252"] = dd252
            b_metrics["MDD_WIN_252"] = mdd252
            spec_rows.extend(
                [
                    ("DD_CUR_252", dd252, n252, 252, 0),
                    ("MDD_WIN_252", mdd252, n252, 252, 0),
                ]
            )

        metric_lookup[bid] = b_metrics

        if bid in target_baskets:
            for mcode, mval, nval, nexp, sflag in spec_rows:
                basket_rows.append(
                    _make_basket_metric_row(
                        asof_date=asof_date,
                        basket_id=bid,
                        metric_code=mcode,
                        history_scope=scope_u,
                        value=mval,
                        n_valid=nval,
                        n_expected=nexp,
                        seam_flag=sflag,
                    )
                )

    # M1: Dispersão cross-sectional (H = 21, 63 sobre ALL12)
    cross_rows: list[dict[str, Any]] = []
    cross_summary: dict[str, float | None] = {}
    for h, mkey in ((21, "RET_21"), (63, "RET_63")):
        vals = [
            float(metric_lookup[b][mkey])
            for b in all_baskets
            if metric_lookup[b][mkey] is not None and math.isfinite(float(metric_lookup[b][mkey]))
        ]
        n_b = len(vals)
        if n_b >= C_MIN_BASKETS:
            arr = np.asarray(vals, dtype=np.float64)
            disp_std = float(np.std(arr, ddof=1))
            q75, q25 = np.percentile(arr, [75, 25], method="linear")
            disp_iqr = float(q75 - q25)
        else:
            disp_std, disp_iqr = None, None

        cross_summary[f"DISP_STD_{h}"] = disp_std
        cross_summary[f"DISP_IQR_{h}"] = disp_iqr
        cross_rows.append(
            _make_cross_metric_row(
                asof_date=asof_date,
                metric_code="DISP_STD",
                horizon=h,
                scope_key="ALL12",
                history_scope=scope_u,
                value=disp_std,
                n_baskets=n_b,
            )
        )
        cross_rows.append(
            _make_cross_metric_row(
                asof_date=asof_date,
                metric_code="DISP_IQR",
                horizon=h,
                scope_key="ALL12",
                history_scope=scope_u,
                value=disp_iqr,
                n_baskets=n_b,
            )
        )

    # M5: Correlação pairwise entre cestas centrais (63d, Pearson e Spearman)
    corr_p, n_cp = _pairwise_mean_corr(
        basket_returns_df, win63, central_baskets, method="pearson", window_len=63
    )
    corr_s, n_cs = _pairwise_mean_corr(
        basket_returns_df, win63, central_baskets, method="spearman", window_len=63
    )
    cross_summary["CORR_PEARSON_63"] = corr_p
    cross_summary["CORR_SPEARMAN_63"] = corr_s

    cross_rows.append(
        _make_cross_metric_row(
            asof_date=asof_date,
            metric_code="CORR_PEARSON",
            horizon=63,
            scope_key="CENTRAL",
            history_scope=scope_u,
            value=corr_p,
            n_baskets=n_cp,
        )
    )
    cross_rows.append(
        _make_cross_metric_row(
            asof_date=asof_date,
            metric_code="CORR_SPEARMAN",
            horizon=63,
            scope_key="CENTRAL",
            history_scope=scope_u,
            value=corr_s,
            n_baskets=n_cs,
        )
    )

    # Variáveis de estado S1–S7 (§3.4, apenas diagnósticas no Bloco 4A)
    ndx_valid = ndx_63.dropna().to_numpy(dtype=np.float64)
    rsp_valid = rsp_63.dropna().to_numpy(dtype=np.float64)
    min63_req = math.ceil(C_MIN_WINDOW_COV * 63)
    if len(ndx_valid) >= min63_req and len(rsp_valid) >= min63_req:
        spread63: float | None = _cum_return(ndx_valid) - _cum_return(rsp_valid)
    else:
        spread63 = None

    state_vars = {
        "S1_VOL_C": _safe_median([metric_lookup[b]["VOL_21"] for b in central_baskets]),
        "S2_CORR_C": corr_p,
        "S3_BR63_C": _safe_median([metric_lookup[b]["BR_MA63"] for b in central_baskets]),
        "S3_BR200_C": _safe_median([metric_lookup[b]["BR_MA200"] for b in central_baskets]),
        "S4_DEPTH_C": _safe_median(
            [-float(metric_lookup[b]["DD_CUR_126"]) for b in central_baskets if metric_lookup[b]["DD_CUR_126"] is not None]
        ),
        "S5_DISP63": cross_summary["DISP_STD_63"],
        "S6_SPREAD63": spread63,
        "S7_IRSPX_C": _safe_median([metric_lookup[b]["IR_63_SPX"] for b in central_baskets]),
    }

    # Verifica se há cobertura insuficiente (exceto IR_63_RSP de CTRL_SP500_EW que é 0/0 identicamente)
    has_incomplete = any(
        (r["status"] == "INSUFICIENTE" and not (r["basket_id"] == "CTRL_SP500_EW" and r["metric_code"] == "IR_63_RSP"))
        for r in basket_rows
    ) or any(r["status"] == "INSUFICIENTE" for r in cross_rows)

    return {
        "history_scope": scope_u,
        "basket_rows": basket_rows,
        "cross_rows": cross_rows if filter_basket is None else [],
        "baskets": {b: metric_lookup[b] for b in target_baskets},
        "cross": cross_summary,
        "state_vars": state_vars,
        "has_incomplete": has_incomplete,
    }
