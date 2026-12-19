"""Fatores brutos, ortogonalização Gram-Schmidt modificado (MGS), VIF e atribuição por cesta (§3.2).

Ordem imutável:
  F1 = SPX
  F2 = NDX - SPX
  F3 = RSP - SPX
  F4 = CTRL_SEMIS_EX_CESTA - NDX

Janelas fixas:
  VALIDATED   -> 126 pregões (inteiramente dentro de VALIDATED)
  DESCRIPTIVE -> 252 pregões
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

from terminal.quant.contracts import (
    CALC_VERSION,
    C_MIN_WINDOW_COV,
    FACTOR_CODES,
    FACTOR_ORDER,
    OFFDIAG_TOLERANCE,
    VIF_TOLERANCE,
    WINDOW_DESCRIPTIVE,
    WINDOW_VALIDATED,
    compute_row_sha256,
)
from terminal.quant.stats.hac import newey_west_se_alpha, newey_west_se_beta


@dataclass(frozen=True)
class OrthoResult:
    """Resultado completo da ortogonalização MGS de uma janela de fatores."""

    F_centered: np.ndarray
    E: np.ndarray
    vif_before: np.ndarray
    vif_after: np.ndarray
    cond_before: float
    cond_after: float
    max_abs_offdiag_after: float
    n_obs: int


def build_raw_factor_returns(
    asset_returns_df: pd.DataFrame,
    basket_returns_df: pd.DataFrame,
) -> pd.DataFrame:
    """Constrói os 4 fatores brutos na ordem fixa ``[F1, F2, F3, F4]``."""
    idx = asset_returns_df.index
    out = pd.DataFrame(np.nan, index=idx, columns=list(FACTOR_CODES), dtype=float)

    has_spx = "SPX" in asset_returns_df.columns
    has_ndx = "NDX" in asset_returns_df.columns
    has_rsp = "RSP" in asset_returns_df.columns
    has_semis = "CTRL_SEMIS_EX_CESTA" in basket_returns_df.columns

    if has_spx:
        out["F1"] = asset_returns_df["SPX"]
    if has_ndx and has_spx:
        out["F2"] = asset_returns_df["NDX"] - asset_returns_df["SPX"]
    if has_rsp and has_spx:
        out["F3"] = asset_returns_df["RSP"] - asset_returns_df["SPX"]
    if has_semis and has_ndx:
        semis = basket_returns_df["CTRL_SEMIS_EX_CESTA"].reindex(idx)
        out["F4"] = semis - asset_returns_df["NDX"]

    return out


def modified_gram_schmidt(F: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Ortogonalização Gram-Schmidt modificado (MGS) sobre colunas centradas pela média, sem reescalonamento.

    Retorna ``(F_centered, E)``.
    """
    arr = np.asarray(F, dtype=np.float64)
    if arr.ndim != 2 or arr.shape[1] != 4:
        raise ValueError(f"Matriz de fatores deve ter forma (n, 4); recebido {arr.shape}.")
    if arr.shape[0] < 5:
        raise ValueError(f"Amostra insuficiente para ortogonalização: n={arr.shape[0]}.")
    if not np.all(np.isfinite(arr)):
        raise ValueError("Matriz de fatores contém valores NaN ou infinitos.")

    F_c = arr - np.mean(arr, axis=0, keepdims=True)
    E = np.empty_like(F_c, dtype=np.float64)

    for k in range(4):
        ek = F_c[:, k].copy()
        for j in range(k):
            ej = E[:, j]
            denom = float(np.dot(ej, ej))
            if denom <= 0.0:
                raise RuntimeError(f"Fator degenerado (norma nula) na posição {j}.")
            proj = float(np.dot(ek, ej)) / denom
            ek = ek - proj * ej
        E[:, k] = ek

    return F_c, E


