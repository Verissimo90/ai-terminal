"""Erro-padrão HAC Newey-West com kernel de Bartlett (§3.2 SPEC_QUANT.md).

Nota de governança: ``t_hac`` é estritamente descritivo; nenhuma regra, limiar ou seleção depende dele.
"""

from __future__ import annotations

import math

import numpy as np


def bartlett_lags(n: int) -> int:
    """Largura de banda fixa de Newey-West: ``K = floor(4 * (n / 100)^(2/9))``."""
    if n <= 1:
        return 0
    return int(math.floor(4.0 * ((float(n) / 100.0) ** (2.0 / 9.0))))


def newey_west_variance(
    scores: np.ndarray,
    denom_sum_sq: float,
    *,
    k_lags: int | None = None,
) -> float:
    """Calcula variância HAC Newey-West (Bartlett):

    ``Var_hat = (denom_sum_sq)^(-2) * [gamma_0 + 2 * sum_{l=1..K} (1 - l/(K+1)) * gamma_l]``
    onde ``gamma_l = sum_{t=l}^{n-1} u_t * u_{t-l}``.
    """
    u = np.asarray(scores, dtype=np.float64)
    n = int(u.shape[0])
    if n == 0 or denom_sum_sq <= 0.0:
        return float("nan")

    k = bartlett_lags(n) if k_lags is None else int(k_lags)
    k = max(0, min(k, n - 1))

    gamma_0 = float(np.dot(u, u))
    s_val = gamma_0
    for lag in range(1, k + 1):
        weight = 1.0 - (lag / (k + 1.0))
        gamma_l = float(np.dot(u[lag:], u[:-lag]))
        s_val += 2.0 * weight * gamma_l

    s_val = max(0.0, s_val)
    return s_val / (denom_sum_sq * denom_sum_sq)


def newey_west_se_beta(
    e_k: np.ndarray,
    residuals: np.ndarray,
    *,
    k_lags: int | None = None,
) -> float:
    """Erro-padrão HAC de ``beta_k`` com score ``u_t = e_{k,t} * eps_t``."""
    ek = np.asarray(e_k, dtype=np.float64)
    eps = np.asarray(residuals, dtype=np.float64)
    denom = float(np.dot(ek, ek))
    if denom <= 0.0:
        return float("nan")
    var_hat = newey_west_variance(ek * eps, denom, k_lags=k_lags)
    return math.sqrt(var_hat) if math.isfinite(var_hat) and var_hat >= 0.0 else float("nan")


def newey_west_se_alpha(
    residuals: np.ndarray,
    *,
    k_lags: int | None = None,
) -> float:
    """Erro-padrão HAC do intercepto ``alpha = mean(y)`` com score ``u_t = eps_t``."""
    eps = np.asarray(residuals, dtype=np.float64)
    n = int(eps.shape[0])
    if n == 0:
        return float("nan")
    var_hat = newey_west_variance(eps, float(n), k_lags=k_lags)
    return math.sqrt(var_hat) if math.isfinite(var_hat) and var_hat >= 0.0 else float("nan")
