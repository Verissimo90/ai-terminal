"""Fixtures offline determinísticas para testes da Camada Quantitativa (Bloco 4A)."""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd
import pytest

from terminal.db import PROJECT_ROOT, apply_migrations, get_connection, sync_config_to_db
from terminal.quant.io.adapters_ro import DEFAULT_LIVE_DB_PATH, load_universe_config


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "4A: Bloco 4A — Fundação estatística, coleta 5a, fatores e M1-M5")
    config.addinivalue_line("markers", "4B: Bloco 4B — Regimes determinísticos, pré-registro, Camada 3 e kill-switch")
    config.addinivalue_line("markers", "4C: Bloco 4C — Validação prospectiva, cache de UI, run-daily e aba Streamlit")


def make_trading_dates(start: str, end: str) -> list[str]:
    """Gera calendário determinístico de dias úteis (seg-sex) em [start, end]."""
    idx = pd.bdate_range(start=start, end=end, freq="B")
    return [d.strftime("%Y-%m-%d") for d in idx]


class FakeYF:
    """Substituto determinístico 100% offline para ``yfinance.download`` em lotes."""

    def __init__(
        self,
        *,
        all_dates: Sequence[str],
        symbol_to_canonical: Mapping[str, str],
        seed: int = 20261219,
        short_counts: Mapping[str, int] | None = None,
        fail_symbols: set[str] | None = None,
        always_fail: bool = False,
        perturb_ticker: str | None = None,
        perturb_factor: float = 1.0,
        base_prices: Mapping[str, pd.Series] | None = None,
    ) -> None:
        self.all_dates = list(all_dates)
        self.symbol_to_canonical = dict(symbol_to_canonical)
        self.seed = seed
        self.short_counts = dict(short_counts or {})
        self.fail_symbols = set(fail_symbols or set())
        self.always_fail = always_fail
        self.perturb_ticker = perturb_ticker
        self.perturb_factor = perturb_factor
        self.calls: list[list[str]] = []
        self._series_cache: dict[str, pd.DataFrame] = {}

        rng = np.random.default_rng(seed)
        n = len(self.all_dates)
        # Fator comum de mercado para gerar correlações realistas
        mkt = rng.normal(0.0004, 0.011, size=n)
        tech = rng.normal(0.0002, 0.009, size=n)

        for sym, canonical in sorted(self.symbol_to_canonical.items()):
            if base_prices is not None and canonical in base_prices:
                close_s = base_prices[canonical].reindex(self.all_dates).dropna()
                dates_use = list(close_s.index)
                closes = close_s.to_numpy(dtype=float)
            else:
                beta_m = 1.0 if canonical == "SPX" else float(rng.uniform(0.7, 1.4))
                beta_t = 0.0 if canonical in ("SPX", "RSP") else float(rng.uniform(0.1, 0.8))
                idio = rng.normal(0.0001, 0.014, size=n)
                rets = beta_m * mkt + beta_t * tech + idio
                rets = np.clip(rets, -0.25, 0.25)
                p0 = float(rng.uniform(40.0, 400.0))
                closes = p0 * np.cumprod(1.0 + rets)
                dates_use = list(self.all_dates)

                if canonical in self.short_counts:
                    keep = int(self.short_counts[canonical])
                    dates_use = dates_use[-keep:] if keep > 0 else []
                    closes = closes[-keep:] if keep > 0 else np.array([], dtype=float)

            if canonical == self.perturb_ticker and len(closes) > 0:
                closes = closes.copy()
                closes[-1] = closes[-1] * self.perturb_factor

            vols = rng.integers(500_000, 10_000_000, size=len(dates_use)).astype(float)
            splits = np.zeros(len(dates_use), dtype=float)
            self._series_cache[sym] = pd.DataFrame(
                {
                    "Close": np.round(closes, 6),
                    "Adj Close": np.round(closes, 6),
                    "Volume": vols,
                    "Stock Splits": splits,
                },
                index=pd.to_datetime(dates_use),
            )

    def get_canonical_series(self, canonical: str) -> pd.Series:
        for sym, can in self.symbol_to_canonical.items():
            if can == canonical:
                df = self._series_cache[sym]
                s = df["Close"].copy()
                s.index = [d.strftime("%Y-%m-%d") for d in s.index]
                return s
        raise KeyError(canonical)

    def __call__(self, symbols: list[str], start_date: str, end_date: str) -> pd.DataFrame:
        self.calls.append(list(symbols))
        if self.always_fail:
            raise RuntimeError("Simulated network outage")

        frames: dict[str, pd.DataFrame] = {}
        for sym in symbols:
            if sym in self.fail_symbols or sym not in self._series_cache:
                continue
            df = self._series_cache[sym]
            mask = (df.index >= pd.Timestamp(start_date)) & (df.index <= pd.Timestamp(end_date))
            sub = df.loc[mask]
            if not sub.empty:
                frames[sym] = sub

        if not frames:
            return pd.DataFrame()

        if len(symbols) == 1:
            sym = symbols[0]
            return frames.get(sym, pd.DataFrame()).copy()

        return pd.concat(frames, axis=1)


@pytest.fixture
def synthetic_quant_env(tmp_path: Path) -> dict[str, Any]:
    """Cria DB temporário com 001..004, universo sincronizado, Camada A (343 dias) e FakeYF 5a."""
    db_path = tmp_path / "quant_synth.db"
    conn = get_connection(db_path)
    apply_migrations(conn)
    sync_config_to_db(conn)

    universe = load_universe_config()
    all_dates = make_trading_dates("2021-12-01", "2026-12-18")
    validated_start = "2025-08-11"
    validated_dates = [d for d in all_dates if d >= validated_start]

    sym_to_can = {sym: can for can, sym in universe.yf_symbol_map.items()}
    fake_yf = FakeYF(
        all_dates=all_dates,
        symbol_to_canonical=sym_to_can,
        seed=20261219,
        short_counts={"CRWV": 251, "GEV": 252},
    )

    # Popula Camada A (precos_diarios) com os pregões >= validated_start alinhados ao FakeYF
    rows_to_insert: list[tuple[Any, ...]] = []
    for can in universe.all_tickers:
        s = fake_yf.get_canonical_series(can)
        for dt in validated_dates:
            if dt in s.index:
                px = float(s.loc[dt])
                rows_to_insert.append(
                    (can, dt, "YFINANCE", px, px, px, px, 1.0, 1_000_000.0, "USD", None, "2026-12-19T00:00:00Z")
                )

    conn.executemany(
        """
        INSERT OR IGNORE INTO precos_diarios (
            ticker, data_pregao, fonte, open_bruto, high_bruto, low_bruto,
            close_bruto, fator_ajuste, volume, moeda, run_id, coletado_em
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows_to_insert,
    )
    conn.commit()
    conn.close()

    return {
        "db_path": db_path,
        "universe": universe,
        "fake_yf": fake_yf,
        "all_dates": all_dates,
        "validated_start": validated_start,
        "validated_dates": validated_dates,
        "asof": validated_dates[-1],
    }


@pytest.fixture
def live_db_copy(tmp_path: Path) -> Path:
    """Cópia temporária de data/ai_terminal.db para testes de regressão sem tocar o DB vivo."""
    if not DEFAULT_LIVE_DB_PATH.exists():
        pytest.skip("data/ai_terminal.db não encontrado")
    dst = tmp_path / "ai_terminal_copy.db"
    shutil.copy2(DEFAULT_LIVE_DB_PATH, dst)
    return dst
