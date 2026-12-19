"""Intervalo de Wilson 95% determinístico e classificação de eventos não-sobrepostos (§4.3 SPEC_QUANT.md)."""

from __future__ import annotations

import math
from dataclasses import dataclass

from terminal.quant.contracts import (
    CI_METHOD,
    MIN_NONOVERLAP_FOR_CI,
    WILSON_Z_95,
)


@dataclass(frozen=True)
class WilsonEvaluation:
    """Resultado determinístico do IC de Wilson 95% e status de validação por tipo de evento."""

    n_confirmed: int
    n_nonoverlap: int
    hit_rate: float | None
    ci_method: str
    ci_low: float | None
    ci_high: float | None
    base_rate: float
    status: str


def compute_wilson_ci(
    n_confirmed: int,
    n_nonoverlap: int,
    *,
    z: float = WILSON_Z_95,
) -> tuple[float, float]:
    """Calcula o intervalo de confiança exato de Wilson para ``k = n_confirmed`` em ``n = n_nonoverlap``.

    Fórmula (§4.3 SPEC_QUANT.md):
        p_hat = k / n
        center = (p_hat + z^2 / (2n)) / (1 + z^2 / n)
        half   = (z * sqrt(p_hat * (1 - p_hat) / n + z^2 / (4 n^2))) / (1 + z^2 / n)
        [ci_low, ci_high] = [max(0, center - half), min(1, center + half)]
    """
    n = int(n_nonoverlap)
    k = int(n_confirmed)
    if n <= 0:
        raise ValueError(f"n_nonoverlap deve ser > 0 para Wilson CI, recebido {n}.")
    if k < 0 or k > n:
        raise ValueError(f"n_confirmed ({k}) deve estar em [0, {n}].")
    if not math.isfinite(z) or z <= 0.0:
        raise ValueError(f"z inválido para Wilson CI: {z!r}.")

    p_hat = float(k) / float(n)
    z2 = float(z) * float(z)
    denom = 1.0 + (z2 / float(n))
    center = (p_hat + (z2 / (2.0 * float(n)))) / denom
    rad = math.sqrt((p_hat * (1.0 - p_hat) / float(n)) + (z2 / (4.0 * float(n) * float(n))))
    half = (float(z) * rad) / denom

    ci_low = max(0.0, center - half)
    ci_high = min(1.0, center + half)
    if ci_low > ci_high:
        ci_low = ci_high
    return ci_low, ci_high


def evaluate_event_type_wilson(
    *,
    n_confirmed: int,
    n_nonoverlap: int,
    base_rate: float,
    z: float = WILSON_Z_95,
    min_nonoverlap: int = MIN_NONOVERLAP_FOR_CI,
) -> WilsonEvaluation:
    """Avalia ``hit_rate``, IC Wilson 95% e ``status`` conforme tabela do §4.3 SPEC_QUANT.md.

    Regras:
    - ``n_nonoverlap < 5`` => ``AMOSTRA_INSUFICIENTE``, ``ci_low = None``, ``ci_high = None``
    - ``ci_low > base_rate`` => ``PASSOU``
    - ``ci_high < base_rate`` => ``NAO_PASSOU``
    - demais => ``EM_ACUMULO``
    """
    n = int(n_nonoverlap)
    k = int(n_confirmed)
    br = float(base_rate)
    if n < 0 or k < 0 or k > n:
        raise ValueError(f"Contagens inválidas: n_confirmed={k}, n_nonoverlap={n}.")

    hit_rate = (float(k) / float(n)) if n > 0 else None

    if n < int(min_nonoverlap):
        return WilsonEvaluation(
            n_confirmed=k,
            n_nonoverlap=n,
            hit_rate=round(hit_rate, 10) if hit_rate is not None else None,
            ci_method=CI_METHOD,
            ci_low=None,
            ci_high=None,
            base_rate=br,
            status="AMOSTRA_INSUFICIENTE",
        )

    ci_lo, ci_hi = compute_wilson_ci(k, n, z=z)
    if ci_lo > br:
        status = "PASSOU"
    elif ci_hi < br:
        status = "NAO_PASSOU"
    else:
        status = "EM_ACUMULO"

    return WilsonEvaluation(
        n_confirmed=k,
        n_nonoverlap=n,
        hit_rate=round(float(hit_rate), 10) if hit_rate is not None else None,
        ci_method=CI_METHOD,
        ci_low=round(ci_lo, 10),
        ci_high=round(ci_hi, 10),
        base_rate=br,
        status=status,
    )
