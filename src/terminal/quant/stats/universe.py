"""Separação de escopos (DESCRIPTIVE vs VALIDATED), costura sem ffill e universo constante t ∩ (t-1)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Mapping, Sequence

import numpy as np
import pandas as pd

from terminal.quant.contracts import (
    C_MIN_ASSET_RATIO,
    C_MIN_ASSETS_CAP,
    C_MIN_CENTRAL,
)


@dataclass
class BasketReturnBundle:
    """Retornos EW das cestas sob universo constante t ∩ (t-1) e metadados de cobertura diária."""

    returns: pd.DataFrame
    n_valid: pd.DataFrame
    n_expected: pd.DataFrame


def min_valid_assets_floor(n_elig: int) -> int:
    """Piso mínimo de ativos válidos por cesta (§3.1 SPEC_QUANT.md):
    ``max(min(2, N_b_elig), ceil(0.6 * N_b_elig))``.
    """
    if n_elig <= 0:
        return 1
    return max(min(C_MIN_ASSETS_CAP, n_elig), math.ceil(C_MIN_ASSET_RATIO * n_elig))


def build_stitched_prices(
    *,
    layer_a_prices: pd.DataFrame,
    desc_prices: pd.DataFrame,
    calendar: Sequence[str],
    validated_start: str | None,
    tickers: Sequence[str] | None = None,
) -> pd.DataFrame:
    """Constrói matriz de preços costurada no calendário SPX **sem forward-fill**.

    - Datas ``< validated_start`` vêm exclusivamente de ``desc_prices`` (``quant_price_raw DESCRIPTIVE``).
    - Datas ``>= validated_start`` vêm exclusivamente de ``layer_a_prices`` (Camada A).
    - Ativo sem close numa data permanece ``NaN``.
    """
    cal_list = list(calendar)
    if not cal_list:
        return pd.DataFrame()

    if tickers is not None:
        all_cols = list(tickers)
    else:
        col_set: set[str] = set()
        if layer_a_prices is not None and not layer_a_prices.empty:
            col_set.update(str(c) for c in layer_a_prices.columns)
        if desc_prices is not None and not desc_prices.empty:
            col_set.update(str(c) for c in desc_prices.columns)
        all_cols = sorted(col_set)

    stitched = pd.DataFrame(np.nan, index=pd.Index(cal_list, name="trade_date"), columns=all_cols, dtype=float)

    if desc_prices is not None and not desc_prices.empty:
        desc_dates = [d for d in cal_list if validated_start is None or d < validated_start]
        if desc_dates:
            common_desc_dates = [d for d in desc_dates if d in desc_prices.index]
            common_desc_cols = [c for c in all_cols if c in desc_prices.columns]
            if common_desc_dates and common_desc_cols:
                stitched.loc[common_desc_dates, common_desc_cols] = (
                    desc_prices.loc[common_desc_dates, common_desc_cols].astype(float)
                )

    if layer_a_prices is not None and not layer_a_prices.empty:
        val_dates = [d for d in cal_list if validated_start is None or d >= validated_start]
        if val_dates:
            common_val_dates = [d for d in val_dates if d in layer_a_prices.index]
            common_val_cols = [c for c in all_cols if c in layer_a_prices.columns]
            if common_val_dates and common_val_cols:
                stitched.loc[common_val_dates, common_val_cols] = (
                    layer_a_prices.loc[common_val_dates, common_val_cols].astype(float)
                )

    # Garante que preços <= 0 ou não-finitos virem NaN
    arr = stitched.to_numpy(dtype=float, copy=True)
    invalid = (~np.isfinite(arr)) | (arr <= 0.0)
    arr[invalid] = np.nan
    return pd.DataFrame(arr, index=stitched.index, columns=stitched.columns)


def compute_simple_returns(prices_df: pd.DataFrame) -> pd.DataFrame:
    """Retorno simples diário sob universo constante ``t ∩ (t-1)`` (sem forward-fill).

    O retorno ``r_{i,t}`` existe somente se ``close_{i,t}`` e ``close_{i,t-1}`` existem e são ``> 0``.
    """
    if prices_df.empty:
        return pd.DataFrame(index=prices_df.index, columns=prices_df.columns, dtype=float)
    prev = prices_df.shift(1)
    valid = prices_df.notna() & prev.notna() & (prices_df > 0.0) & (prev > 0.0)
    rets = pd.DataFrame(np.nan, index=prices_df.index, columns=prices_df.columns, dtype=float)
    rets = rets.where(~valid, (prices_df / prev) - 1.0)
    return rets


def compute_basket_returns(
    prices_df: pd.DataFrame,
    basket_members: Mapping[str, Sequence[str]],
    *,
    eligible_tickers: set[str] | frozenset[str] | None = None,
) -> BasketReturnBundle:
    """Calcula retornos EW diários por cesta sob ``t ∩ (t-1)``, sem retroagir pesos de IPO/spin-off.

    Para cada cesta ``b`` e pregão ``t``:
    - Considera apenas membros elegíveis (``eligible_tickers``, quando informado) que já tinham
      primeiro pregão válido ``<= t-1`` (IPOs/spin-offs entram somente a partir de seu 1º retorno válido).
    - ``R_{b,t}`` é válido sse ``|V_{b,t}| >= max(min(2, N_{b,elig}(t)), ceil(0.6 * N_{b,elig}(t)))``.
    """
    dates = list(prices_df.index)
    basket_ids = sorted(basket_members.keys())
    ret_out = pd.DataFrame(np.nan, index=prices_df.index, columns=basket_ids, dtype=float)
    n_valid_out = pd.DataFrame(0, index=prices_df.index, columns=basket_ids, dtype=int)
    n_exp_out = pd.DataFrame(0, index=prices_df.index, columns=basket_ids, dtype=int)

    if len(dates) == 0:
        return BasketReturnBundle(returns=ret_out, n_valid=n_valid_out, n_expected=n_exp_out)

    asset_rets = compute_simple_returns(prices_df)

    # Primeiro pregão válido de cada ticker (para não contar ativo pré-IPO em N_b_elig)
    first_valid_pos: dict[str, int] = {}
    for col in prices_df.columns:
        valid_mask = prices_df[col].notna().to_numpy()
        if valid_mask.any():
            first_valid_pos[str(col)] = int(np.argmax(valid_mask))

    for bid in basket_ids:
        members = [str(m) for m in basket_members[bid]]
        elig_members = [
            m
            for m in members
            if (eligible_tickers is None or m in eligible_tickers) and m in first_valid_pos
        ]
        if not elig_members:
            continue

        sub_rets = asset_rets[elig_members].to_numpy(dtype=float)
        starts = np.array([first_valid_pos[m] for m in elig_members], dtype=int)

        b_rets = np.full(len(dates), np.nan, dtype=float)
        b_nval = np.zeros(len(dates), dtype=int)
        b_nexp = np.zeros(len(dates), dtype=int)

        for pos in range(1, len(dates)):
            # Ativo já listado em t-1 (pode gerar retorno em t; sem retroagir antes do IPO)
            active_mask = starts <= (pos - 1)
            n_elig_t = int(active_mask.sum())
            b_nexp[pos] = n_elig_t
            if n_elig_t <= 0:
                continue

            row_vals = sub_rets[pos, active_mask]
            finite_vals = row_vals[np.isfinite(row_vals)]
            n_val_t = int(len(finite_vals))
            b_nval[pos] = n_val_t

            floor_t = min_valid_assets_floor(n_elig_t)
            if n_val_t >= floor_t:
                b_rets[pos] = float(np.mean(finite_vals))

        ret_out[bid] = b_rets
        n_valid_out[bid] = b_nval
        n_exp_out[bid] = b_nexp

    return BasketReturnBundle(returns=ret_out, n_valid=n_valid_out, n_expected=n_exp_out)


def compute_central_ew_returns(
    basket_returns_df: pd.DataFrame,
    central_baskets: Sequence[str],
) -> pd.Series:
    """Série ``CENTRAL_EW``: média simples de ``R_{b,t}`` sobre cestas centrais válidas (>= C_MIN_CENTRAL)."""
    cols = [c for c in central_baskets if c in basket_returns_df.columns]
    if len(cols) < C_MIN_CENTRAL or basket_returns_df.empty:
        return pd.Series(np.nan, index=basket_returns_df.index, dtype=float, name="CENTRAL_EW")

    sub = basket_returns_df[cols]
    counts = sub.notna().sum(axis=1)
    means = sub.mean(axis=1, skipna=True)
    return means.where(counts >= C_MIN_CENTRAL, np.nan).rename("CENTRAL_EW")


def window_crosses_seam(
    window_dates: Sequence[str],
    validated_start: str | None,
    history_scope: str,
) -> int:
    """Retorna ``1`` se uma janela de cálculo em ``VALIDATED`` cruza ``validated_start`` para trás."""
    if history_scope != "VALIDATED" or validated_start is None or not window_dates:
        return 0
    return 1 if any(d < validated_start for d in window_dates) else 0
