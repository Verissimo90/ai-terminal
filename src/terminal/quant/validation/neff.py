"""Cálculo Newey-West/Bartlett de tamanho amostral efetivo ``n_eff`` (§4.3 SPEC_QUANT.md).

Fórmula fixa:
    K = floor(4 * (n / 100)^(2/9))
    rho_k = sum_{t=k}^{n-1} (x_t - mean) * (x_{t-k} - mean) / sum_{t=0}^{n-1} (x_t - mean)^2
    denom = 1 + 2 * sum_{k=1}^{K} (1 - k / (K + 1)) * rho_k
    n_eff = n if denom <= 0 else clip(n / denom, 1, n)
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

import numpy as np

from terminal.quant.contracts import (
    NEFF_SERIES_CODES,
    REGIME_VERSION,
    compute_row_sha256,
)


@dataclass(frozen=True)
class NeffResult:
    """Resultado determinístico de ``n_eff`` (Newey-West/Bartlett) para uma série diária."""

    n: int
    k_lags: int
    n_eff: float
    denominator: float


def compute_neff_bartlett(values: Sequence[float] | np.ndarray) -> NeffResult:
    """Calcula ``n_eff`` via Newey-West/Bartlett sobre os valores finitos de ``values``.

    Regras (§4.3 & AC-4C-1):
    - Remove valores não finitos (NaN/inf). Requer ``n >= 1``.
    - ``K = floor(4 * (n / 100)^(2/9))``, limitado a ``n - 1``.
    - ``rho_k`` usa denominador ``sum((x - mean)^2)``.
    - Denominador ``<= 0`` ou variância nula ``=> n_eff = n``.
    - Resultado sempre recortado para ``[1, n]``.
    """
    arr = np.asarray(values, dtype=np.float64)
    fin = arr[np.isfinite(arr)]
    n = int(fin.size)
    if n < 1:
        raise ValueError("Série sem observações finitas para cálculo de n_eff (n < 1).")
    if n == 1:
        return NeffResult(n=1, k_lags=0, n_eff=1.0, denominator=1.0)

    k_lags = int(math.floor(4.0 * ((float(n) / 100.0) ** (2.0 / 9.0))))
    k_lags = max(0, min(k_lags, n - 1))

    if bool(np.all(fin == fin[0])):
        return NeffResult(n=n, k_lags=k_lags, n_eff=float(n), denominator=1.0)

    centered = fin - float(np.mean(fin))
    denom_var = float(np.dot(centered, centered))
    scale_ref = max(1.0, float(np.dot(fin, fin)))
    if not math.isfinite(denom_var) or denom_var <= 1e-24 * scale_ref:
        return NeffResult(n=n, k_lags=k_lags, n_eff=float(n), denominator=1.0)

    rhos: list[float] = []
    for k in range(1, k_lags + 1):
        cov_k = float(np.dot(centered[k:], centered[:-k]))
        rhos.append(cov_k / denom_var)

    return neff_from_autocorrs(n=n, k_lags=k_lags, rhos=rhos)


def neff_from_autocorrs(*, n: int, k_lags: int, rhos: Sequence[float]) -> NeffResult:
    """Aplica o núcleo Bartlett às autocorrelações ``rhos`` com guarda ``denom <= 0 => n`` e recorte ``[1, n]``."""
    weighted_sum = 0.0
    for idx, rho_k in enumerate(rhos[:k_lags], start=1):
        weight = 1.0 - (float(idx) / float(k_lags + 1))
        weighted_sum += weight * float(rho_k)

    denom = 1.0 + 2.0 * weighted_sum
    if not math.isfinite(denom) or denom <= 0.0:
        n_eff = float(n)
    else:
        raw_neff = float(n) / denom
        n_eff = float(min(float(n), max(1.0, raw_neff)))

    return NeffResult(n=int(n), k_lags=int(k_lags), n_eff=n_eff, denominator=denom)


def build_neff_daily_rows(
    *,
    asof_date: str,
    series_map: Mapping[str, Sequence[float] | np.ndarray],
    regime_version: str = REGIME_VERSION,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Constrói linhas idempotentes para ``quant_neff_daily`` (``CENTRAL_EW_RET``, ``VOL_C``, ``CORR_C``)."""
    rows: list[dict[str, Any]] = []
    summary: dict[str, dict[str, Any]] = {}

    for code in NEFF_SERIES_CODES:
        raw_vals = series_map.get(code)
        if raw_vals is None:
            summary[code] = {"status": "SEM_DADOS", "n": 0, "k_lags": 0, "n_eff": None}
            continue

        arr = np.asarray(raw_vals, dtype=np.float64)
        fin = arr[np.isfinite(arr)]
        if fin.size < 1:
            summary[code] = {"status": "SEM_DADOS", "n": 0, "k_lags": 0, "n_eff": None}
            continue

        res = compute_neff_bartlett(fin)
        n_eff_rounded = round(float(res.n_eff), 6)
        n_eff_clamped = min(float(res.n), max(1.0, n_eff_rounded))

        semantic = {
            "asof_date": asof_date,
            "regime_version": regime_version,
            "series_code": code,
            "n": int(res.n),
            "k_lags": int(res.k_lags),
            "n_eff": n_eff_clamped,
        }
        rows.append(
            {
                **semantic,
                "row_sha256": compute_row_sha256(semantic),
            }
        )
        summary[code] = {
            "status": "OK",
            "n": int(res.n),
            "k_lags": int(res.k_lags),
            "n_eff": n_eff_clamped,
            "ratio_neff_n": round(n_eff_clamped / float(res.n), 6),
        }

    return rows, summary
