"""Testes offline de n_eff (Newey-West/Bartlett) e IC Wilson 95% (AC-4C-1 e AC-4C-3)."""

from __future__ import annotations

import math

import numpy as np
import pytest

from terminal.quant.contracts import CI_METHOD, WILSON_Z_95
from terminal.quant.validation.neff import build_neff_daily_rows, compute_neff_bartlett, neff_from_autocorrs
from terminal.quant.validation.wilson import compute_wilson_ci, evaluate_event_type_wilson

pytestmark = getattr(pytest.mark, "4C")


def test_neff_ar1_analytic() -> None:
    """AC-4C-1: n_eff de AR(1) sintético (phi=0.5, n=2000, semente fixa) dentro de +-15% de n*(1-phi)/(1+phi)."""
    phi = 0.5
    n = 2000
    rng = np.random.default_rng(20261219)
    eps = rng.normal(0.0, 1.0, size=n)
    x = np.empty(n, dtype=np.float64)
    x[0] = eps[0]
    for i in range(1, n):
        x[i] = phi * x[i - 1] + eps[i]

    res = compute_neff_bartlett(x)
    expected_analytic = n * (1.0 - phi) / (1.0 + phi)  # 666.6667
    rel_err = abs(res.n_eff - expected_analytic) / expected_analytic

    assert res.n == n
    assert res.k_lags == math.floor(4.0 * ((n / 100.0) ** (2.0 / 9.0)))
    assert 1.0 <= res.n_eff <= float(n)
    assert rel_err <= 0.15, f"n_eff={res.n_eff:.2f} fora de +-15% de {expected_analytic:.2f} ({rel_err:.2%})"


def test_neff_clipped_and_nonpositive_denominator() -> None:
    """AC-4C-1: n_eff sempre em [1, n]; denominador <= 0 => n_eff = n; casos extremos."""
    # Série alternante perfeita (+1, -1, +1, -1, ...) gera autocorrelação negativa forte -> denom <= 0 -> n_eff = n
    n = 200
    alt = np.array([1.0 if i % 2 == 0 else -1.0 for i in range(n)], dtype=np.float64)
    res_alt = compute_neff_bartlett(alt)
    assert res_alt.denominator <= 1.0
    assert res_alt.n_eff == float(n)

    # Caso explícito onde o denominador fica estritamente <= 0 (n=4, [1, -1, 1, -1])
    alt4 = np.array([1.0, -1.0, 1.0, -1.0], dtype=np.float64)
    res4 = compute_neff_bartlett(alt4)
    assert res4.n == 4
    assert res4.n_eff == 4.0

    # Caso explícito de denominador <= 0 (via neff_from_autocorrs) => n_eff = n
    res_neg_denom = neff_from_autocorrs(n=100, k_lags=2, rhos=[-0.9, -0.8])
    assert res_neg_denom.denominator <= 0.0
    assert res_neg_denom.n_eff == 100.0

    # Série constante (variância zero) -> n_eff = n
    const = np.full(50, 3.14, dtype=np.float64)
    res_const = compute_neff_bartlett(const)
    assert res_const.n == 50
    assert res_const.n_eff == 50.0

    # n = 1 -> n_eff = 1
    res_one = compute_neff_bartlett([0.05])
    assert res_one.n == 1
    assert res_one.k_lags == 0
    assert res_one.n_eff == 1.0

    # Série altamente persistente (rampa linear) -> limitada inferiormente em >= 1.0
    ramp = np.linspace(0.0, 100.0, 500)
    res_ramp = compute_neff_bartlett(ramp)
    assert 1.0 <= res_ramp.n_eff <= 500.0
    assert res_ramp.n_eff < 150.0

    # build_neff_daily_rows gera linhas válidas com row_sha256 determinístico
    rows_a, sum_a = build_neff_daily_rows(
        asof_date="2026-12-18",
        series_map={"CENTRAL_EW_RET": alt, "VOL_C": ramp, "CORR_C": const},
    )
    rows_b, _ = build_neff_daily_rows(
        asof_date="2026-12-18",
        series_map={"CENTRAL_EW_RET": alt, "VOL_C": ramp, "CORR_C": const},
    )
    assert len(rows_a) == 3
    assert [r["row_sha256"] for r in rows_a] == [r["row_sha256"] for r in rows_b]
    assert all(1.0 <= r["n_eff"] <= r["n"] for r in rows_a)
    assert set(sum_a.keys()) == {"CENTRAL_EW_RET", "VOL_C", "CORR_C"}


def test_wilson_ci_exact_and_insufficient_sample() -> None:
    """AC-4C-3: IC Wilson 95% validado contra valores analíticos exatos e n_nonoverlap < 5 => NULL."""
    z = WILSON_Z_95
    z2 = z * z

    for k, n in ((0, 10), (10, 10), (5, 10), (7, 10), (12, 20), (3, 5)):
        p = k / n
        denom = 1.0 + z2 / n
        center = (p + z2 / (2.0 * n)) / denom
        half = (z * math.sqrt(p * (1.0 - p) / n + z2 / (4.0 * n * n))) / denom
        exp_lo = max(0.0, center - half)
        exp_hi = min(1.0, center + half)

        lo, hi = compute_wilson_ci(k, n, z=z)
        assert abs(lo - exp_lo) <= 1e-12
        assert abs(hi - exp_hi) <= 1e-12
        assert 0.0 <= lo <= hi <= 1.0

    # n_nonoverlap < 5 => AMOSTRA_INSUFICIENTE e ci_low = ci_high = None
    for n_small in (0, 1, 2, 3, 4):
        k_small = min(n_small, 2)
        ev = evaluate_event_type_wilson(
            n_confirmed=k_small,
            n_nonoverlap=n_small,
            base_rate=0.25,
            z=z,
        )
        assert ev.ci_method == CI_METHOD
        assert ev.status == "AMOSTRA_INSUFICIENTE"
        assert ev.ci_low is None
        assert ev.ci_high is None

    # Classificações PASSOU / NAO_PASSOU / EM_ACUMULO
    ev_pass = evaluate_event_type_wilson(n_confirmed=9, n_nonoverlap=10, base_rate=0.25, z=z)
    assert ev_pass.status == "PASSOU"
    assert ev_pass.ci_low is not None and ev_pass.ci_low > 0.25

    ev_fail = evaluate_event_type_wilson(n_confirmed=1, n_nonoverlap=20, base_rate=0.50, z=z)
    assert ev_fail.status == "NAO_PASSOU"
    assert ev_fail.ci_high is not None and ev_fail.ci_high < 0.50

    ev_mid = evaluate_event_type_wilson(n_confirmed=3, n_nonoverlap=10, base_rate=0.25, z=z)
    assert ev_mid.status == "EM_ACUMULO"
    assert ev_mid.ci_low is not None and ev_mid.ci_high is not None
    assert ev_mid.ci_low <= 0.25 <= ev_mid.ci_high
