"""Camada A — Ingestão de preços (cascata 3 níveis: yfinance -> Tiingo/FRED -> Twelve Data), validação ABB, gaps e verificação cruzada Stooq.

Disciplina do contrato v1.1:
- Coleta principal (Nível 1) via ``yfinance`` com ``auto_adjust=False`` preservando ``close_bruto`` e
  ``fator_ajuste`` (``Adj Close / Close``) em colunas separadas na tabela append-only ``precos_diarios``.
- Cascata de fallback por ticker quando Nível 1 falha, retorna vazio ou vem incompleto (ex.: ``Close = NaN``
  recente, sem avanço além da última data gravada no banco ou atrasado em relação à rodada):
  - Nível 2: Tiingo EOD API (ativos, via ``TIINGO_API_KEY``) / FRED API (benchmarks ``SPX``->``SP500``,
    ``NDX``->``NASDAQ100``, via ``FRED_API_KEY``).
  - Nível 3: Twelve Data ``/time_series`` (``interval=1day``, via ``TWELVEDATA_API_KEY``, com throttling
    <= 8 req/min). Nota: Stooq encontra-se bloqueado por desafio JavaScript anti-bot (HTML ``<noscript>``),
    razão pela qual não é utilizado como fonte de fallback de produção.
- Compatibilidade estrita com ``quant-v1``: linhas recuperadas por fallback são persistidas no slot
  canônico ``fonte = 'YFINANCE'`` em ``precos_diarios`` (exigido pelo CHECK da tabela e por queries
  congeladas), registrando a proveniência real (``TIINGO``, ``FRED``, ``TWELVEDATA``) em
  ``qualidade_dados_log`` e no resumo de saída (``fallback_resumo`` / ``fonte_por_ticker``).
- Inserções estritamente idempotentes (``INSERT OR IGNORE``) com encadeamento prospectivo em janela de
  sobreposição >= 30 dias corridos e rastreadas em ``ingestao_runs``.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np
import pandas as pd
import requests
import yfinance as yf

from terminal.db import (
    PROJECT_ROOT,
    finish_ingestion_run,
    init_db,
    start_ingestion_run,
    transaction,
    utc_now_iso,
)

DEFAULT_LIVE_DB_PATH = PROJECT_ROOT / "data" / "ai_terminal.db"
DEFAULT_HISTORY_MONTHS = 16
MIN_HISTORY_MONTHS = 15
DEFAULT_STOOQ_SAMPLE_TICKERS: tuple[str, ...] = (
    "NVDA",
    "MSFT",
    "RSP",
    "ORCL",
    "ROK",
    "TXN",
    "VRT",
    "CRWD",
)
STOOQ_CSV_URL = "https://stooq.com/q/d/l/?s={symbol}&i=d"
TIINGO_EOD_URL = "https://api.tiingo.com/tiingo/daily/{symbol}/prices"
FRED_API_OBSERVATIONS_URL = "https://api.stlouisfed.org/fred/series/observations"
TWELVEDATA_TIME_SERIES_URL = "https://api.twelvedata.com/time_series"

FRED_BENCHMARK_SERIES: dict[str, str] = {
    "SPX": "SP500",
    "NDX": "NASDAQ100",
}
TWELVEDATA_BENCHMARK_SYMBOLS: dict[str, str] = {
    "SPX": "SPX",
    "NDX": "NDX",
}
FALLBACK_OVERLAP_DAYS = 35
TWELVEDATA_MIN_INTERVAL_SECONDS = 7.6
US_MARKET_CLOSE_HOUR_ET = 16
US_MARKET_CLOSE_MINUTE_ET = 15

PriceFetcher = Callable[[str, str, str], pd.DataFrame]
StooqFetcher = Callable[[str, str, str, float], pd.DataFrame]


class StooqFetchError(RuntimeError):
    """Erro genérico de coleta ou parsing da verificação cruzada via Stooq."""


class StooqRateLimitError(StooqFetchError):
    """Stooq retornou limite diário de requisições / rate limit."""


class FallbackKeyMissingError(RuntimeError):
    """Provedor de fallback pulado por ausência da variável de ambiente de chave API."""


class TiingoFetchError(RuntimeError):
    """Erro de coleta ou parsing na API Tiingo EOD."""


class FredBenchmarkFetchError(RuntimeError):
    """Erro de coleta ou parsing de benchmark diário na API FRED."""


class TwelveDataFetchError(RuntimeError):
    """Erro de coleta ou parsing na API Twelve Data."""


class _TwelveDataRateLimiter:
    """Throttler leve para respeitar o limite gratuito da Twelve Data (8 req/min)."""

    def __init__(self, min_interval_seconds: float = TWELVEDATA_MIN_INTERVAL_SECONDS) -> None:
        self.min_interval_seconds = max(0.0, float(min_interval_seconds))
        self._last_call_monotonic: float | None = None

    def wait(self) -> None:
        if self.min_interval_seconds <= 0:
            return
        now = time.monotonic()
        if self._last_call_monotonic is not None:
            remaining = self.min_interval_seconds - (now - self._last_call_monotonic)
            if remaining > 0:
                time.sleep(remaining)
        self._last_call_monotonic = time.monotonic()


def _us_market_session_info(now_utc: datetime | None = None) -> tuple[str, bool]:
    """Retorna ``(ny_today_iso, session_not_yet_closed)`` para proteção contra barras intraday.

    Em dias úteis (seg-sex) antes das 16:15 America/New_York, o pregão diário dos EUA ainda não
    possui fechamento oficial consolidado, então barras com ``data_pregao >= ny_today_iso`` devem
    ser descartadas para evitar gravar valores parciais intraday na tabela append-only.
    """
    ref_utc = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if ref_utc.tzinfo is None:
        ref_utc = ref_utc.replace(tzinfo=timezone.utc)
    try:
        ny_tz: Any = ZoneInfo("America/New_York")
    except ZoneInfoNotFoundError:
        ny_tz = timezone(timedelta(hours=-5))
    ny_now = ref_utc.astimezone(ny_tz)
    ny_today = ny_now.date().isoformat()
    is_weekday = ny_now.weekday() < 5
    before_close = (ny_now.hour, ny_now.minute) < (US_MARKET_CLOSE_HOUR_ET, US_MARKET_CLOSE_MINUTE_ET)
    return ny_today, bool(is_weekday and before_close)


def _filter_open_session_bar(
    norm_df: pd.DataFrame,
    *,
    now_utc: datetime | None = None,
) -> tuple[pd.DataFrame, bool]:
    """Descarta barra parcial de hoje caso o pregão dos EUA ainda não tenha fechado."""
    if norm_df.empty:
        return norm_df, False
    ny_today, session_open = _us_market_session_info(now_utc=now_utc)
    if not session_open:
        return norm_df, False
    mask = norm_df["data_pregao"].astype(str) < ny_today
    dropped = bool((~mask).any())
    if not dropped:
        return norm_df, False
    return norm_df.loc[mask].reset_index(drop=True), True


def _detect_dropped_invalid_close_dates(
    raw_df: pd.DataFrame | None,
    symbol: str | None = None,
) -> list[str]:
    """Identifica datas presentes no DataFrame bruto cujo ``Close`` é nulo, NaN, infinito ou <= 0."""
    if raw_df is None or raw_df.empty:
        return []

    work = raw_df.copy()
    if isinstance(work.columns, pd.MultiIndex):
        if symbol is not None and symbol in work.columns.get_level_values(-1):
            work = work.xs(symbol, axis=1, level=-1)
        elif work.columns.nlevels >= 2:
            work.columns = work.columns.get_level_values(0)

    col_map = {str(c).strip().lower(): c for c in work.columns}
    if "date" in col_map:
        dates_raw = pd.to_datetime(work[col_map["date"]], errors="coerce")
    elif "data_pregao" in col_map:
        dates_raw = pd.to_datetime(work[col_map["data_pregao"]], errors="coerce")
    else:
        dates_raw = pd.to_datetime(work.index, errors="coerce")

    if getattr(dates_raw, "tz", None) is not None:
        dates_raw = dates_raw.tz_localize(None)
    elif hasattr(dates_raw, "dt") and getattr(dates_raw.dt, "tz", None) is not None:
        dates_raw = dates_raw.dt.tz_localize(None)

    close_col = col_map.get("close") or col_map.get("close_bruto")
    if close_col is None:
        return []

    invalid_dates: set[str] = set()
    for idx_pos, dt_val in enumerate(list(dates_raw)):
        if pd.isna(dt_val):
            continue
        raw_close = work.iloc[idx_pos][close_col]
        invalid = False
        if raw_close is None or pd.isna(raw_close):
            invalid = True
        else:
            try:
                fval = float(raw_close)
                if not math.isfinite(fval) or fval <= 0.0:
                    invalid = True
            except (TypeError, ValueError):
                invalid = True
        if invalid:
            invalid_dates.add(pd.Timestamp(dt_val).strftime("%Y-%m-%d"))
    return sorted(invalid_dates)


def _has_expected_business_day_after(prev_date: str, end_date: str) -> bool:
    """Retorna True se existe ao menos um dia útil (seg-sex) em ``(prev_date, end_date]``."""
    if prev_date >= end_date:
        return False
    start_after = (date.fromisoformat(prev_date) + timedelta(days=1)).isoformat()
    end_excl = (date.fromisoformat(end_date) + timedelta(days=1)).isoformat()
    return int(np.busday_count(start_after, end_excl)) > 0


def _compute_fallback_window(
    *,
    win_start: str,
    effective_end: str,
    db_max_date: str | None,
    has_l1_data: bool,
    min_overlap_days: int = FALLBACK_OVERLAP_DAYS,
) -> tuple[str, str]:
    """Calcula janela de coleta do fallback garantindo >= 30 dias corridos e âncora histórica."""
    end_dt = date.fromisoformat(effective_end)
    overlap_start_dt = end_dt - timedelta(days=max(30, int(min_overlap_days)))

    if db_max_date is None and not has_l1_data:
        win_start_dt = date.fromisoformat(win_start)
        fb_start_dt = min(win_start_dt, overlap_start_dt)
        return fb_start_dt.isoformat(), effective_end

    fb_start_dt = overlap_start_dt
    if db_max_date is not None:
        anchor_floor = date.fromisoformat(db_max_date) - timedelta(days=5)
        if anchor_floor < fb_start_dt:
            fb_start_dt = anchor_floor
    return fb_start_dt.isoformat(), effective_end


def log_quality_event(
    conn: sqlite3.Connection,
    *,
    run_id: int | None,
    entidade: str,
    chave_entidade: str,
    severidade: str,
    regra: str,
    detalhes: str | dict[str, Any],
) -> None:
    """Grava um evento estruturado em ``qualidade_dados_log``."""
    detalhes_str = (
        json.dumps(detalhes, ensure_ascii=False, sort_keys=True)
        if isinstance(detalhes, dict)
        else str(detalhes)
    )
    with transaction(conn):
        conn.execute(
            """
            INSERT INTO qualidade_dados_log (
                run_id, entidade, chave_entidade, severidade, regra, detalhes, criado_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                entidade,
                chave_entidade,
                severidade,
                regra,
                detalhes_str,
                utc_now_iso(),
            ),
        )


