"""Coleta única de backfill 5 anos via yfinance em lotes <= 10 com teto rígido de chamadas.

Regras do contrato (SPEC_QUANT.md §1 C1, §2.5, I-2):
- Backfill único (``2021-12-01`` -> ``end_date``); zero chamadas yfinance em execuções diárias.
- Lotes ``<= 10`` tickers e teto rígido ``max_calls <= 12`` (nunca excede o orçamento, mesmo sob falhas).
- Classifica ``role = DESCRIPTIVE`` (``trade_date < validated_start``) vs. ``CROSSCHECK``
  (``trade_date >= validated_start``).
- Coleta tickers curtos (``CRWV``, ``GEV``, IPOs tardios) sem quebrar; conta ``eligible_n`` e ``short_n``.
- ``CTRL_SEMIS_EX_CESTA`` é composta por 7 ativos já presentes em ``config/universo.yaml``,
  calculada em ``stats/universe.py`` a partir dos componentes coletados aqui.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import date, timedelta
from typing import Any, Callable, Mapping, Sequence

import pandas as pd

from terminal.quant.contracts import (
    MAX_BATCH_SIZE,
    MAX_HTTP_CALLS,
    MIN_ELIGIBLE_N,
    QuantArgsError,
    QuantIngestionError,
    compute_row_sha256,
    utc_now_iso,
)
from terminal.quant.io.adapters_ro import (
    UniverseSpec,
    get_max_price_epoch,
    load_layer_a_calendar,
)
from terminal.quant.io.writer import QuantWriter

BatchDownloader = Callable[[list[str], str, str], pd.DataFrame]

CRITICAL_BENCHMARKS: frozenset[str] = frozenset({"SPX", "NDX", "RSP"})


def default_yf_batch_downloader(symbols: list[str], start_date: str, end_date: str) -> pd.DataFrame:
    """Baixa lote de até 10 tickers via ``yfinance.download`` com ``auto_adjust=False, actions=True``."""
    import yfinance as yf

    end_exclusive = (date.fromisoformat(end_date) + timedelta(days=1)).isoformat()
    return yf.download(
        tickers=symbols if len(symbols) > 1 else symbols[0],
        start=start_date,
        end=end_exclusive,
        interval="1d",
        auto_adjust=False,
        actions=True,
        group_by="ticker",
        progress=False,
        threads=False,
    )


def _extract_ticker_frame(batch_df: pd.DataFrame | None, symbol: str, batch_size: int) -> pd.DataFrame:
    """Extrai o DataFrame OHLCV de um símbolo específico a partir do retorno em lote do yfinance."""
    if batch_df is None or batch_df.empty:
        return pd.DataFrame()

    if isinstance(batch_df.columns, pd.MultiIndex):
        lvl0 = set(batch_df.columns.get_level_values(0))
        lvl1 = set(batch_df.columns.get_level_values(-1))
        if symbol in lvl0:
            sub = batch_df[symbol].copy()
        elif symbol in lvl1:
            sub = batch_df.xs(symbol, axis=1, level=-1).copy()
        elif batch_size == 1:
            sub = batch_df.copy()
            sub.columns = sub.columns.get_level_values(0)
        else:
            return pd.DataFrame()
    else:
        if batch_size == 1:
            sub = batch_df.copy()
        else:
            return pd.DataFrame()

    return sub


def _normalize_ticker_rows(
    df: pd.DataFrame,
    *,
    canonical_ticker: str,
    validated_start: str | None,
    price_epoch: int,
    fetch_id: str,
    start_date: str,
    end_date: str,
) -> list[dict[str, Any]]:
    """Normaliza OHLCV de um ticker em registros prontos para ``quant_price_raw``."""
    if df is None or df.empty:
        return []

    col_map = {str(c).strip().lower(): c for c in df.columns}
    close_col = col_map.get("close")
    if close_col is None:
        return []

    adj_col = col_map.get("adj close") or col_map.get("adj_close")
    vol_col = col_map.get("volume")
    split_col = col_map.get("stock splits") or col_map.get("split_ratio") or col_map.get("splits")

    if "date" in col_map:
        dates_raw = pd.to_datetime(df[col_map["date"]], errors="coerce")
    else:
        dates_raw = pd.to_datetime(df.index, errors="coerce")

    if getattr(dates_raw, "tz", None) is not None:
        dates_raw = dates_raw.tz_localize(None)
    elif hasattr(dates_raw, "dt") and getattr(dates_raw.dt, "tz", None) is not None:
        dates_raw = dates_raw.dt.tz_localize(None)

    def _clean_float(val: Any, digits: int | None = 6) -> float | None:
        if val is None or pd.isna(val):
            return None
        f = float(val)
        if not math.isfinite(f):
            return None
        return round(f, digits) if digits is not None else f

    by_date: dict[str, dict[str, Any]] = {}
    for pos, dt_val in enumerate(list(dates_raw)):
        if pd.isna(dt_val):
            continue
        trade_date = pd.Timestamp(dt_val).strftime("%Y-%m-%d")
        if trade_date < start_date or trade_date > end_date:
            continue

        row = df.iloc[pos]
        close_val = _clean_float(row[close_col], digits=6)
        if close_val is None or close_val <= 0.0:
            continue

        adj_val = _clean_float(row[adj_col], digits=6) if adj_col is not None else None
        if adj_val is not None and adj_val <= 0.0:
            adj_val = None

        vol_val = _clean_float(row[vol_col], digits=2) if vol_col is not None else None
        if vol_val is not None and vol_val < 0.0:
            vol_val = None

        split_raw = _clean_float(row[split_col], digits=6) if split_col is not None else None
        split_ratio = split_raw if (split_raw is not None and split_raw > 0.0) else 1.0

        role = "DESCRIPTIVE" if (validated_start is None or trade_date < validated_start) else "CROSSCHECK"

        semantic = {
            "ticker": canonical_ticker,
            "trade_date": trade_date,
            "price_epoch": int(price_epoch),
            "close": close_val,
            "adj_close": adj_val,
            "volume": vol_val,
            "split_ratio": split_ratio,
            "role": role,
        }
        by_date[trade_date] = {
            **semantic,
            "fetch_id": fetch_id,
            "row_sha256": compute_row_sha256(semantic),
        }

    return [by_date[d] for d in sorted(by_date.keys())]


def _make_deterministic_fetch_id(
    *,
    start_date: str,
    end_date: str,
    tickers: Sequence[str],
    price_epoch: int,
) -> str:
    payload = f"{start_date}|{end_date}|{price_epoch}|{','.join(sorted(tickers))}"
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    return f"yf-{start_date.replace('-', '')}-{end_date.replace('-', '')}-e{price_epoch}-{digest}"


def collect_5y_prices(
    writer: QuantWriter,
    universe: UniverseSpec,
    *,
    start_date: str,
    end_date: str,
    tickers: Sequence[str] | None = None,
    max_calls: int = MAX_HTTP_CALLS,
    rebase: bool = False,
    dry_run: bool = False,
    downloader: BatchDownloader | None = None,
) -> dict[str, Any]:
    """Executa backfill 5a em lotes <= 10 respeitando teto rígido ``max_calls <= 12``.

    Retorna relatório estruturado com contagens, warnings e linhas escritas/puladas.
    """
    if max_calls < 1 or max_calls > MAX_HTTP_CALLS:
        raise QuantArgsError(
            f"--max-calls deve estar entre 1 e {MAX_HTTP_CALLS}, recebido {max_calls}."
        )
    if start_date >= end_date:
        raise QuantArgsError(f"Janela inválida: start ({start_date}) >= end ({end_date}).")

    if tickers is None:
        target_tickers = list(universe.all_tickers)
    else:
        target_tickers = sorted({t.strip().upper() for t in tickers if t.strip()})
        unknown = [t for t in target_tickers if t not in universe.yf_symbol_map]
        if unknown:
            raise QuantArgsError(f"Tickers fora de config/universo.yaml: {unknown}")

    layer_a_cal = load_layer_a_calendar(writer.conn)
    validated_start = layer_a_cal[0] if layer_a_cal else None

    current_epoch = get_max_price_epoch(writer.conn)
    if rebase:
        price_epoch = current_epoch + 1
    else:
        price_epoch = current_epoch if current_epoch >= 1 else 1

    fetch_id = _make_deterministic_fetch_id(
        start_date=start_date,
        end_date=end_date,
        tickers=target_tickers,
        price_epoch=price_epoch,
    )

    dl = downloader or default_yf_batch_downloader
    started_at = utc_now_iso()

    calls_used = 0
    rows_by_ticker: dict[str, list[dict[str, Any]]] = {}
    failed_tickers: dict[str, str] = {}
    warnings: list[dict[str, str]] = []

    batches = [
        target_tickers[i : i + MAX_BATCH_SIZE]
        for i in range(0, len(target_tickers), MAX_BATCH_SIZE)
    ]

    def _run_batch(batch_canonical: list[str]) -> list[str]:
        nonlocal calls_used
        if calls_used >= max_calls:
            for t in batch_canonical:
                failed_tickers[t] = f"max_calls_cap_reached({max_calls})"
            return []

        symbols = [universe.yf_symbol_map[t] for t in batch_canonical]
        calls_used += 1
        try:
            raw_df = dl(symbols, start_date, end_date)
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            for t in batch_canonical:
                failed_tickers[t] = err_msg
            return list(batch_canonical)

        missing_in_batch: list[str] = []
        for canonical, sym in zip(batch_canonical, symbols):
            sub_df = _extract_ticker_frame(raw_df, sym, len(symbols))
            parsed = _normalize_ticker_rows(
                sub_df,
                canonical_ticker=canonical,
                validated_start=validated_start,
                price_epoch=price_epoch,
                fetch_id=fetch_id,
                start_date=start_date,
                end_date=end_date,
            )
            if parsed:
                rows_by_ticker[canonical] = parsed
                failed_tickers.pop(canonical, None)
            else:
                failed_tickers[canonical] = "empty_response"
                missing_in_batch.append(canonical)
        return missing_in_batch

    retry_queue: list[str] = []
    for batch in batches:
        if calls_used >= max_calls:
            for t in batch:
                failed_tickers[t] = f"max_calls_cap_reached({max_calls})"
            continue
        failed_in_batch = _run_batch(batch)
        retry_queue.extend(failed_in_batch)

    # Segunda tentativa apenas para falhas, respeitando estritamente max_calls
    if retry_queue and calls_used < max_calls:
        retry_batches = [
            retry_queue[i : i + MAX_BATCH_SIZE]
            for i in range(0, len(retry_queue), MAX_BATCH_SIZE)
        ]
        for rbatch in retry_batches:
            if calls_used >= max_calls:
                break
            _run_batch(rbatch)

    all_price_rows: list[dict[str, Any]] = []
    eligible_n = 0
    short_n = 0
    tickers_ok: list[str] = []
    for t in target_tickers:
        t_rows = rows_by_ticker.get(t, [])
        if t_rows:
            tickers_ok.append(t)
            all_price_rows.extend(t_rows)
            if len(t_rows) >= MIN_ELIGIBLE_N:
                eligible_n += 1
            else:
                short_n += 1
                warnings.append(
                    {
                        "code": "SHORT_HISTORY",
                        "detail": f"Ticker {t} coletado com {len(t_rows)} pregões (< {MIN_ELIGIBLE_N}).",
                    }
                )

    tickers_failed_list = sorted(t for t in target_tickers if t not in rows_by_ticker)
    if tickers_failed_list:
        warnings.append(
            {
                "code": "TICKERS_FAILED",
                "detail": f"Tickers sem dados na coleta: {tickers_failed_list}",
            }
        )

    critical_failed = sorted(
        t for t in tickers_failed_list if t in CRITICAL_BENCHMARKS and t in target_tickers
    )
    if critical_failed:
        fetch_status = "FAILED"
    elif tickers_failed_list:
        fetch_status = "PARTIAL"
    else:
        fetch_status = "OK"

    finished_at = utc_now_iso()
    fetch_log_row = {
        "fetch_id": fetch_id,
        "started_at_utc": started_at,
        "finished_at_utc": finished_at,
        "start_date": start_date,
        "end_date": end_date,
        "n_tickers": len(target_tickers),
        "n_http_calls": calls_used,
        "status": fetch_status,
        "detail_json": json.dumps(
            {
                "price_epoch": price_epoch,
                "rebase": rebase,
                "validated_start": validated_start,
                "tickers_ok": len(tickers_ok),
                "tickers_failed": tickers_failed_list,
                "errors": failed_tickers,
            },
            sort_keys=True,
            ensure_ascii=False,
        ),
    }

    rows_written: dict[str, int] = {}
    skipped_total = 0

    if not dry_run:
        with writer.transaction():
            w_log, s_log = writer.insert_rows_idempotent(
                "quant_fetch_log",
                [fetch_log_row],
                pk_cols=["fetch_id"],
                dry_run=False,
                check_sha256=False,
            )
            w_px, s_px = writer.insert_rows_idempotent(
                "quant_price_raw",
                all_price_rows,
                pk_cols=["ticker", "trade_date", "price_epoch"],
                dry_run=False,
                check_sha256=True,
            )
        if w_log > 0:
            rows_written["quant_fetch_log"] = w_log
        if w_px > 0:
            rows_written["quant_price_raw"] = w_px
        skipped_total = s_log + s_px
    else:
        _, s_px = writer.insert_rows_idempotent(
            "quant_price_raw",
            all_price_rows,
            pk_cols=["ticker", "trade_date", "price_epoch"],
            dry_run=True,
            check_sha256=True,
        )
        skipped_total = s_px

    result = {
        "fetch_id": fetch_id,
        "price_epoch": price_epoch,
        "validated_start": validated_start,
        "calls_used": calls_used,
        "max_calls": max_calls,
        "tickers_requested": len(target_tickers),
        "tickers_ok": len(tickers_ok),
        "tickers_failed": tickers_failed_list,
        "eligible_n": eligible_n,
        "short_n": short_n,
        "n_price_rows": len(all_price_rows),
        "status": fetch_status,
    }

    if critical_failed:
        raise QuantIngestionError(
            f"Falha crítica de coleta para benchmarks obrigatórios: {critical_failed}.",
        )

    return {
        "result": result,
        "rows_written": rows_written,
        "rows_skipped_idempotent": skipped_total,
        "warnings": warnings,
    }