def compute_vif_and_cond(X: np.ndarray) -> tuple[np.ndarray, float, float]:
    """Calcula ``VIF_k = 1 / (1 - R_k^2)``, ``cond(corr(X))`` e ``max |offdiag corr(X)|``."""
    arr = np.asarray(X, dtype=np.float64)
    p = arr.shape[1]
    X_c = arr - np.mean(arr, axis=0, keepdims=True)

    vifs = np.empty(p, dtype=np.float64)
    for k in range(p):
        yk = X_c[:, k]
        others = np.delete(X_c, k, axis=1)
        tss = float(np.dot(yk, yk))
        if tss <= 0.0:
            raise RuntimeError(f"Variância nula no fator índice {k}.")
        beta, *_ = np.linalg.lstsq(others, yk, rcond=None)
        resid = yk - others @ beta
        rss = float(np.dot(resid, resid))
        r2 = max(0.0, min(1.0, 1.0 - (rss / tss)))
        if r2 >= 1.0:
            vifs[k] = float("inf")
        else:
            vifs[k] = 1.0 / (1.0 - r2)

    corr = np.corrcoef(X_c, rowvar=False)
    cond = float(np.linalg.cond(corr))
    offdiag = np.abs(corr - np.eye(p))
    max_offdiag = float(np.max(offdiag))
    return vifs, cond, max_offdiag


def orthogonalize_factors(F: np.ndarray) -> OrthoResult:
    """Executa MGS na ordem fixa ``[F1..F4]``, calcula VIF/cond e valida tolerâncias de contrato."""
    F_c, E = modified_gram_schmidt(F)
    vif_before, cond_before, _ = compute_vif_and_cond(F_c)
    vif_after, cond_after, max_offdiag_after = compute_vif_and_cond(E)

    max_vif_err = float(np.max(np.abs(vif_after - 1.0)))
    if not (math.isfinite(max_vif_err) and max_vif_err <= VIF_TOLERANCE):
        raise RuntimeError(
            f"Bug de implementação na ortogonalização: max |vif_after - 1| = {max_vif_err:.3e} > {VIF_TOLERANCE}."
        )
    if not (math.isfinite(max_offdiag_after) and max_offdiag_after <= OFFDIAG_TOLERANCE):
        raise RuntimeError(
            f"Bug de implementação na ortogonalização: max |offdiag corr| = {max_offdiag_after:.3e} > {OFFDIAG_TOLERANCE}."
        )

    return OrthoResult(
        F_centered=F_c,
        E=E,
        vif_before=vif_before,
        vif_after=vif_after,
        cond_before=cond_before,
        cond_after=cond_after,
        max_abs_offdiag_after=max_offdiag_after,
        n_obs=int(F.shape[0]),
    )


def regress_basket_on_ortho(
    y: np.ndarray,
    E: np.ndarray,
) -> dict[str, dict[str, float | None]]:
    """Regressão univariada de ``y`` sobre os fatores ortogonais ``E`` com ``r2_incr`` aditivo e EP-HAC."""
    y_arr = np.asarray(y, dtype=np.float64)
    E_arr = np.asarray(E, dtype=np.float64)
    n = int(y_arr.shape[0])

    alpha = float(np.mean(y_arr))
    y_c = y_arr - alpha
    tss = float(np.dot(y_c, y_c))

    betas = np.zeros(4, dtype=np.float64)
    r2_incrs = np.zeros(4, dtype=np.float64)
    for k in range(4):
        ek = E_arr[:, k]
        ee = float(np.dot(ek, ek))
        ye = float(np.dot(y_c, ek))
        betas[k] = ye / ee if ee > 0.0 else 0.0
        if tss > 0.0 and ee > 0.0:
            r2_incrs[k] = max(0.0, min(1.0, (ye * ye) / (ee * tss)))
        else:
            r2_incrs[k] = 0.0

    eps = y_arr - alpha - (E_arr @ betas)
    se_alpha = newey_west_se_alpha(eps)
    t_alpha = (alpha / se_alpha) if (math.isfinite(se_alpha) and se_alpha > 0.0) else None

    out: dict[str, dict[str, float | None]] = {
        "ALPHA": {
            "coef": alpha,
            "se_hac": se_alpha if math.isfinite(se_alpha) else None,
            "t_hac": t_alpha,
            "r2_incr": None,
        }
    }

    for k, fcode in enumerate(FACTOR_CODES):
        se_k = newey_west_se_beta(E_arr[:, k], eps)
        t_k = (float(betas[k]) / se_k) if (math.isfinite(se_k) and se_k > 0.0) else None
        out[fcode] = {
            "coef": float(betas[k]),
            "se_hac": se_k if math.isfinite(se_k) else None,
            "t_hac": t_k,
            "r2_incr": float(r2_incrs[k]),
        }

    r2_resid = max(0.0, min(1.0, 1.0 - float(np.sum(r2_incrs))))
    resid_std = float(np.std(eps, ddof=1)) if n > 1 else 0.0
    out["RESID"] = {
        "coef": resid_std,
        "se_hac": None,
        "t_hac": None,
        "r2_incr": r2_resid,
    }
    return out


