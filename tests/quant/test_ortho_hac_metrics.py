"""Testes matemáticos offline de MGS vs QR, VIF, HAC Newey-West, R² incremental e M1–M5 (AC-4A-4, R04–R07)."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from terminal.quant.stats.hac import bartlett_lags, newey_west_se_alpha, newey_west_se_beta
from terminal.quant.stats.metrics import compute_layer1_metrics
from terminal.quant.stats.ortho import (
    compute_vif_and_cond,
    modified_gram_schmidt,
    orthogonalize_factors,
    regress_basket_on_ortho,
)
from terminal.quant.stats.universe import compute_basket_returns, compute_simple_returns

pytestmark = getattr(pytest.mark, "4A")


def test_mgs_vs_qr_and_vif_after_equals_one() -> None:
    """AC-4A-4: Gram-Schmidt vs QR (normalizado por sinal) <= 1e-10 e |vif_after - 1| <= 1e-6."""
    rng = np.random.default_rng(42)
    n = 126
    z = rng.normal(0.0, 0.01, size=(n, 4))
    # Introduz colinearidade realista entre os 4 fatores
    f1 = z[:, 0]
    f2 = 0.7 * f1 + 0.5 * z[:, 1]
    f3 = -0.6 * f1 + 0.4 * f2 + 0.3 * z[:, 2]
    f4 = 0.5 * f2 - 0.3 * f3 + 0.4 * z[:, 3]
    F = np.column_stack([f1, f2, f3, f4])

    res = orthogonalize_factors(F)

    # VIF antes deve ser claramente > 1; VIF depois = 1 +- 1e-6; offdiag <= 1e-8
    assert np.all(res.vif_before > 1.2)
    assert np.all(np.abs(res.vif_after - 1.0) <= 1e-6)
    assert res.max_abs_offdiag_after <= 1e-8
    assert res.cond_after == pytest.approx(1.0, abs=1e-6)

    # Comparação MGS vs QR (normalizado por sinal) <= 1e-10
    Q_qr, _ = np.linalg.qr(res.F_centered, mode="reduced")
    Q_mgs = res.E / np.linalg.norm(res.E, axis=0, keepdims=True)
    for k in range(4):
        sign = 1.0 if float(np.dot(Q_mgs[:, k], Q_qr[:, k])) >= 0.0 else -1.0
        max_diff = float(np.max(np.abs(Q_mgs[:, k] - sign * Q_qr[:, k])))
        assert max_diff <= 1e-10


def test_vif_before_known_case() -> None:
    """R06: VIF em caso analítico conhecido com colinearidade controlada."""
    rng = np.random.default_rng(7)
    n = 5000
    x1 = rng.normal(0.0, 1.0, size=n)
    eps = rng.normal(0.0, 1.0, size=n)
    # Ortogonaliza eps contra x1 para ter R^2 exatamente 0.64 -> VIF = 1/(1-0.64) = 25/9
    x1 = x1 - x1.mean()
    eps = eps - eps.mean()
    eps = eps - (np.dot(eps, x1) / np.dot(x1, x1)) * x1
    eps = eps * (np.std(x1) / np.std(eps))
    x2 = 0.8 * x1 + 0.6 * eps
    x3 = rng.normal(0.0, 1.0, size=n)
    x4 = rng.normal(0.0, 1.0, size=n)
    # Remove qualquer resíduo de correlação de x3, x4 com x1, x2
    for v in (x3, x4):
        v -= v.mean()
    Q, _ = np.linalg.qr(np.column_stack([x1, eps, x3, x4]), mode="reduced")
    X = np.column_stack([Q[:, 0], 0.8 * Q[:, 0] + 0.6 * Q[:, 1], Q[:, 2], Q[:, 3]])

    vifs, _, _ = compute_vif_and_cond(X)
    expected_vif = 1.0 / (1.0 - 0.64)
    assert vifs[0] == pytest.approx(expected_vif, rel=1e-9)
    assert vifs[1] == pytest.approx(expected_vif, rel=1e-9)
    assert vifs[2] == pytest.approx(1.0, abs=1e-9)
    assert vifs[3] == pytest.approx(1.0, abs=1e-9)


def test_r2_incr_additive_and_hac_se() -> None:
    """Verifica aditividade exata sum(r2_incr) + r2_resid = 1 e fórmula Newey-West/Bartlett."""
    assert bartlett_lags(126) == 4
    assert bartlett_lags(252) == 4

    rng = np.random.default_rng(123)
    n = 126
    F = rng.normal(0.0, 0.01, size=(n, 4))
    ortho = orthogonalize_factors(F)

    true_alpha = 0.001
    true_betas = np.array([1.1, 0.4, -0.3, 0.6])
    noise = rng.normal(0.0, 0.005, size=n)
    y = true_alpha + ortho.E @ true_betas + noise

    reg = regress_basket_on_ortho(y, ortho.E)
    assert reg["ALPHA"]["r2_incr"] is None

    total_r2 = sum(float(reg[c]["r2_incr"]) for c in ("F1", "F2", "F3", "F4", "RESID"))
    assert total_r2 == pytest.approx(1.0, abs=1e-12)
    assert float(reg["RESID"]["coef"]) > 0.0

    # Validação analítica manual da fórmula Newey-West (K=4) para F1
    e1 = ortho.E[:, 0]
    betas_hat = np.array([float(reg[c]["coef"]) for c in ("F1", "F2", "F3", "F4")])
    eps = y - float(reg["ALPHA"]["coef"]) - ortho.E @ betas_hat
    u = e1 * eps
    s_manual = float(np.dot(u, u))
    for l in range(1, 5):
        s_manual += 2.0 * (1.0 - l / 5.0) * float(np.dot(u[l:], u[:-l]))
    se_manual = math.sqrt(max(0.0, s_manual) / (float(np.dot(e1, e1)) ** 2))
    assert float(reg["F1"]["se_hac"]) == pytest.approx(se_manual, rel=1e-12)
    assert newey_west_se_beta(e1, eps) == pytest.approx(se_manual, rel=1e-12)
    assert newey_west_se_alpha(eps) == pytest.approx(float(reg["ALPHA"]["se_hac"]), rel=1e-12)


def test_m1_m5_golden_values_and_no_interpolation() -> None:
    """R07: testa valores exatos de M1–M5, variantes _252 só em DESCRIPTIVE e status INSUFICIENTE sem interpolar."""
    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-01-02", periods=260, freq="B")]
    rng = np.random.default_rng(999)

    baskets = [f"B{i}" for i in range(1, 13)]
    central = baskets[:8]
    # 1 ativo por cesta + SPX, NDX, RSP (CTRL_SP500_EW mapeado para RSP)
    basket_members = {b: [f"T{i}"] for i, b in enumerate(baskets, start=1)}
    basket_members["CTRL_SP500_EW"] = ["RSP"]
    all_baskets = sorted(basket_members.keys())

    # Constrói retornos controlados
    mkt = rng.normal(0.0005, 0.01, size=len(dates))
    price_cols: dict[str, np.ndarray] = {}
    price_cols["SPX"] = 5000.0 * np.cumprod(1.0 + mkt)
    price_cols["NDX"] = 18000.0 * np.cumprod(1.0 + mkt * 1.2 + rng.normal(0.0, 0.004, size=len(dates)))
    price_cols["RSP"] = 180.0 * np.cumprod(1.0 + mkt * 0.9 + rng.normal(0.0, 0.003, size=len(dates)))

    for i in range(1, 13):
        t = f"T{i}"
        r = mkt * (0.8 + 0.05 * i) + rng.normal(0.0002 * i, 0.008, size=len(dates))
        price_cols[t] = 100.0 * np.cumprod(1.0 + r)

    prices_df = pd.DataFrame(price_cols, index=dates)
    asset_rets = compute_simple_returns(prices_df)
    b_bundle = compute_basket_returns(prices_df, basket_members)

    asof = dates[-1]
    res_val = compute_layer1_metrics(
        asof_date=asof,
        history_scope="VALIDATED",
        prices_df=prices_df,
        asset_returns_df=asset_rets,
        basket_returns_df=b_bundle.returns,
        basket_members=basket_members,
        all_baskets=all_baskets,
        central_baskets=central,
        eligible_tickers=set(prices_df.columns),
        validated_start=dates[0],
    )

    # Nenhuma métrica _252 em VALIDATED
    codes_val = {r["metric_code"] for r in res_val["basket_rows"]}
    assert "DD_CUR_252" not in codes_val
    assert "MDD_WIN_252" not in codes_val

    # Verifica RET_21, VOL_21, DD_CUR_126, MDD_WIN_126 contra cálculo direto para B1
    b1_rets = b_bundle.returns["B1"]
    win21 = b1_rets.iloc[-21:].to_numpy()
    assert res_val["baskets"]["B1"]["RET_21"] == pytest.approx(float(np.prod(1.0 + win21) - 1.0), abs=1e-12)
    assert res_val["baskets"]["B1"]["VOL_21"] == pytest.approx(
        float(np.std(win21, ddof=1) * math.sqrt(252.0)), abs=1e-12
    )
    assert res_val["baskets"]["B1"]["MDD_WIN_126"] <= res_val["baskets"]["B1"]["DD_CUR_126"] <= 0.0

    # CTRL_SP500_EW vs RSP: TE_63_RSP == 0.0 e IR_63_RSP == None (INSUFICIENTE, sem NaN/div0)
    assert res_val["baskets"]["CTRL_SP500_EW"]["TE_63_RSP"] == pytest.approx(0.0, abs=1e-12)
    assert res_val["baskets"]["CTRL_SP500_EW"]["IR_63_RSP"] is None

    # M1 Dispersão std e IQR conferem com os 13 valores de RET_63
    ret63_vals = np.array([res_val["baskets"][b]["RET_63"] for b in all_baskets], dtype=float)
    assert res_val["cross"]["DISP_STD_63"] == pytest.approx(float(np.std(ret63_vals, ddof=1)), abs=1e-12)
    q75, q25 = np.percentile(ret63_vals, [75, 25], method="linear")
    assert res_val["cross"]["DISP_IQR_63"] == pytest.approx(float(q75 - q25), abs=1e-12)

    # M5 Correlação Pearson e Spearman em (-1, 1)
    assert -1.0 <= res_val["cross"]["CORR_PEARSON_63"] <= 1.0
    assert -1.0 <= res_val["cross"]["CORR_SPEARMAN_63"] <= 1.0

    # Em DESCRIPTIVE, _252 existe
    res_desc = compute_layer1_metrics(
        asof_date=asof,
        history_scope="DESCRIPTIVE",
        prices_df=prices_df,
        asset_returns_df=asset_rets,
        basket_returns_df=b_bundle.returns,
        basket_members=basket_members,
        all_baskets=all_baskets,
        central_baskets=central,
        eligible_tickers=set(prices_df.columns),
        validated_start=dates[0],
    )
    codes_desc = {r["metric_code"] for r in res_desc["basket_rows"]}
    assert "DD_CUR_252" in codes_desc
    assert "MDD_WIN_252" in codes_desc

    # Sem interpolação: janela curta (10 dias) gera INSUFICIENTE em RET_21
    res_short = compute_layer1_metrics(
        asof_date=dates[10],
        history_scope="VALIDATED",
        prices_df=prices_df.iloc[:11],
        asset_returns_df=asset_rets.iloc[:11],
        basket_returns_df=b_bundle.returns.iloc[:11],
        basket_members=basket_members,
        all_baskets=all_baskets,
        central_baskets=central,
        eligible_tickers=set(prices_df.columns),
        validated_start=dates[0],
    )
    assert res_short["baskets"]["B1"]["RET_21"] is None
    assert res_short["has_incomplete"] is True