def _compute_date_window(
    months: int = DEFAULT_HISTORY_MONTHS,
    start_date: str | None = None,
    end_date: str | None = None,
) -> tuple[str, str]:
    """Calcula janela [start_date, end_date] garantindo >= 15 meses quando start_date não é informado."""
    today = datetime.now(timezone.utc).date()
    end_dt = date.fromisoformat(end_date) if end_date else today
    if start_date:
        start_dt = date.fromisoformat(start_date)
    else:
        effective_months = max(int(months), MIN_HISTORY_MONTHS)
        # 31 dias/mês garante folga acima de 15 meses calendário completos (>= 12 meses limpos)
        start_dt = end_dt - timedelta(days=effective_months * 31)
    if start_dt >= end_dt:
        raise ValueError(f"Janela inválida: start_date ({start_dt}) >= end_date ({end_dt}).")
    return start_dt.isoformat(), end_dt.isoformat()


def _infer_currency_from_symbol(symbol: str, default: str = "USD") -> str:
    upper = symbol.upper()
    if upper.endswith(".SW"):
        return "CHF"
    if upper.endswith(".T"):
        return "JPY"
    if upper.endswith(".AS") or upper.endswith(".DE") or upper.endswith(".PA"):
        return "EUR"
    return default


def _normalize_ohlcv_dataframe(df: pd.DataFrame | None, symbol: str | None = None) -> pd.DataFrame:
    """Normaliza DataFrame OHLCV (inclusive MultiIndex do yfinance 1.x) em colunas padronizadas.

    Colunas de saída:
        ``data_pregao``, ``open_bruto``, ``high_bruto``, ``low_bruto``,
        ``close_bruto``, ``fator_ajuste``, ``volume``
    """
    cols_out = [
        "data_pregao",
        "open_bruto",
        "high_bruto",
        "low_bruto",
        "close_bruto",
        "fator_ajuste",
        "volume",
    ]
    if df is None or df.empty:
        return pd.DataFrame(columns=cols_out)

    work = df.copy()

    if isinstance(work.columns, pd.MultiIndex):
        if symbol is not None and symbol in work.columns.get_level_values(-1):
            work = work.xs(symbol, axis=1, level=-1)
        elif work.columns.nlevels >= 2:
            work.columns = work.columns.get_level_values(0)

    # Normaliza nomes de colunas para busca case-insensitive
    col_map = {str(c).strip().lower(): c for c in work.columns}

    if "date" in col_map:
        dates_raw = pd.to_datetime(work[col_map["date"]], errors="coerce")
    elif "data_pregao" in col_map:
        dates_raw = pd.to_datetime(work[col_map["data_pregao"]], errors="coerce")
    else:
        dates_raw = pd.to_datetime(work.index, errors="coerce")

    if getattr(dates_raw, "tz", None) is not None:
        dates_raw = dates_raw.tz_localize(None)
    elif hasattr(dates_raw, "dt") and getattr(dates_raw.dt, "tz", None) is not None:
        dates_raw = dates_raw.dt.tz_localize(None)

    close_col = col_map.get("close") or col_map.get("close_bruto")
    if close_col is None:
        return pd.DataFrame(columns=cols_out)

    adj_col = col_map.get("adj close") or col_map.get("adj_close")
    open_col = col_map.get("open") or col_map.get("open_bruto")
    high_col = col_map.get("high") or col_map.get("high_bruto")
    low_col = col_map.get("low") or col_map.get("low_bruto")
    vol_col = col_map.get("volume")
    factor_col = col_map.get("fator_ajuste")

    def _to_float_or_none(val: Any, digits: int | None = 6) -> float | None:
        if val is None or pd.isna(val):
            return None
        fval = float(val)
        if not math.isfinite(fval):
            return None
        return round(fval, digits) if digits is not None else fval

    records: list[dict[str, Any]] = []
    date_values = list(dates_raw)
    for idx_pos, dt_val in enumerate(date_values):
        if pd.isna(dt_val):
            continue
        row = work.iloc[idx_pos]
        close_val = _to_float_or_none(row[close_col], digits=6)
        if close_val is None or close_val <= 0:
            continue

        if factor_col is not None and not pd.isna(row[factor_col]):
            fator_raw = _to_float_or_none(row[factor_col], digits=8)
            fator_ajuste = fator_raw if (fator_raw is not None and fator_raw > 0) else 1.0
        elif adj_col is not None and not pd.isna(row[adj_col]):
            adj_val = _to_float_or_none(row[adj_col], digits=None)
            raw_close = float(row[close_col])
            if adj_val is not None and adj_val > 0 and raw_close > 0:
                fator_ajuste = round(adj_val / raw_close, 8)
                if fator_ajuste <= 0:
                    fator_ajuste = 1.0
            else:
                fator_ajuste = 1.0
        else:
            fator_ajuste = 1.0

        vol_val = _to_float_or_none(row[vol_col], digits=None) if vol_col is not None else None
        if vol_val is not None and vol_val < 0:
            vol_val = None

        records.append(
            {
                "data_pregao": pd.Timestamp(dt_val).strftime("%Y-%m-%d"),
                "open_bruto": _to_float_or_none(row[open_col], digits=6) if open_col is not None else None,
                "high_bruto": _to_float_or_none(row[high_col], digits=6) if high_col is not None else None,
                "low_bruto": _to_float_or_none(row[low_col], digits=6) if low_col is not None else None,
                "close_bruto": close_val,
                "fator_ajuste": fator_ajuste,
                "volume": vol_val,
            }
        )

    if not records:
        return pd.DataFrame(columns=cols_out)

    out = pd.DataFrame.from_records(records, columns=cols_out)
    out = out.sort_values("data_pregao").drop_duplicates(subset=["data_pregao"], keep="last").reset_index(drop=True)
    return out


def fetch_yfinance_history(symbol: str, start_date: str, end_date: str) -> pd.DataFrame:
    """Coleta histórico diário via yfinance com ``auto_adjust=False``.

    Nota: ``yfinance.download`` usa ``end`` exclusivo; somamos 1 dia para incluir ``end_date``.
    """
    end_exclusive = (date.fromisoformat(end_date) + timedelta(days=1)).isoformat()
    df = yf.download(
        tickers=symbol,
        start=start_date,
        end=end_exclusive,
        interval="1d",
        auto_adjust=False,
        actions=False,
        progress=False,
        threads=False,
    )
    return df


def fetch_tiingo_history(
    symbol: str,
    start_date: str,
    end_date: str,
    *,
    api_key: str | None = None,
    timeout: float = 15.0,
) -> pd.DataFrame:
    """Nível 2 (Ativos): coleta histórico EOD diário via API Tiingo (``TIINGO_API_KEY``)."""
    resolved_key = (api_key if api_key is not None else os.environ.get("TIINGO_API_KEY") or "").strip()
    if not resolved_key:
        raise FallbackKeyMissingError("TIINGO_API_KEY ausente no ambiente.")

    clean_sym = symbol.strip().upper()
    url = TIINGO_EOD_URL.format(symbol=clean_sym)
    headers = {
        "Authorization": f"Token {resolved_key}",
        "Content-Type": "application/json",
        "User-Agent": "ai-terminal/0.1 (price-fallback)",
    }
    params = {"startDate": start_date, "endDate": end_date}

    last_err = "erro desconhecido"
    resp: requests.Response | None = None
    for attempt in range(2):
        try:
            resp = requests.get(url, params=params, headers=headers, timeout=timeout)
        except requests.RequestException as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            if attempt == 0:
                time.sleep(1.0)
                continue
            raise TiingoFetchError(f"Falha de rede ao consultar Tiingo ({clean_sym}): {last_err}") from exc

        if resp.status_code == 200:
            break
        if resp.status_code in (429, 500, 502, 503, 504) and attempt == 0:
            last_err = f"HTTP {resp.status_code}"
            time.sleep(1.0)
            continue
        raise TiingoFetchError(f"Tiingo retornou HTTP {resp.status_code} para {clean_sym}.")

    if resp is None or resp.status_code != 200:
        raise TiingoFetchError(f"Falha ao consultar Tiingo ({clean_sym}): {last_err}")

    try:
        payload = resp.json()
    except ValueError as exc:
        raise TiingoFetchError(f"JSON inválido do Tiingo para {clean_sym}: {exc}") from exc

    if not isinstance(payload, list):
        raise TiingoFetchError(f"Resposta inesperada do Tiingo para {clean_sym}: esperado list.")

    records: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        dt_raw = str(item.get("date") or "").strip()[:10]
        if len(dt_raw) != 10:
            continue
        close_val = item.get("close")
        adj_close_val = item.get("adjClose")
        records.append(
            {
                "Date": dt_raw,
                "Open": item.get("open"),
                "High": item.get("high"),
                "Low": item.get("low"),
                "Close": close_val,
                "Adj Close": adj_close_val if adj_close_val is not None else close_val,
                "Volume": item.get("volume"),
            }
        )
    if not records:
        return pd.DataFrame(columns=["Date", "Open", "High", "Low", "Close", "Adj Close", "Volume"])
    return pd.DataFrame.from_records(records)