def build_factor_series_rows(
    factor_returns_df: pd.DataFrame,
    *,
    validated_start: str | None,
    asof_date: str,
) -> list[dict[str, Any]]:
    """Prepara linhas para ``quant_factor_series`` até ``asof_date`` separando ``DESCRIPTIVE`` vs ``VALIDATED``.

    Datas estritamente após ``validated_start`` (onde tanto ``t`` quanto ``t-1`` pertencem à Camada A)
    recebem ``history_scope = 'VALIDATED'``; demais recebem ``'DESCRIPTIVE'``.
    """
    rows: list[dict[str, Any]] = []
    sub = factor_returns_df.loc[factor_returns_df.index <= asof_date]
    for trade_date, row in sub.iterrows():
        dt = str(trade_date)
        scope = "VALIDATED" if (validated_start is not None and dt > validated_start) else "DESCRIPTIVE"
        for fcode in FACTOR_CODES:
            val = row[fcode]
            if pd.isna(val) or not math.isfinite(float(val)):
                continue
            semantic = {
                "trade_date": dt,
                "factor_code": fcode,
                "history_scope": scope,
                "ret_raw": float(val),
                "calc_version": CALC_VERSION,
            }
            rows.append(
                {
                    **semantic,
                    "row_sha256": compute_row_sha256(semantic),
                }
            )
    return rows