def fetch_fred_benchmark_history(
    benchmark_code: str,
    start_date: str,
    end_date: str,
    *,
    api_key: str | None = None,
    timeout: float = 30.0,
) -> pd.DataFrame:
    """Nível 2 (Benchmarks): coleta fechamentos diários ``SPX``/``NDX`` via API FRED."""
    resolved_key = (api_key if api_key is not None else os.environ.get("FRED_API_KEY") or "").strip()
    if not resolved_key:
        raise FallbackKeyMissingError("FRED_API_KEY ausente no ambiente.")

    code = benchmark_code.strip().upper()
    series_id = FRED_BENCHMARK_SERIES.get(code)
    if not series_id:
        raise FredBenchmarkFetchError(f"Benchmark '{code}' sem série FRED mapeada.")

    headers = {
        "User-Agent": "AITerminalResearch/0.2 (FRED ingestion)",
        "Accept": "application/json, */*",
    }
    params = {
        "series_id": series_id,
        "api_key": resolved_key,
        "file_type": "json",
        "observation_start": start_date,
        "observation_end": end_date,
    }

    last_err = "erro desconhecido"
    resp: requests.Response | None = None
    for attempt in range(3):
        try:
            resp = requests.get(FRED_API_OBSERVATIONS_URL, params=params, headers=headers, timeout=timeout)
        except requests.RequestException as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            if attempt < 2:
                time.sleep(1.0 * (2**attempt))
                continue
            raise FredBenchmarkFetchError(
                f"Falha de rede ao consultar FRED ({series_id}): {last_err}"
            ) from exc

        if resp.status_code == 200:
            break
        if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
            last_err = f"HTTP {resp.status_code}"
            time.sleep(1.0 * (2**attempt))
            continue
        raise FredBenchmarkFetchError(f"FRED retornou HTTP {resp.status_code} para {series_id}.")

    if resp is None or resp.status_code != 200:
        raise FredBenchmarkFetchError(f"Falha ao consultar FRED ({series_id}): {last_err}")

    try:
        payload = resp.json()
    except ValueError as exc:
        raise FredBenchmarkFetchError(f"JSON inválido do FRED para {series_id}: {exc}") from exc

    raw_obs = payload.get("observations") if isinstance(payload, dict) else None
    if not isinstance(raw_obs, list):
        raise FredBenchmarkFetchError(f"JSON FRED inesperado para {series_id} (sem 'observations').")

    records: list[dict[str, Any]] = []
    for item in raw_obs:
        if not isinstance(item, dict):
            continue
        dt_str = str(item.get("date") or "").strip()[:10]
        val_str = str(item.get("value") or "").strip()
        if len(dt_str) != 10 or not val_str or val_str == ".":
            continue
        if dt_str < start_date or dt_str > end_date:
            continue
        try:
            val = float(val_str)
        except ValueError:
            continue
        if not math.isfinite(val) or val <= 0.0:
            continue
        records.append(
            {
                "Date": dt_str,
                "Open": None,
                "High": None,
                "Low": None,
                "Close": val,
                "Adj Close": val,
                "Volume": None,
            }
        )

    if not records:
        return pd.DataFrame(columns=["Date", "Open", "High", "Low", "Close", "Adj Close", "Volume"])
    return pd.DataFrame.from_records(records)