def compute_factors_and_attribution(
    *,
    asof_date: str,
    scope: str,
    factor_returns_df: pd.DataFrame,
    basket_returns_df: pd.DataFrame,
    all_baskets: Sequence[str],
    validated_start: str | None,
) -> dict[str, Any]:
    """Calcula ``quant_factor_ortho`` e ``quant_basket_attribution`` para um escopo (``VALIDATED`` ou ``DESCRIPTIVE``).

    - ``VALIDATED`` exige janela de ``126`` observações inteiramente dentro de ``VALIDATED`` (``> validated_start``).
    - ``DESCRIPTIVE`` exige janela de ``252`` observações na série costurada até ``asof_date``.
    """
    scope_u = scope.upper()
    if scope_u == "VALIDATED":
        window_len = WINDOW_VALIDATED
        eligible_factors = factor_returns_df.loc[
            (factor_returns_df.index <= asof_date)
            & (factor_returns_df.index > validated_start if validated_start is not None else True)
        ]
    elif scope_u == "DESCRIPTIVE":
        window_len = WINDOW_DESCRIPTIVE
        eligible_factors = factor_returns_df.loc[factor_returns_df.index <= asof_date]
    else:
        raise ValueError(f"Escopo inválido: {scope!r}")

    complete_factors = eligible_factors[list(FACTOR_CODES)].dropna(how="any")
    min_req = math.ceil(C_MIN_WINDOW_COV * window_len)

    if len(complete_factors) < min_req:
        return {
            "scope": scope_u,
            "window_len": window_len,
            "status": "INSUFICIENTE",
            "n_obs_available": int(len(complete_factors)),
            "min_required": min_req,
            "ortho_rows": [],
            "attribution_rows": [],
            "summary": None,
        }

    win_factors = complete_factors.tail(window_len)
    win_dates = list(win_factors.index)
    F_mat = win_factors.to_numpy(dtype=np.float64)
    ortho = orthogonalize_factors(F_mat)

    ortho_rows: list[dict[str, Any]] = []
    for k, fcode in enumerate(FACTOR_CODES):
        semantic = {
            "asof_date": asof_date,
            "history_scope": scope_u,
            "window_len": window_len,
            "factor_code": fcode,
            "order_idx": FACTOR_ORDER[fcode],
            "n_obs": ortho.n_obs,
            "vif_before": float(ortho.vif_before[k]),
            "vif_after": float(ortho.vif_after[k]),
            "cond_before": float(ortho.cond_before),
            "cond_after": float(ortho.cond_after),
            "max_abs_offdiag_after": float(ortho.max_abs_offdiag_after),
            "calc_version": CALC_VERSION,
        }
        ortho_rows.append({**semantic, "row_sha256": compute_row_sha256(semantic)})

    attribution_rows: list[dict[str, Any]] = []
    basket_summaries: dict[str, Any] = {}
    has_incomplete = False

    for bid in sorted(all_baskets):
        if bid in basket_returns_df.columns:
            y_series = basket_returns_df[bid].reindex(win_dates)
            valid_mask = y_series.notna().to_numpy()
            n_obs_b = int(valid_mask.sum())
        else:
            valid_mask = np.zeros(len(win_dates), dtype=bool)
            n_obs_b = 0

        if n_obs_b < min_req:
            has_incomplete = True
            basket_summaries[bid] = {"status": "INSUFICIENTE", "n_obs": n_obs_b}
            for code in ("ALPHA", "F1", "F2", "F3", "F4", "RESID"):
                semantic = {
                    "asof_date": asof_date,
                    "basket_id": bid,
                    "history_scope": scope_u,
                    "window_len": window_len,
                    "factor_code": code,
                    "coef": None,
                    "se_hac": None,
                    "t_hac": None,
                    "r2_incr": None,
                    "n_obs": n_obs_b,
                    "status": "INSUFICIENTE",
                    "calc_version": CALC_VERSION,
                }
                attribution_rows.append({**semantic, "row_sha256": compute_row_sha256(semantic)})
            continue

        y_valid = y_series.to_numpy(dtype=np.float64)[valid_mask]
        if n_obs_b == ortho.n_obs:
            E_use = ortho.E
        else:
            # Mantém ortogonalidade exata e aditividade do R2 no subconjunto de dias válidos da cesta
            E_use = orthogonalize_factors(F_mat[valid_mask]).E

        reg = regress_basket_on_ortho(y_valid, E_use)
        basket_summaries[bid] = {
            "status": "OK",
            "n_obs": n_obs_b,
            "r2_incr": {c: round(float(reg[c]["r2_incr"]), 6) for c in ("F1", "F2", "F3", "F4", "RESID")},
            "betas": {c: round(float(reg[c]["coef"]), 6) for c in ("ALPHA", "F1", "F2", "F3", "F4")},
        }

        for code in ("ALPHA", "F1", "F2", "F3", "F4", "RESID"):
            rec = reg[code]
            semantic = {
                "asof_date": asof_date,
                "basket_id": bid,
                "history_scope": scope_u,
                "window_len": window_len,
                "factor_code": code,
                "coef": rec["coef"],
                "se_hac": rec["se_hac"],
                "t_hac": rec["t_hac"],
                "r2_incr": rec["r2_incr"],
                "n_obs": n_obs_b,
                "status": "OK",
                "calc_version": CALC_VERSION,
            }
            attribution_rows.append({**semantic, "row_sha256": compute_row_sha256(semantic)})

    return {
        "scope": scope_u,
        "window_len": window_len,
        "status": "PARTIAL" if has_incomplete else "OK",
        "n_obs": ortho.n_obs,
        "window_start": win_dates[0],
        "window_end": win_dates[-1],
        "ortho_rows": ortho_rows,
        "attribution_rows": attribution_rows,
        "summary": {
            "window_len": window_len,
            "n_obs": ortho.n_obs,
            "window_start": win_dates[0],
            "window_end": win_dates[-1],
            "cond_before": round(ortho.cond_before, 6),
            "cond_after": round(ortho.cond_after, 6),
            "max_abs_offdiag_after": ortho.max_abs_offdiag_after,
            "vif": {
                fcode: {
                    "before": round(float(ortho.vif_before[k]), 6),
                    "after": round(float(ortho.vif_after[k]), 8),
                }
                for k, fcode in enumerate(FACTOR_CODES)
            },
            "baskets": basket_summaries,
        },
    }