def fetch_twelvedata_history(
    symbol: str,
    start_date: str,
    end_date: str,
    *,
    api_key: str | None = None,
    timeout: float = 15.0,
    rate_limiter: _TwelveDataRateLimiter | None = None,
) -> pd.DataFrame:
    """Nível 3: coleta histórico diário via API Twelve Data (``TWELVEDATA_API_KEY``)."""
    resolved_key = (api_key if api_key is not None else os.environ.get("TWELVEDATA_API_KEY") or "").strip()
    if not resolved_key:
        raise FallbackKeyMissingError("TWELVEDATA_API_KEY ausente no ambiente.")

    if rate_limiter is not None:
        rate_limiter.wait()

    clean_sym = symbol.strip().upper()
    # A API Twelve Data trata end_date sem horário como limite exclusivo (00:00:00);
    # somamos 1 dia na requisição e filtramos dt_raw <= end_date no parsing.
    end_exclusive = (date.fromisoformat(end_date) + timedelta(days=1)).isoformat()
    params = {
        "symbol": clean_sym,
        "interval": "1day",
        "start_date": start_date,
        "end_date": end_exclusive,
        "outputsize": "5000",
        "order": "ASC",
        "apikey": resolved_key,
    }
    headers = {"User-Agent": "ai-terminal/0.1 (price-fallback)"}

    try:
        resp = requests.get(TWELVEDATA_TIME_SERIES_URL, params=params, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        raise TwelveDataFetchError(
            f"Falha de rede ao consultar Twelve Data ({clean_sym}): {type(exc).__name__}: {exc}"
        ) from exc

    if resp.status_code >= 400:
        raise TwelveDataFetchError(f"Twelve Data retornou HTTP {resp.status_code} para {clean_sym}.")

    try:
        payload = resp.json()
    except ValueError as exc:
        raise TwelveDataFetchError(f"JSON inválido da Twelve Data para {clean_sym}: {exc}") from exc

    if not isinstance(payload, dict):
        raise TwelveDataFetchError(f"Resposta inesperada da Twelve Data para {clean_sym}.")

    if str(payload.get("status") or "").lower() == "error":
        code = payload.get("code")
        msg = str(payload.get("message") or "erro desconhecido")
        raise TwelveDataFetchError(f"Twelve Data erro ({code}) para {clean_sym}: {msg}")

    values = payload.get("values")
    if not isinstance(values, list):
        return pd.DataFrame(columns=["Date", "Open", "High", "Low", "Close", "Volume"])

    records: list[dict[str, Any]] = []
    for item in values:
        if not isinstance(item, dict):
            continue
        dt_raw = str(item.get("datetime") or "").strip()[:10]
        if len(dt_raw) != 10:
            continue
        if dt_raw < start_date or dt_raw > end_date:
            continue
        records.append(
            {
                "Date": dt_raw,
                "Open": item.get("open"),
                "High": item.get("high"),
                "Low": item.get("low"),
                "Close": item.get("close"),
                "Volume": item.get("volume"),
            }
        )

    if not records:
        return pd.DataFrame(columns=["Date", "Open", "High", "Low", "Close", "Volume"])
    return pd.DataFrame.from_records(records)


def fetch_stooq_history(
    stooq_symbol: str,
    start_date: str,
    end_date: str,
    timeout: float = 10.0,
) -> pd.DataFrame:
    """Coleta histórico diário CSV no Stooq com detecção de timeout e rate limit."""
    url = STOOQ_CSV_URL.format(symbol=stooq_symbol.strip().lower())
    headers = {"User-Agent": "ai-terminal/0.1 (cross-validation)"}
    try:
        resp = requests.get(url, headers=headers, timeout=timeout)
    except requests.Timeout as exc:
        raise StooqFetchError(f"Timeout ao consultar Stooq ({stooq_symbol}): {exc}") from exc
    except requests.RequestException as exc:
        raise StooqFetchError(f"Erro HTTP/rede ao consultar Stooq ({stooq_symbol}): {exc}") from exc

    if resp.status_code == 429:
        raise StooqRateLimitError(f"Stooq HTTP 429 (rate limit) para {stooq_symbol}.")
    if resp.status_code >= 400:
        raise StooqFetchError(f"Stooq retornou HTTP {resp.status_code} para {stooq_symbol}.")

    body = resp.text.strip()
    if not body:
        raise StooqFetchError(f"Stooq retornou resposta vazia para {stooq_symbol}.")
    lower_body = body.lower()
    if "exceeded the daily hits limit" in lower_body or "daily hits limit" in lower_body:
        raise StooqRateLimitError("Stooq retornou 'Exceeded the daily hits limit'.")
    if lower_body.startswith("<!doctype") or lower_body.startswith("<html"):
        raise StooqFetchError(f"Stooq retornou HTML inesperado para {stooq_symbol}.")
    if "no data" in lower_body:
        return pd.DataFrame(columns=["Date", "Open", "High", "Low", "Close", "Volume"])

    try:
        df = pd.read_csv(io.StringIO(body))
    except Exception as exc:
        raise StooqFetchError(f"Falha ao parsear CSV do Stooq para {stooq_symbol}: {exc}") from exc

    if "Date" not in df.columns or "Close" not in df.columns:
        raise StooqFetchError(f"CSV do Stooq sem colunas esperadas Date/Close para {stooq_symbol}.")

    df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
    df = df.dropna(subset=["Date", "Close"])
    df = df[(df["Date"] >= pd.Timestamp(start_date)) & (df["Date"] <= pd.Timestamp(end_date))]
    return df


def _is_series_active(
    norm_df: pd.DataFrame,
    end_date: str,
    max_stale_calendar_days: int = 21,
) -> tuple[bool, str]:
    """Verifica se uma série normalizada tem dados válidos e atualizados (não delistada)."""
    if norm_df.empty:
        return False, "sem_dados"
    last_date_str = str(norm_df["data_pregao"].iloc[-1])
    end_dt = date.fromisoformat(end_date)
    last_dt = date.fromisoformat(last_date_str)
    stale_days = (end_dt - last_dt).days
    if stale_days > max_stale_calendar_days:
        return False, f"obsoleto_ou_delistado(ultimo_pregao={last_date_str}, atraso_dias={stale_days})"
    return True, f"ativo(ultimo_pregao={last_date_str}, linhas={len(norm_df)})"


def resolve_price_symbol(
    conn: sqlite3.Connection,
    asset: dict[str, Any],
    *,
    start_date: str,
    end_date: str,
    fetcher: PriceFetcher,
    run_id: int | None = None,
    max_stale_calendar_days: int = 21,
) -> tuple[str | None, pd.DataFrame, dict[str, Any]]:
    """Valida símbolo de preço de ativos com ``validar_simbolo_preco=1`` (ex.: ABB -> ABBNY).

    Regras:
    - Testa os símbolos candidatos na ordem configurada (``ticker_fonte_preco`` +
      ``flags.ticker_fonte_preco_alternativos``). Para ``ABB``, garante também a verificação de
      status do símbolo NYSE ``ABB`` e fallback ``ABBNY`` / ``ABBN.SW``.
    - Rejeita símbolos vazios, com exceção ou obsoletos/delistados (último pregão antigo).
    - Regista sempre o resultado detalhado em ``qualidade_dados_log`` e atualiza
      ``cfg_ativos.ticker_fonte_preco`` se um fallback distinto for escolhido.
    """
    ticker = str(asset["ticker"])
    primary = str(asset["ticker_fonte_preco"])
    flags = json.loads(asset.get("flags_json") or "{}")
    alt_list = list(flags.get("ticker_fonte_preco_alternativos", []) or [])

    candidates: list[str] = []
    for sym in [primary, *alt_list]:
        if sym and sym not in candidates:
            candidates.append(sym)
    if ticker.upper() == "ABB":
        for extra in ("ABBNY", "ABBN.SW", "ABB"):
            if extra not in candidates:
                candidates.append(extra)

    attempts: list[dict[str, Any]] = []
    chosen_symbol: str | None = None
    chosen_df = _normalize_ohlcv_dataframe(None)
    chosen_invalid_close_dates: list[str] = []

    # Para ABB, se o primário configurado já for ABBNY, verifica também o status de 'ABB' (NYSE)
    # para documentar explicitamente a delistagem/falha da NYSE em qualidade_dados_log.
    nyse_probe: dict[str, Any] | None = None
    if ticker.upper() == "ABB" and primary.upper() != "ABB":
        try:
            raw_nyse = fetcher("ABB", start_date, end_date)
            norm_nyse = _normalize_ohlcv_dataframe(raw_nyse, symbol="ABB")
            active_nyse, reason_nyse = _is_series_active(
                norm_nyse, end_date=end_date, max_stale_calendar_days=max_stale_calendar_days
            )
            nyse_probe = {
                "simbolo": "ABB",
                "ativo": active_nyse,
                "motivo": reason_nyse,
                "linhas": int(len(norm_nyse)),
            }
        except Exception as exc:
            nyse_probe = {
                "simbolo": "ABB",
                "ativo": False,
                "motivo": f"erro({type(exc).__name__}: {exc})",
                "linhas": 0,
            }

    for candidate in candidates:
        if nyse_probe is not None and candidate.upper() == "ABB":
            attempts.append(nyse_probe)
            continue
        try:
            raw_df = fetcher(candidate, start_date, end_date)
            invalid_dates = _detect_dropped_invalid_close_dates(raw_df, symbol=candidate)
            norm_df = _normalize_ohlcv_dataframe(raw_df, symbol=candidate)
            active, reason = _is_series_active(
                norm_df, end_date=end_date, max_stale_calendar_days=max_stale_calendar_days
            )
            attempts.append(
                {
                    "simbolo": candidate,
                    "ativo": active,
                    "motivo": reason,
                    "linhas": int(len(norm_df)),
                    "data_inicial": str(norm_df["data_pregao"].iloc[0]) if not norm_df.empty else None,
                    "data_final": str(norm_df["data_pregao"].iloc[-1]) if not norm_df.empty else None,
                    "datas_close_invalido": invalid_dates,
                }
            )
            if active:
                chosen_symbol = candidate
                chosen_df = norm_df
                chosen_invalid_close_dates = invalid_dates
                break
        except Exception as exc:
            attempts.append(
                {
                    "simbolo": candidate,
                    "ativo": False,
                    "motivo": f"erro({type(exc).__name__}: {exc})",
                    "linhas": 0,
                }
            )

    used_fallback = chosen_symbol is not None and chosen_symbol != primary
    if chosen_symbol is None:
        severidade = "ERRO"
        status_validacao = "FALHA"
    elif used_fallback or (ticker.upper() == "ABB" and chosen_symbol.upper() != "ABB"):
        severidade = "ALERTA" if used_fallback else "INFO"
        status_validacao = "FALLBACK_ATIVADO" if used_fallback else "VALIDADO_FALLBACK_CONFIGURADO"
    else:
        severidade = "INFO"
        status_validacao = "VALIDADO_PRIMARIO"

    validation_report: dict[str, Any] = {
        "ticker": ticker,
        "simbolo_configurado": primary,
        "simbolo_validado": chosen_symbol,
        "fallback_ativado": used_fallback,
        "status": status_validacao,
        "nyse_probe": nyse_probe,
        "datas_close_invalido": chosen_invalid_close_dates,
        "tentativas": attempts,
    }

    if chosen_symbol is not None and chosen_symbol != primary:
        with transaction(conn):
            conn.execute(
                "UPDATE cfg_ativos SET ticker_fonte_preco = ?, atualizado_em = ? WHERE ticker = ?",
                (chosen_symbol, utc_now_iso(), ticker),
            )

    log_quality_event(
        conn,
        run_id=run_id,
        entidade="ATIVO",
        chave_entidade=ticker,
        severidade=severidade,
        regra="VALIDACAO_SIMBOLO_PRECO",
        detalhes=validation_report,
    )

    return chosen_symbol, chosen_df, validation_report


def insert_daily_prices(
    conn: sqlite3.Connection,
    *,
    ticker: str,
    norm_df: pd.DataFrame,
    fonte: str = "YFINANCE",
    moeda: str = "USD",
    run_id: int | None = None,
) -> tuple[int, int]:
    """Insere séries normalizadas em ``precos_diarios`` de forma append-only e idempotente.

    Disciplina de imutabilidade histórica + encadeamento prospectivo (*forward-anchored*):
    - Datas já registradas para ``(ticker, fonte)`` em ``vw_precos_diarios_atuais`` nunca são
      re-inseridas/mutadas retroativamente (evita tanto o degrau da janela móvel de 16 meses
      em dias ex-dividendo quanto ruído de ponto flutuante ~1e-7 no ``Adj Close`` do Yahoo Finance).
    - Para datas novas, calcula-se o multiplicador de ponte na última data de sobreposição
      (``anchor_date``): ``M = close_ajustado_db(anchor) / (close_bruto_yf(anchor) * fator_yf(anchor))``.
      O novo ``fator_ajuste = round(fator_yf * M, 8)`` preserva retornos totais exatos em eventos
      de dividendos e desdobramentos (*splits*) sem alterar o histórico já consolidado.
    """
    if norm_df.empty:
        return 0, 0

    existing_rows = conn.execute(
        """
        SELECT data_pregao, close_ajustado
        FROM vw_precos_diarios_atuais
        WHERE ticker = ? AND fonte = ?
        ORDER BY data_pregao ASC
        """,
        (ticker, fonte),
    ).fetchall()
    existing_adj_by_date: dict[str, float] = {
        str(r["data_pregao"]): float(r["close_ajustado"])
        for r in existing_rows
        if r["close_ajustado"] is not None and float(r["close_ajustado"]) > 0
    }

    scale_mult = 1.0
    if existing_adj_by_date:
        anchor_row: Any = None
        for row in norm_df.itertuples(index=False):
            dt = str(row.data_pregao)
            if dt in existing_adj_by_date:
                if anchor_row is None or dt > str(anchor_row.data_pregao):
                    anchor_row = row
        if anchor_row is not None:
            db_adj = existing_adj_by_date[str(anchor_row.data_pregao)]
            yf_adj = float(anchor_row.close_bruto) * float(anchor_row.fator_ajuste)
            if db_adj > 0.0 and yf_adj > 0.0:
                candidate_mult = db_adj / yf_adj
                if math.isfinite(candidate_mult) and candidate_mult > 0.0:
                    scale_mult = 1.0 if abs(candidate_mult - 1.0) <= 1e-9 else candidate_mult

    inserted = 0
    ignored = 0
    now = utc_now_iso()
    sql = """
        INSERT OR IGNORE INTO precos_diarios (
            ticker, data_pregao, fonte, open_bruto, high_bruto, low_bruto,
            close_bruto, fator_ajuste, volume, moeda, run_id, coletado_em
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """

    with transaction(conn):
        for row in norm_df.itertuples(index=False):
            dt = str(row.data_pregao)
            if dt in existing_adj_by_date:
                ignored += 1
                continue
            raw_fator = float(row.fator_ajuste)
            fator_eff = raw_fator if scale_mult == 1.0 else round(raw_fator * scale_mult, 8)
            if not math.isfinite(fator_eff) or fator_eff <= 0.0:
                fator_eff = raw_fator
            cur = conn.execute(
                sql,
                (
                    ticker,
                    dt,
                    fonte,
                    None if pd.isna(row.open_bruto) else float(row.open_bruto),
                    None if pd.isna(row.high_bruto) else float(row.high_bruto),
                    None if pd.isna(row.low_bruto) else float(row.low_bruto),
                    float(row.close_bruto),
                    fator_eff,
                    None if pd.isna(row.volume) else float(row.volume),
                    moeda,
                    run_id,
                    now,
                ),
            )
            if cur.rowcount > 0:
                inserted += 1
                existing_adj_by_date[dt] = float(row.close_bruto) * fator_eff
            else:
                ignored += 1

    return inserted, ignored


def _build_reference_trading_calendar(
    conn: sqlite3.Connection,
    fonte: str = "YFINANCE",
) -> list[str] | None:
    """Deriva o calendário de pregões dos EUA a partir de SPX/RSP ou maioria dos ativos não-OTC."""
    bench_rows = conn.execute(
        """
        SELECT DISTINCT data_pregao
        FROM vw_precos_diarios_atuais
        WHERE fonte = ? AND ticker = 'SPX'
        ORDER BY data_pregao ASC
        """,
        (fonte,),
    ).fetchall()
    if len(bench_rows) >= 5:
        return [str(r["data_pregao"]) for r in bench_rows]

    non_otc_total = conn.execute(
        """
        SELECT COUNT(DISTINCT p.ticker)
        FROM vw_precos_diarios_atuais p
        JOIN cfg_ativos a ON a.ticker = p.ticker
        WHERE p.fonte = ? AND a.otc = 0
        """,
        (fonte,),
    ).fetchone()[0]

    if non_otc_total >= 3:
        min_presence = max(2, math.ceil(non_otc_total * 0.5))
        rows = conn.execute(
            """
            SELECT p.data_pregao
            FROM vw_precos_diarios_atuais p
            JOIN cfg_ativos a ON a.ticker = p.ticker
            WHERE p.fonte = ? AND a.otc = 0
            GROUP BY p.data_pregao
            HAVING COUNT(DISTINCT p.ticker) >= ?
            ORDER BY p.data_pregao ASC
            """,
            (fonte, min_presence),
        ).fetchall()
        if rows:
            return [str(r["data_pregao"]) for r in rows]

    return None


def _count_missing_business_days(
    prev_date: str,
    curr_date: str,
    ref_calendar: list[str] | None = None,
    ref_index: dict[str, int] | None = None,
) -> int:
    """Conta dias úteis / pregões faltantes estritamente entre ``prev_date`` e ``curr_date``."""
    if ref_calendar is not None and ref_index is not None:
        if prev_date in ref_index and curr_date in ref_index:
            return max(0, ref_index[curr_date] - ref_index[prev_date] - 1)
        return sum(1 for d in ref_calendar if prev_date < d < curr_date)

    # Fallback: dias úteis seg-sex (útil em testes unitários isolados sem calendário completo)
    busdays = int(np.busday_count(prev_date, curr_date))
    return max(0, busdays - 1)


def check_price_gaps(
    conn: sqlite3.Connection,
    *,
    run_id: int | None = None,
    reference_dates: Sequence[str] | None = None,
    fonte: str = "YFINANCE",
    tickers: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Verifica violações de ``gap_max_dias_uteis`` por ativo e loga em ``qualidade_dados_log``.

    Regras:
    - Padrão: ``gap_max_dias_uteis = 1``.
    - ADRs OTC de ``ROBOTICA`` (``ABB``, ``FANUY``): ``gap_max_dias_uteis = 3``.
    - Datas anteriores ao primeiro pregão do ativo (ex.: pré-IPO de ``CRWV``) não são gaps.
    """
    ref_cal = sorted(set(reference_dates)) if reference_dates else _build_reference_trading_calendar(conn, fonte=fonte)
    ref_idx = {d: i for i, d in enumerate(ref_cal)} if ref_cal else None

    if tickers:
        placeholders = ",".join("?" for _ in tickers)
        assets = conn.execute(
            f"""
            SELECT ticker, cesta_codigo, otc, gap_max_dias_uteis
            FROM cfg_ativos
            WHERE ativo = 1 AND ticker IN ({placeholders})
            ORDER BY ticker ASC
            """,
            list(tickers),
        ).fetchall()
    else:
        assets = conn.execute(
            """
            SELECT ticker, cesta_codigo, otc, gap_max_dias_uteis
            FROM cfg_ativos
            WHERE ativo = 1
            ORDER BY ticker ASC
            """
        ).fetchall()

    violations: list[dict[str, Any]] = []
    by_ticker: dict[str, dict[str, Any]] = {}

    for asset in assets:
        ticker = str(asset["ticker"])
        gap_max = int(asset["gap_max_dias_uteis"])
        date_rows = conn.execute(
            """
            SELECT DISTINCT data_pregao
            FROM vw_precos_diarios_atuais
            WHERE ticker = ? AND fonte = ?
            ORDER BY data_pregao ASC
            """,
            (ticker, fonte),
        ).fetchall()
        dates = [str(r["data_pregao"]) for r in date_rows]

        if not dates:
            detail = {
                "ticker": ticker,
                "cesta": asset["cesta_codigo"],
                "gap_max_dias_uteis": gap_max,
                "motivo": "sem_precos_disponiveis",
            }
            log_quality_event(
                conn,
                run_id=run_id,
                entidade="PRECO_DIARIO",
                chave_entidade=ticker,
                severidade="ERRO",
                regra="SEM_DADOS_PRECO",
                detalhes=detail,
            )
            by_ticker[ticker] = {
                "cesta": asset["cesta_codigo"],
                "gap_max_dias_uteis": gap_max,
                "n_pregoes": 0,
                "max_gap_observado": None,
                "violacoes": [],
            }
            continue

        ticker_violations: list[dict[str, Any]] = []
        max_gap_seen = 0

        for prev_d, curr_d in zip(dates, dates[1:]):
            missing = _count_missing_business_days(prev_d, curr_d, ref_cal, ref_idx)
            if missing > max_gap_seen:
                max_gap_seen = missing
            if missing > gap_max:
                v = {
                    "ticker": ticker,
                    "cesta": asset["cesta_codigo"],
                    "tipo": "GAP_INTERNO",
                    "data_anterior": prev_d,
                    "data_seguinte": curr_d,
                    "dias_uteis_faltantes": missing,
                    "gap_max_dias_uteis": gap_max,
                }
                ticker_violations.append(v)
                violations.append(v)
                log_quality_event(
                    conn,
                    run_id=run_id,
                    entidade="PRECO_DIARIO",
                    chave_entidade=ticker,
                    severidade="ALERTA",
                    regra="GAP_MAX_DIAS_UTEIS",
                    detalhes=v,
                )

        # Checa gap no fim da série contra o calendário de referência
        if ref_cal:
            last_d = dates[-1]
            cal_end = ref_cal[-1]
            if last_d < cal_end:
                trailing_missing = sum(1 for d in ref_cal if d > last_d)
                if trailing_missing > max_gap_seen:
                    max_gap_seen = trailing_missing
                if trailing_missing > gap_max:
                    v = {
                        "ticker": ticker,
                        "cesta": asset["cesta_codigo"],
                        "tipo": "GAP_FINAL_SERIE",
                        "data_anterior": last_d,
                        "data_seguinte": cal_end,
                        "dias_uteis_faltantes": trailing_missing,
                        "gap_max_dias_uteis": gap_max,
                    }
                    ticker_violations.append(v)
                    violations.append(v)
                    log_quality_event(
                        conn,
                        run_id=run_id,
                        entidade="PRECO_DIARIO",
                        chave_entidade=ticker,
                        severidade="ALERTA",
                        regra="GAP_MAX_DIAS_UTEIS",
                        detalhes=v,
                    )

        by_ticker[ticker] = {
            "cesta": asset["cesta_codigo"],
            "gap_max_dias_uteis": gap_max,
            "n_pregoes": len(dates),
            "data_inicial": dates[0],
            "data_final": dates[-1],
            "max_gap_observado": max_gap_seen,
            "violacoes": ticker_violations,
        }

    return {
        "total_ativos_verificados": len(assets),
        "total_violacoes": len(violations),
        "violacoes": violations,
        "por_ticker": by_ticker,
        "calendario_referencia_dias": len(ref_cal) if ref_cal else 0,
    }


def _get_stooq_tolerance_pct(conn: sqlite3.Connection) -> float | None:
    row = conn.execute(
        "SELECT valor_json FROM cfg_limiares WHERE chave = 'camada_a_preco'"
    ).fetchone()
    if row is None:
        return None
    payload = json.loads(row["valor_json"])
    tol = payload.get("tolerancia_desvio_stooq_pct")
    return float(tol) if tol is not None else None


def cross_validate_stooq(
    conn: sqlite3.Connection,
    *,
    run_id: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    tickers: Sequence[str] | None = None,
    sample_size: int = 8,
    max_days_per_ticker: int = 5,
    timeout: float = 10.0,
    stooq_fetcher: StooqFetcher | None = None,
) -> dict[str, Any]:
    """Executa verificação cruzada via Stooq e grava em ``precos_validacao_cruzada``.

    Totalmente tolerante a falhas: timeouts, erros HTTP ou rate limits são logados em
    ``qualidade_dados_log`` e nunca derrubam a ingestão principal.
    """
    fetcher = stooq_fetcher or fetch_stooq_history
    tolerancia_pct = _get_stooq_tolerance_pct(conn)
    win_start, win_end = _compute_date_window(
        months=DEFAULT_HISTORY_MONTHS,
        start_date=start_date,
        end_date=end_date,
    )

    if tickers is not None:
        target_tickers = [t.upper() for t in tickers]
    else:
        default_candidates = list(DEFAULT_STOOQ_SAMPLE_TICKERS[: max(1, sample_size)])
        existing = {
            str(r["ticker"])
            for r in conn.execute("SELECT ticker FROM cfg_ativos WHERE ativo = 1 AND ticker_stooq IS NOT NULL").fetchall()
        }
        target_tickers = [t for t in default_candidates if t in existing]
        if len(target_tickers) < sample_size:
            extras = [
                str(r["ticker"])
                for r in conn.execute(
                    "SELECT ticker FROM cfg_ativos WHERE ativo = 1 AND ticker_stooq IS NOT NULL ORDER BY ticker ASC"
                ).fetchall()
                if str(r["ticker"]) not in target_tickers
            ]
            target_tickers.extend(extras[: max(0, sample_size - len(target_tickers))])

    placeholders = ",".join("?" for _ in target_tickers) if target_tickers else "''"
    asset_rows = (
        conn.execute(
            f"SELECT ticker, ticker_stooq FROM cfg_ativos WHERE ticker IN ({placeholders})",
            target_tickers,
        ).fetchall()
        if target_tickers
        else []
    )
    stooq_by_ticker = {str(r["ticker"]): r["ticker_stooq"] for r in asset_rows}

    summary: dict[str, Any] = {
        "tickers_alvo": target_tickers,
        "tickers_consultados": 0,
        "pares_gravados": 0,
        "sem_par": 0,
        "divergentes": 0,
        "ok": 0,
        "pendente_calibracao": 0,
        "falhas_coleta": 0,
        "rate_limited": False,
        "desvios_pct": [],
        "desvio_medio_pct": None,
        "desvio_max_pct": None,
        "tolerancia_pct": tolerancia_pct,
        "status_resumo": "NAO_EXECUTADO",
    }

    consecutive_errors = 0
    max_consecutive_errors = 3
    verificado_em = utc_now_iso()

    for ticker in target_tickers:
        stooq_sym = stooq_by_ticker.get(ticker)
        if not stooq_sym:
            continue

        yf_rows = conn.execute(
            """
            SELECT data_pregao, close_bruto, close_ajustado
            FROM vw_precos_diarios_atuais
            WHERE ticker = ? AND fonte = 'YFINANCE'
            ORDER BY data_pregao DESC
            LIMIT ?
            """,
            (ticker, int(max_days_per_ticker)),
        ).fetchall()
        if not yf_rows:
            continue

        summary["tickers_consultados"] += 1
        try:
            stooq_raw = fetcher(stooq_sym, win_start, win_end, timeout)
            consecutive_errors = 0
        except StooqRateLimitError as exc:
            summary["rate_limited"] = True
            summary["falhas_coleta"] += 1
            log_quality_event(
                conn,
                run_id=run_id,
                entidade="VALIDACAO_STOOQ",
                chave_entidade=ticker,
                severidade="ALERTA",
                regra="STOOQ_RATE_LIMIT",
                detalhes={"ticker": ticker, "ticker_stooq": stooq_sym, "erro": str(exc)},
            )
            break
        except Exception as exc:
            summary["falhas_coleta"] += 1
            consecutive_errors += 1
            log_quality_event(
                conn,
                run_id=run_id,
                entidade="VALIDACAO_STOOQ",
                chave_entidade=ticker,
                severidade="ALERTA",
                regra="STOOQ_FALHA_COLETA",
                detalhes={"ticker": ticker, "ticker_stooq": stooq_sym, "erro": str(exc)},
            )
            if consecutive_errors >= max_consecutive_errors:
                log_quality_event(
                    conn,
                    run_id=run_id,
                    entidade="VALIDACAO_STOOQ",
                    chave_entidade="STOOQ",
                    severidade="ALERTA",
                    regra="STOOQ_CIRCUIT_BREAKER",
                    detalhes={
                        "motivo": f"{consecutive_errors} falhas consecutivas; interrompendo amostra Stooq sem afetar ingestao principal."
                    },
                )
                break
            continue

        stooq_norm = _normalize_ohlcv_dataframe(stooq_raw, symbol=stooq_sym)
        stooq_close_map = {
            str(r.data_pregao): float(r.close_bruto) for r in stooq_norm.itertuples(index=False)
        }

        with transaction(conn):
            for yf_row in yf_rows:
                dt_str = str(yf_row["data_pregao"])
                # Nas datas mais recentes o fechamento do Stooq coincide com o preço bruto de mercado
                # (fator_ajuste pode ser > 1.0 após encadeamento prospectivo de dividendos/splits).
                close_yf = float(yf_row["close_bruto"])
                close_stooq = stooq_close_map.get(dt_str)

                if close_stooq is None or close_stooq <= 0:
                    desvio_pct = None
                    status = "SEM_PAR"
                    summary["sem_par"] += 1
                else:
                    desvio_pct = round(abs(close_yf - close_stooq) / close_stooq * 100.0, 6)
                    summary["desvios_pct"].append(desvio_pct)
                    if tolerancia_pct is None:
                        status = "PENDENTE_CALIBRACAO"
                        summary["pendente_calibracao"] += 1
                    elif desvio_pct <= tolerancia_pct:
                        status = "OK"
                        summary["ok"] += 1
                    else:
                        status = "DIVERGENTE"
                        summary["divergentes"] += 1

                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO precos_validacao_cruzada (
                        ticker, data_pregao, close_yfinance, close_stooq,
                        desvio_pct, tolerancia_pct, status, run_id, verificado_em
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ticker,
                        dt_str,
                        close_yf,
                        close_stooq,
                        desvio_pct,
                        tolerancia_pct,
                        status,
                        run_id,
                        verificado_em,
                    ),
                )
                if cur.rowcount > 0:
                    summary["pares_gravados"] += 1

    desvios = summary.pop("desvios_pct")
    if desvios:
        summary["desvio_medio_pct"] = round(float(sum(desvios) / len(desvios)), 4)
        summary["desvio_max_pct"] = round(float(max(desvios)), 4)

    if summary["rate_limited"]:
        summary["status_resumo"] = (
            "PARCIAL_RATE_LIMIT" if summary["pares_gravados"] > 0 else "INDISPONIVEL_RATE_LIMIT"
        )
    elif summary["pares_gravados"] > 0 and summary["falhas_coleta"] == 0:
        summary["status_resumo"] = "OK_PENDENTE_CALIBRACAO" if tolerancia_pct is None else "OK"
    elif summary["pares_gravados"] > 0:
        summary["status_resumo"] = "PARCIAL_COM_AVISOS"
    elif summary["falhas_coleta"] > 0:
        summary["status_resumo"] = "INDISPONIVEL_COM_AVISO"
    else:
        summary["status_resumo"] = "SEM_DADOS"

    return summary


def ingest_prices(
    conn: sqlite3.Connection,
    *,
    months: int = DEFAULT_HISTORY_MONTHS,
    start_date: str | None = None,
    end_date: str | None = None,
    tickers: Sequence[str] | None = None,
    include_benchmarks: bool = True,
    run_stooq_validation: bool = True,
    stooq_sample_size: int = 8,
    stooq_tickers: Sequence[str] | None = None,
    stooq_timeout: float = 10.0,
    yfinance_fetcher: PriceFetcher | None = None,
    stooq_fetcher: StooqFetcher | None = None,
    tiingo_fetcher: PriceFetcher | None = None,
    fred_benchmark_fetcher: PriceFetcher | None = None,
    twelvedata_fetcher: PriceFetcher | None = None,
    enable_fallback: bool | None = None,
    now_utc: datetime | None = None,
    tipo_execucao: str = "MANUAL",
) -> dict[str, Any]:
    """Executa pipeline completo de ingestão de preços (Camada A) com cascata de fallback em 3 níveis."""
    win_start, win_end = _compute_date_window(months=months, start_date=start_date, end_date=end_date)
    yf_fetcher = yfinance_fetcher or fetch_yfinance_history

    # Em testes unitários legados que injetam apenas yfinance_fetcher sem fallback fetchers,
    # desativa chamadas HTTP de fallback por padrão para preservar isolamento 100% offline.
    has_injected_fallback = any(
        f is not None for f in (tiingo_fetcher, fred_benchmark_fetcher, twelvedata_fetcher)
    )
    if enable_fallback is None:
        fallback_enabled = (yfinance_fetcher is None) or has_injected_fallback
    else:
        fallback_enabled = bool(enable_fallback)

    ny_today, us_session_open = _us_market_session_info(now_utc=now_utc)
    if us_session_open and win_end >= ny_today:
        effective_end = (date.fromisoformat(ny_today) - timedelta(days=1)).isoformat()
        if effective_end < win_start:
            effective_end = win_end
    else:
        effective_end = win_end

    td_rate_limiter = _TwelveDataRateLimiter()

    def _call_tiingo(sym: str, s_dt: str, e_dt: str) -> pd.DataFrame:
        if tiingo_fetcher is not None:
            return tiingo_fetcher(sym, s_dt, e_dt)
        return fetch_tiingo_history(sym, s_dt, e_dt)

    def _call_fred_bench(code: str, s_dt: str, e_dt: str) -> pd.DataFrame:
        if fred_benchmark_fetcher is not None:
            return fred_benchmark_fetcher(code, s_dt, e_dt)
        return fetch_fred_benchmark_history(code, s_dt, e_dt)

    def _call_twelvedata(sym: str, s_dt: str, e_dt: str) -> pd.DataFrame:
        if twelvedata_fetcher is not None:
            return twelvedata_fetcher(sym, s_dt, e_dt)
        return fetch_twelvedata_history(sym, s_dt, e_dt, rate_limiter=td_rate_limiter)

    run_id = start_ingestion_run(
        conn,
        fonte="YFINANCE",
        tipo_execucao=tipo_execucao,
        parametros={
            "start_date": win_start,
            "end_date": win_end,
            "months": months,
            "include_benchmarks": include_benchmarks,
            "run_stooq_validation": run_stooq_validation,
            "stooq_sample_size": stooq_sample_size,
            "fallback_enabled": fallback_enabled,
            "tickers": list(tickers) if tickers else "ALL_40",
        },
    )

    total_inserted = 0
    total_ignored = 0
    assets_ok = 0
    assets_failed: list[str] = []
    benchmarks_ok = 0
    benchmarks_failed: list[str] = []
    symbol_validations: dict[str, dict[str, Any]] = {}
    fonte_por_ticker: dict[str, str] = {}
    fallback_counts: dict[str, int] = {
        "yfinance": 0,
        "tiingo": 0,
        "fred": 0,
        "twelvedata": 0,
        "stooq": 0,
        "falha": 0,
    }
    tickers_com_fallback: list[dict[str, Any]] = []
    skipped_missing_keys: set[str] = set()
    logged_missing_keys: set[str] = set()

    def _record_missing_key(provider_name: str, env_var: str, exc_msg: str) -> None:
        skipped_missing_keys.add(provider_name)
        if provider_name not in logged_missing_keys:
            logged_missing_keys.add(provider_name)
            log_quality_event(
                conn,
                run_id=run_id,
                entidade="PRECO_FALLBACK",
                chave_entidade=provider_name,
                severidade="INFO",
                regra="FALLBACK_CHAVE_AUSENTE",
                detalhes={
                    "provedor": provider_name,
                    "env": env_var,
                    "motivo": "skip_chave_ausente",
                    "detalhe": exc_msg,
                },
            )

    try:
        db_max_rows = conn.execute(
            """
            SELECT ticker, MAX(data_pregao) AS max_dt
            FROM vw_precos_diarios_atuais
            WHERE fonte = 'YFINANCE' AND close_bruto > 0
            GROUP BY ticker
            """
        ).fetchall()
        db_max_date_by_ticker: dict[str, str] = {
            str(r["ticker"]): str(r["max_dt"])[:10]
            for r in db_max_rows
            if r["max_dt"] is not None
        }

        if tickers:
            norm_tickers = [t.upper() for t in tickers]
            placeholders = ",".join("?" for _ in norm_tickers)
            assets = [
                dict(r)
                for r in conn.execute(
                    f"SELECT * FROM cfg_ativos WHERE ativo = 1 AND ticker IN ({placeholders}) ORDER BY ticker ASC",
                    norm_tickers,
                ).fetchall()
            ]
        else:
            assets = [
                dict(r)
                for r in conn.execute("SELECT * FROM cfg_ativos WHERE ativo = 1 ORDER BY ticker ASC").fetchall()
            ]

        benchmarks = (
            [
                dict(r)
                for r in conn.execute("SELECT * FROM cfg_benchmarks WHERE ativo = 1 ORDER BY codigo ASC").fetchall()
            ]
            if include_benchmarks
            else []
        )

        # ------------------------------------------------------------------
        # Passe 1 — Nível 1 (yfinance, inalterado) para ativos e benchmarks
        # ------------------------------------------------------------------
        pass1_items: list[dict[str, Any]] = []

        for asset in assets:
            ticker = str(asset["ticker"])
            price_sym = str(asset["ticker_fonte_preco"])
            l1_norm = _normalize_ohlcv_dataframe(None)
            l1_error: str | None = None
            dropped_invalid: list[str] = []
            resolved_sym = price_sym
            moeda = _infer_currency_from_symbol(price_sym, default="USD")

            try:
                if int(asset.get("validar_simbolo_preco", 0)) == 1:
                    chosen_symbol, norm_df, val_report = resolve_price_symbol(
                        conn,
                        asset,
                        start_date=win_start,
                        end_date=win_end,
                        fetcher=yf_fetcher,
                        run_id=run_id,
                    )
                    symbol_validations[ticker] = val_report
                    dropped_invalid = list(val_report.get("datas_close_invalido") or [])
                    if chosen_symbol is not None:
                        resolved_sym = chosen_symbol
                        moeda = _infer_currency_from_symbol(chosen_symbol, default="USD")
                        l1_norm = norm_df
                else:
                    raw_df = yf_fetcher(price_sym, win_start, win_end)
                    dropped_invalid = _detect_dropped_invalid_close_dates(raw_df, symbol=price_sym)
                    l1_norm = _normalize_ohlcv_dataframe(raw_df, symbol=price_sym)
            except Exception as exc:
                l1_error = f"{type(exc).__name__}: {exc}"

            l1_norm, dropped_intraday = _filter_open_session_bar(l1_norm, now_utc=now_utc)
            if us_session_open:
                dropped_invalid = [d for d in dropped_invalid if d < ny_today]

            l1_max_dt = str(l1_norm["data_pregao"].iloc[-1]) if not l1_norm.empty else None
            pass1_items.append(
                {
                    "kind": "ATIVO",
                    "ticker": ticker,
                    "resolved_symbol": resolved_sym,
                    "moeda": moeda,
                    "norm_df": l1_norm,
                    "l1_error": l1_error,
                    "dropped_invalid_dates": dropped_invalid,
                    "dropped_intraday": dropped_intraday,
                    "l1_max_date": l1_max_dt,
                    "db_max_date": db_max_date_by_ticker.get(ticker),
                    "validate_symbol_flag": int(asset.get("validar_simbolo_preco", 0)) == 1,
                }
            )

        for bench in benchmarks:
            codigo = str(bench["codigo"])
            price_sym = str(bench["ticker_fonte_preco"])
            l1_norm = _normalize_ohlcv_dataframe(None)
            l1_error = None
            dropped_invalid = []
            try:
                raw_df = yf_fetcher(price_sym, win_start, win_end)
                dropped_invalid = _detect_dropped_invalid_close_dates(raw_df, symbol=price_sym)
                l1_norm = _normalize_ohlcv_dataframe(raw_df, symbol=price_sym)
            except Exception as exc:
                l1_error = f"{type(exc).__name__}: {exc}"

            l1_norm, dropped_intraday = _filter_open_session_bar(l1_norm, now_utc=now_utc)
            if us_session_open:
                dropped_invalid = [d for d in dropped_invalid if d < ny_today]

            l1_max_dt = str(l1_norm["data_pregao"].iloc[-1]) if not l1_norm.empty else None
            pass1_items.append(
                {
                    "kind": "BENCHMARK",
                    "ticker": codigo,
                    "resolved_symbol": price_sym,
                    "moeda": "USD",
                    "norm_df": l1_norm,
                    "l1_error": l1_error,
                    "dropped_invalid_dates": dropped_invalid,
                    "dropped_intraday": dropped_intraday,
                    "l1_max_date": l1_max_dt,
                    "db_max_date": db_max_date_by_ticker.get(codigo),
                    "validate_symbol_flag": False,
                }
            )

        round_valid_dates = [
            str(it["l1_max_date"])
            for it in pass1_items
            if it["l1_max_date"] is not None and str(it["l1_max_date"]) <= effective_end
        ]
        round_max_valid_date: str | None = max(round_valid_dates) if round_valid_dates else None

        # Processa benchmarks antes dos ativos no Passe 2 para que eventual recuperação de SPX/NDX
        # atualize round_max_valid_date antes da avaliação dos ativos.
        ordered_items = [it for it in pass1_items if it["kind"] == "BENCHMARK"] + [
            it for it in pass1_items if it["kind"] == "ATIVO"
        ]

        recent_invalid_floor = (date.fromisoformat(effective_end) - timedelta(days=10)).isoformat()

        def _evaluate_fallback_reasons(item: dict[str, Any], cur_round_max: str | None) -> list[str]:
            reasons: list[str] = []
            l1_df: pd.DataFrame = item["norm_df"]
            l1_err: str | None = item["l1_error"]
            db_max: str | None = item["db_max_date"]
            l1_max: str | None = item["l1_max_date"]
            dropped_inv: list[str] = item["dropped_invalid_dates"]

            if l1_err is not None:
                reasons.append("l1_excecao")
            if l1_df.empty:
                reasons.append("l1_vazio")

            recent_inv = [
                d
                for d in dropped_inv
                if (db_max is not None and d > db_max) or d >= recent_invalid_floor
            ]
            if recent_inv:
                reasons.append("l1_close_invalido_recente")

            if db_max is not None:
                if l1_max is None or (l1_max <= db_max and _has_expected_business_day_after(db_max, effective_end)):
                    reasons.append("l1_sem_avanco_sobre_db")

            if cur_round_max is not None and (l1_max is None or l1_max < cur_round_max):
                reasons.append("l1_atrasado_vs_rodada")

            return reasons

        # ------------------------------------------------------------------
        # Passe 2 — Persistência Nível 1 + Cascata Fallback (Níveis 2 e 3)
        # ------------------------------------------------------------------
        for item in ordered_items:
            kind = str(item["kind"])
            ticker = str(item["ticker"])
            resolved_sym = str(item["resolved_symbol"])
            moeda = str(item["moeda"])
            l1_df: pd.DataFrame = item["norm_df"]
            l1_error: str | None = item["l1_error"]
            db_max: str | None = item["db_max_date"]
            l1_max: str | None = item["l1_max_date"]
            dropped_inv: list[str] = item["dropped_invalid_dates"]

            l1_dates: set[str] = (
                {str(d) for d in l1_df["data_pregao"].tolist()} if not l1_df.empty else set()
            )

            # Persiste primeiro barras válidas do Nível 1 (mantendo âncora histórica no banco)
            l1_ins = 0
            l1_ign = 0
            if not l1_df.empty:
                l1_ins, l1_ign = insert_daily_prices(
                    conn,
                    ticker=ticker,
                    norm_df=l1_df,
                    fonte="YFINANCE",
                    moeda=moeda,
                    run_id=run_id,
                )
                total_inserted += l1_ins
                total_ignored += l1_ign

            reasons = _evaluate_fallback_reasons(item, round_max_valid_date) if fallback_enabled else []
            fb_provider_used: str | None = None
            fb_level_used: int | None = None
            fb_inserted_total = 0
            fb_final_date: str | None = l1_max
            fb_attempts: list[dict[str, Any]] = []

            if reasons:
                fb_start, fb_end = _compute_fallback_window(
                    win_start=win_start,
                    effective_end=effective_end,
                    db_max_date=db_max,
                    has_l1_data=not l1_df.empty,
                )
                recent_inv_set = {
                    d
                    for d in dropped_inv
                    if (db_max is not None and d > db_max) or d >= recent_invalid_floor
                }

                # Define ordem dos níveis 2 e 3 para este item
                if kind == "BENCHMARK":
                    td_sym = TWELVEDATA_BENCHMARK_SYMBOLS.get(ticker, ticker)
                    levels: list[tuple[int, str, str, str, Callable[[str, str, str], pd.DataFrame]]] = [
                        (2, "FRED", "FRED_API_KEY", ticker, _call_fred_bench),
                        (3, "TWELVEDATA", "TWELVEDATA_API_KEY", td_sym, _call_twelvedata),
                    ]
                else:
                    levels = [
                        (2, "TIINGO", "TIINGO_API_KEY", resolved_sym, _call_tiingo),
                        (3, "TWELVEDATA", "TWELVEDATA_API_KEY", resolved_sym, _call_twelvedata),
                    ]

                for lvl_num, prov_name, env_var, prov_sym, prov_fn in levels:
                    try:
                        raw_fb = prov_fn(prov_sym, fb_start, fb_end)
                        fb_norm = _normalize_ohlcv_dataframe(raw_fb, symbol=prov_sym)
                        fb_norm, fb_dropped_intraday = _filter_open_session_bar(fb_norm, now_utc=now_utc)
                        if fb_norm.empty:
                            fb_attempts.append(
                                {
                                    "nivel": lvl_num,
                                    "provedor": prov_name,
                                    "simbolo": prov_sym,
                                    "status": "VAZIO",
                                    "intraday_descartado": fb_dropped_intraday,
                                }
                            )
                            continue

                        fb_dates = {str(d) for d in fb_norm["data_pregao"].tolist()}
                        fb_max_dt = str(fb_norm["data_pregao"].iloc[-1])

                        # Verifica se o fallback realmente cobriu a lacuna pendente
                        covers_gap = False
                        if l1_df.empty:
                            covers_gap = True
                        else:
                            if recent_inv_set and bool(recent_inv_set & fb_dates):
                                covers_gap = True
                            if l1_max is not None and fb_max_dt > l1_max:
                                covers_gap = True
                            if db_max is not None and fb_max_dt > db_max and fb_max_dt not in l1_dates:
                                covers_gap = True

                        if not covers_gap:
                            fb_attempts.append(
                                {
                                    "nivel": lvl_num,
                                    "provedor": prov_name,
                                    "simbolo": prov_sym,
                                    "status": "SEM_DATA_NOVA",
                                    "data_final": fb_max_dt,
                                }
                            )
                            continue

                        ins_fb, ign_fb = insert_daily_prices(
                            conn,
                            ticker=ticker,
                            norm_df=fb_norm,
                            fonte="YFINANCE",
                            moeda=moeda,
                            run_id=run_id,
                        )
                        total_inserted += ins_fb
                        total_ignored += ign_fb

                        if ins_fb > 0 or l1_df.empty:
                            fb_provider_used = prov_name
                            fb_level_used = lvl_num
                            fb_inserted_total = ins_fb
                            fb_final_date = (
                                max(fb_max_dt, l1_max) if l1_max is not None else fb_max_dt
                            )
                            inserted_new_dates = sorted(
                                d for d in fb_dates if d not in l1_dates and (db_max is None or d > db_max)
                            )
                            fb_attempts.append(
                                {
                                    "nivel": lvl_num,
                                    "provedor": prov_name,
                                    "simbolo": prov_sym,
                                    "status": "OK",
                                    "registros_inseridos": ins_fb,
                                    "data_final": fb_max_dt,
                                }
                            )
                            log_quality_event(
                                conn,
                                run_id=run_id,
                                entidade="BENCHMARK" if kind == "BENCHMARK" else "PRECO_DIARIO",
                                chave_entidade=ticker,
                                severidade="ALERTA",
                                regra="PRECO_FALLBACK_APLICADO",
                                detalhes={
                                    "ticker": ticker,
                                    "tipo": kind,
                                    "simbolo_fallback": prov_sym,
                                    "fonte_real": prov_name,
                                    "nivel_fallback": lvl_num,
                                    "slot_persistido": "YFINANCE",
                                    "motivos_disparo": reasons,
                                    "datas_close_invalido_l1": dropped_inv,
                                    "janela_fallback": [fb_start, fb_end],
                                    "datas_novas_recuperadas": inserted_new_dates,
                                    "registros_inseridos_fallback": ins_fb,
                                    "tentativas_fallback": fb_attempts,
                                },
                            )
                            if fb_final_date <= effective_end and (
                                round_max_valid_date is None or fb_final_date > round_max_valid_date
                            ):
                                round_max_valid_date = fb_final_date
                            break

                        fb_attempts.append(
                            {
                                "nivel": lvl_num,
                                "provedor": prov_name,
                                "simbolo": prov_sym,
                                "status": "JA_EXISTENTE",
                                "data_final": fb_max_dt,
                            }
                        )
                    except FallbackKeyMissingError as exc:
                        _record_missing_key(prov_name, env_var, str(exc))
                        fb_attempts.append(
                            {
                                "nivel": lvl_num,
                                "provedor": prov_name,
                                "simbolo": prov_sym,
                                "status": "SKIP_CHAVE_AUSENTE",
                                "erro": str(exc),
                            }
                        )
                    except Exception as exc:
                        fb_attempts.append(
                            {
                                "nivel": lvl_num,
                                "provedor": prov_name,
                                "simbolo": prov_sym,
                                "status": "ERRO",
                                "erro": f"{type(exc).__name__}: {exc}",
                            }
                        )

            # Contabilização final do item
            succeeded = (not l1_df.empty) or (fb_provider_used is not None)
            if succeeded:
                if kind == "BENCHMARK":
                    benchmarks_ok += 1
                else:
                    assets_ok += 1

                if fb_provider_used is not None:
                    fonte_por_ticker[ticker] = fb_provider_used
                    prov_key = fb_provider_used.lower()
                    if prov_key in fallback_counts:
                        fallback_counts[prov_key] += 1
                    tickers_com_fallback.append(
                        {
                            "ticker": ticker,
                            "tipo": kind,
                            "nivel": fb_level_used,
                            "fonte_real": fb_provider_used,
                            "simbolo": resolved_sym if kind == "ATIVO" else ticker,
                            "motivos": reasons,
                            "registros_inseridos": fb_inserted_total,
                            "data_final": fb_final_date,
                        }
                    )
                else:
                    fonte_por_ticker[ticker] = "YFINANCE"
                    fallback_counts["yfinance"] += 1
                    if reasons and fb_attempts:
                        log_quality_event(
                            conn,
                            run_id=run_id,
                            entidade="BENCHMARK" if kind == "BENCHMARK" else "PRECO_DIARIO",
                            chave_entidade=ticker,
                            severidade="ALERTA",
                            regra="PRECO_FALLBACK_SEM_RECUPERACAO",
                            detalhes={
                                "ticker": ticker,
                                "tipo": kind,
                                "motivos_disparo": reasons,
                                "datas_close_invalido_l1": dropped_inv,
                                "tentativas_fallback": fb_attempts,
                            },
                        )
            else:
                fonte_por_ticker[ticker] = "FALHA"
                fallback_counts["falha"] += 1
                if kind == "BENCHMARK":
                    benchmarks_failed.append(ticker)
                    log_quality_event(
                        conn,
                        run_id=run_id,
                        entidade="BENCHMARK",
                        chave_entidade=ticker,
                        severidade="ALERTA",
                        regra="EXCECAO_COLETA_BENCHMARK" if l1_error else "COLETA_VAZIA_BENCHMARK",
                        detalhes={
                            "benchmark": ticker,
                            "simbolo": resolved_sym,
                            "erro": l1_error,
                            "tentativas_fallback": fb_attempts,
                        },
                    )
                else:
                    assets_failed.append(ticker)
                    if not item["validate_symbol_flag"] or l1_error is not None:
                        log_quality_event(
                            conn,
                            run_id=run_id,
                            entidade="PRECO_DIARIO",
                            chave_entidade=ticker,
                            severidade="ERRO",
                            regra="EXCECAO_COLETA_YFINANCE" if l1_error else "COLETA_VAZIA_YFINANCE",
                            detalhes={
                                "ticker": ticker,
                                "simbolo": resolved_sym,
                                "start": win_start,
                                "end": win_end,
                                "erro": l1_error,
                                "tentativas_fallback": fb_attempts,
                            },
                        )

        gap_report = check_price_gaps(
            conn,
            run_id=run_id,
            fonte="YFINANCE",
            tickers=[a["ticker"] for a in assets] if tickers else None,
        )

        stooq_report: dict[str, Any] | None = None
        if run_stooq_validation:
            stooq_report = cross_validate_stooq(
                conn,
                run_id=run_id,
                start_date=win_start,
                end_date=win_end,
                tickers=stooq_tickers if stooq_tickers is not None else (list(tickers) if tickers else None),
                sample_size=stooq_sample_size,
                timeout=stooq_timeout,
                stooq_fetcher=stooq_fetcher,
            )

        if assets_ok == 0 and len(assets) > 0:
            final_status = "FALHA"
            erro_resumo = f"Nenhum ativo coletado com sucesso; falhas: {assets_failed}"
        elif assets_failed or benchmarks_failed:
            final_status = "PARCIAL"
            erro_resumo = f"Ativos com falha: {assets_failed}; Benchmarks com falha: {benchmarks_failed}"
        else:
            final_status = "SUCESSO"
            erro_resumo = None

        finish_ingestion_run(
            conn,
            run_id=run_id,
            status=final_status,
            registros_inseridos=total_inserted,
            registros_ignorados=total_ignored,
            erro_resumo=erro_resumo,
        )

        fallback_resumo = {
            "contagem_por_nivel": fallback_counts,
            "tickers_com_fallback": tickers_com_fallback,
            "provedores_pulados_sem_chave": sorted(skipped_missing_keys),
        }

        return {
            "run_id": run_id,
            "status": final_status,
            "start_date": win_start,
            "end_date": win_end,
            "ativos_ok": assets_ok,
            "ativos_falha": assets_failed,
            "benchmarks_ok": benchmarks_ok,
            "benchmarks_falha": benchmarks_failed,
            "registros_inseridos": total_inserted,
            "registros_ignorados": total_ignored,
            "validacoes_simbolo": symbol_validations,
            "fallback_resumo": fallback_resumo,
            "fonte_por_ticker": fonte_por_ticker,
            "gaps": gap_report,
            "stooq": stooq_report,
        }
    except Exception as exc:
        finish_ingestion_run(
            conn,
            run_id=run_id,
            status="FALHA",
            registros_inseridos=total_inserted,
            registros_ignorados=total_ignored,
            erro_resumo=f"{type(exc).__name__}: {exc}",
        )
        raise


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Ingestão de preços Camada A (yfinance + Stooq).")
    parser.add_argument("--db", type=Path, default=DEFAULT_LIVE_DB_PATH, help="Caminho da base SQLite.")
    parser.add_argument("--months", type=int, default=DEFAULT_HISTORY_MONTHS, help="Meses de histórico (>= 15).")
    parser.add_argument("--skip-stooq", action="store_true", help="Pula verificação cruzada no Stooq.")
    parser.add_argument("--stooq-sample", type=int, default=8, help="Número de ativos na amostra Stooq.")
    args = parser.parse_args(argv)

    conn = init_db(db_path=args.db)
    try:
        report = ingest_prices(
            conn,
            months=args.months,
            run_stooq_validation=not args.skip_stooq,
            stooq_sample_size=args.stooq_sample,
        )
        print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
