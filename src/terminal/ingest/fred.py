"""Ingestão FRED (séries FX e macro/físicas) com acesso híbrido (API JSON / CSV público) e cache local.

Disciplina do contrato v1.1 (Bloco 3A):
- Coleta append-only e idempotente (``INSERT OR IGNORE``) com cache bruto em ``cache/fred/``
  e auditoria em ``ingestao_runs`` / ``qualidade_dados_log``.
- FX em ``fx_series`` respeitando ``config/fx.yaml`` (espelhado em ``cfg_fx``):
  - ``DEXTAUS`` (``TWD``, ``MOEDA_LOCAL_POR_USD`` -> ``DIVIDIR``: ``USD = NTD / DEXTAUS``)
  - ``DEXUSEU`` (``EUR``, ``USD_POR_MOEDA_LOCAL`` -> ``MULTIPLICAR``: ``USD = EUR * DEXUSEU``)
- Macro/Físico em ``macro_series``:
  - PPI de transformadores/equipamentos elétricos no FRED (resolução de candidatas a partir de
    ``config/limiares.yaml``, ex.: ``PCU335311335311`` / ``PCU3353113353111`` / ``WPU1174``).
- Acesso híbrido: usa ``FRED_API_KEY`` do ambiente se definida; caso contrário (ou em fallback),
  utiliza o endpoint CSV público ``https://fred.stlouisfed.org/graph/fredgraph.csv?id={SERIE}``
  com timeout e backoff exponencial.
"""

from __future__ import annotations

import argparse
import calendar as py_calendar
import csv
import io
import json
import math
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Sequence

import requests

from terminal.db import (
    PROJECT_ROOT,
    convert_to_usd,
    finish_ingestion_run,
    init_db,
    start_ingestion_run,
    transaction,
    utc_now_iso,
)
from terminal.ingest.prices import DEFAULT_LIVE_DB_PATH, log_quality_event
from terminal.normalize.calendar import parse_quarter_str
from terminal.normalize.fundamentals import DEFAULT_IN_SAMPLE_CUTOFF

FRED_API_URL = "https://api.stlouisfed.org/fred/series/observations"
FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
DEFAULT_FRED_CACHE_DIR = PROJECT_ROOT / "cache" / "fred"
DEFAULT_FRED_START_DATE = "2020-01-01"
DEFAULT_CACHE_MAX_AGE_HOURS = 12.0
DEFAULT_PPI_CANDIDATES: tuple[str, ...] = ("PCU335311335311", "PCU3353113353111", "WPU1174")

_MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
_YEAR_RE = re.compile(r"^(\d{4})$")
_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})$")

FredSeriesFetcher = Callable[[str, str], list[tuple[str, float]]]


class FredFetchError(RuntimeError):
    """Erro ao baixar ou fazer parsing de uma série do FRED."""


@dataclass(frozen=True)
class FxConversionResult:
    """Resultado auditável de conversão cambial via ``fx_series`` e ``convert_to_usd``."""

    moeda_origem: str
    periodo: str
    valor_original: float
    valor_usd: float
    fx_serie: str
    fx_operacao: str
    fx_taxa: float
    fx_agregacao: str | None
    data_inicio: str
    data_fim: str
    n_obs: int


def parse_fred_csv_observations(
    csv_text: str,
    *,
    start_date: str = DEFAULT_FRED_START_DATE,
) -> list[tuple[str, float]]:
    """Faz parsing do CSV público ``fredgraph.csv`` ignorando valores ausentes ('.' ou vazios)."""
    observations: list[tuple[str, float]] = []
    reader = csv.reader(io.StringIO(csv_text))
    header = next(reader, None)
    if not header or len(header) < 2:
        raise FredFetchError("CSV FRED sem cabeçalho válido de 2 colunas.")

    start_iso = start_date.strip()[:10]
    for row in reader:
        if len(row) < 2:
            continue
        dt_str = row[0].strip()[:10]
        val_str = row[1].strip()
        if not dt_str or not _DATE_RE.match(dt_str):
            continue
        if dt_str < start_iso:
            continue
        if not val_str or val_str == ".":
            continue
        try:
            val = float(val_str)
        except ValueError:
            continue
        if not math.isfinite(val):
            continue
        observations.append((dt_str, val))

    observations.sort(key=lambda item: item[0])
    return observations


def parse_fred_json_observations(
    payload: dict[str, Any],
    *,
    start_date: str = DEFAULT_FRED_START_DATE,
) -> list[tuple[str, float]]:
    """Faz parsing da resposta JSON da API oficial FRED ``series/observations``."""
    raw_obs = payload.get("observations")
    if not isinstance(raw_obs, list):
        raise FredFetchError("JSON FRED inesperado (chave 'observations' ausente ou inválida).")

    start_iso = start_date.strip()[:10]
    observations: list[tuple[str, float]] = []
    for item in raw_obs:
        if not isinstance(item, dict):
            continue
        dt_str = str(item.get("date") or "").strip()[:10]
        val_str = str(item.get("value") or "").strip()
        if not dt_str or not _DATE_RE.match(dt_str):
            continue
        if dt_str < start_iso:
            continue
        if not val_str or val_str == ".":
            continue
        try:
            val = float(val_str)
        except ValueError:
            continue
        if not math.isfinite(val):
            continue
        observations.append((dt_str, val))

    observations.sort(key=lambda item: item[0])
    return observations


class FredClient:
    """Cliente híbrido para séries FRED (API JSON se ``FRED_API_KEY`` existir, senão CSV público)."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        cache_dir: Path | str = DEFAULT_FRED_CACHE_DIR,
        timeout: float = 30.0,
        max_retries: int = 4,
        backoff_base_seconds: float = 1.0,
        min_interval_seconds: float = 0.25,
        session: requests.Session | None = None,
    ) -> None:
        env_key = os.environ.get("FRED_API_KEY")
        resolved_key = api_key if api_key is not None else env_key
        self.api_key = resolved_key.strip() if resolved_key and resolved_key.strip() else None
        self.cache_dir = Path(cache_dir)
        self.timeout = float(timeout)
        self.max_retries = max(1, int(max_retries))
        self.backoff_base_seconds = float(backoff_base_seconds)
        self.min_interval_seconds = max(0.0, float(min_interval_seconds))
        self._session = session or requests.Session()
        self._last_request_monotonic: float | None = None

    def cache_path_for(self, series_id: str, ext: str = "csv") -> Path:
        clean_id = series_id.strip().upper()
        return self.cache_dir / f"{clean_id}.{ext}"

    def _throttle(self) -> None:
        if self.min_interval_seconds <= 0:
            return
        now = time.monotonic()
        if self._last_request_monotonic is not None:
            remaining = self.min_interval_seconds - (now - self._last_request_monotonic)
            if remaining > 0:
                time.sleep(remaining)
        self._last_request_monotonic = time.monotonic()

    def _write_cache_atomic(self, path: Path, raw_bytes: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(f"{path.suffix}.tmp")
        tmp_path.write_bytes(raw_bytes)
        tmp_path.replace(path)

    def _is_cache_fresh(self, path: Path, max_age_hours: float | None) -> bool:
        if not path.exists():
            return False
        if max_age_hours is None:
            return True
        age_seconds = time.time() - path.stat().st_mtime
        return age_seconds <= max_age_hours * 3600.0

    def _request_with_backoff(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        series_id: str,
    ) -> requests.Response:
        headers = {
            "User-Agent": "AITerminalResearch/0.2 (FRED ingestion)",
            "Accept": "application/json, text/csv, */*",
        }
        last_error = "erro desconhecido"
        for attempt in range(self.max_retries):
            self._throttle()
            try:
                resp = self._session.get(url, params=params, headers=headers, timeout=self.timeout)
            except requests.RequestException as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt + 1 < self.max_retries:
                    time.sleep(self.backoff_base_seconds * (2**attempt))
                    continue
                raise FredFetchError(f"Falha de rede ao consultar FRED ({series_id}): {last_error}") from exc

            if resp.status_code == 200:
                return resp

            if resp.status_code in (429, 500, 502, 503, 504):
                last_error = f"HTTP {resp.status_code}"
                if attempt + 1 < self.max_retries:
                    retry_after = resp.headers.get("Retry-After")
                    wait_s = (
                        float(retry_after)
                        if (retry_after and retry_after.replace(".", "", 1).isdigit())
                        else self.backoff_base_seconds * (2**attempt)
                    )
                    time.sleep(max(self.min_interval_seconds, wait_s))
                    continue
                raise FredFetchError(
                    f"FRED retornou {last_error} após {self.max_retries} tentativas para {series_id}."
                )

            raise FredFetchError(f"FRED retornou HTTP {resp.status_code} para {series_id}.")

        raise FredFetchError(f"Falha ao baixar série FRED {series_id}: {last_error}")

    def fetch_series(
        self,
        series_id: str,
        *,
        start_date: str = DEFAULT_FRED_START_DATE,
        force_refresh: bool = False,
        cache_max_age_hours: float | None = DEFAULT_CACHE_MAX_AGE_HOURS,
    ) -> tuple[list[tuple[str, float]], str, Path]:
        """Obtém observações ``[(YYYY-MM-DD, float)]`` usando API JSON ou fallback CSV público."""
        clean_id = series_id.strip().upper()
        json_cache = self.cache_path_for(clean_id, "json")
        csv_cache = self.cache_path_for(clean_id, "csv")

        if not force_refresh:
            if self._is_cache_fresh(json_cache, cache_max_age_hours):
                payload = json.loads(json_cache.read_text(encoding="utf-8"))
                return parse_fred_json_observations(payload, start_date=start_date), "CACHE_JSON", json_cache
            if self._is_cache_fresh(csv_cache, cache_max_age_hours):
                csv_text = csv_cache.read_text(encoding="utf-8")
                return parse_fred_csv_observations(csv_text, start_date=start_date), "CACHE_CSV", csv_cache

        if self.api_key:
            try:
                resp = self._request_with_backoff(
                    FRED_API_URL,
                    params={
                        "series_id": clean_id,
                        "api_key": self.api_key,
                        "file_type": "json",
                        "observation_start": start_date,
                    },
                    series_id=clean_id,
                )
                payload = resp.json()
                obs = parse_fred_json_observations(payload, start_date=start_date)
                self._write_cache_atomic(json_cache, resp.content)
                return obs, "FRED_API_JSON", json_cache
            except (FredFetchError, ValueError):
                # Fallback automático para endpoint público CSV caso a API key falhe/expira
                pass

        csv_url = FRED_CSV_URL.format(series_id=clean_id)
        resp = self._request_with_backoff(csv_url, series_id=clean_id)
        obs = parse_fred_csv_observations(resp.text, start_date=start_date)
        self._write_cache_atomic(csv_cache, resp.content)
        return obs, "FRED_CSV_PUBLICO", csv_cache


def insert_fx_observations(
    conn: sqlite3.Connection,
    *,
    serie_fred: str,
    moeda_origem: str,
    observations: Sequence[tuple[str, float]],
    run_id: int | None = None,
) -> tuple[int, int]:
    """Insere observações FX em ``fx_series`` de forma append-only e idempotente."""
    if not observations:
        return 0, 0

    now = utc_now_iso()
    inserted = 0
    ignored = 0
    with transaction(conn):
        for data_obs, taxa in observations:
            taxa_val = float(taxa)
            if not math.isfinite(taxa_val) or taxa_val <= 0:
                continue
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO fx_series (
                    serie_fred, moeda_origem, data_obs, taxa, run_id, coletado_em
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (serie_fred.upper(), moeda_origem.upper(), data_obs[:10], taxa_val, run_id, now),
            )
            if cur.rowcount > 0:
                inserted += 1
            else:
                ignored += 1
    return inserted, ignored


def insert_macro_observations(
    conn: sqlite3.Connection,
    *,
    serie_id: str,
    observations: Sequence[tuple[str, float]],
    fonte: str = "FRED",
    unidade: str = "INDEX",
    classe_dado: str = "A",
    in_sample_cutoff: str = DEFAULT_IN_SAMPLE_CUTOFF,
    run_id: int | None = None,
) -> tuple[int, int]:
    """Insere observações macro/físicas em ``macro_series`` de forma append-only e idempotente."""
    if not observations:
        return 0, 0

    now = utc_now_iso()
    inserted = 0
    ignored = 0
    with transaction(conn):
        for data_obs, valor in observations:
            val_num = float(valor)
            if not math.isfinite(val_num):
                continue
            dt_iso = data_obs[:10]
            in_sample = 1 if dt_iso <= in_sample_cutoff else 0
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO macro_series (
                    serie_id, fonte, data_obs, valor, unidade, classe_dado,
                    in_sample, run_id, coletado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    serie_id.upper(),
                    fonte,
                    dt_iso,
                    val_num,
                    unidade,
                    classe_dado,
                    in_sample,
                    run_id,
                    now,
                ),
            )
            if cur.rowcount > 0:
                inserted += 1
            else:
                ignored += 1
    return inserted, ignored


def resolve_ppi_candidates_from_db(conn: sqlite3.Connection) -> list[str]:
    """Lê candidatas do PPI de transformadores em ``cfg_limiares`` mantendo ordem determinística."""
    row = conn.execute(
        "SELECT valor_json FROM cfg_limiares WHERE chave = 'series_macro_fred'"
    ).fetchone()
    candidates: list[str] = []
    if row is not None:
        try:
            parsed = json.loads(row["valor_json"])
            ppi_cfg = parsed.get("p2_3_ppi_transformadores", {}) if isinstance(parsed, dict) else {}
            prim = ppi_cfg.get("serie_candidata_primaria")
            alts = ppi_cfg.get("series_alternativas") or []
            if prim:
                candidates.append(str(prim).strip().upper())
            for alt in alts:
                alt_s = str(alt).strip().upper()
                if alt_s and alt_s not in candidates:
                    candidates.append(alt_s)
        except (ValueError, TypeError):
            pass

    for fallback in DEFAULT_PPI_CANDIDATES:
        if fallback not in candidates:
            candidates.append(fallback)
    return candidates


def ingest_fred_data(
    conn: sqlite3.Connection,
    *,
    start_date: str = DEFAULT_FRED_START_DATE,
    cache_dir: Path | str = DEFAULT_FRED_CACHE_DIR,
    api_key: str | None = None,
    force_refresh: bool = False,
    cache_max_age_hours: float | None = DEFAULT_CACHE_MAX_AGE_HOURS,
    ppi_series_candidates: Sequence[str] | None = None,
    in_sample_cutoff: str = DEFAULT_IN_SAMPLE_CUTOFF,
    series_fetcher: FredSeriesFetcher | None = None,
    tipo_execucao: str = "MANUAL",
) -> dict[str, Any]:
    """Executa ingestão FRED completa: FX (``cfg_fx`` -> ``fx_series``) e PPI elétrico (``macro_series``)."""
    client = FredClient(api_key=api_key, cache_dir=cache_dir)
    ppi_candidates = (
        [c.strip().upper() for c in ppi_series_candidates if c.strip()]
        if ppi_series_candidates
        else resolve_ppi_candidates_from_db(conn)
    )

    fx_rows = conn.execute(
        """
        SELECT moeda_origem, serie_fred, convencao_cotacao, operacao_para_usd
        FROM cfg_fx
        ORDER BY moeda_origem ASC
        """
    ).fetchall()

    run_id = start_ingestion_run(
        conn,
        fonte="FRED",
        tipo_execucao=tipo_execucao,
        parametros={
            "start_date": start_date,
            "fx_series": [str(r["serie_fred"]) for r in fx_rows],
            "ppi_candidates": ppi_candidates,
            "modo_preferido": "FRED_API_JSON" if client.api_key else "FRED_CSV_PUBLICO",
            "cache_dir": str(cache_dir),
            "force_refresh": force_refresh,
        },
    )

    total_inserted = 0
    total_ignored = 0
    fx_report: dict[str, dict[str, Any]] = {}
    failed_series: list[str] = []
    macro_report: dict[str, Any] | None = None

    def _fetch(series_id: str) -> tuple[list[tuple[str, float]], str, str]:
        if series_fetcher is not None:
            obs = series_fetcher(series_id, start_date)
            # Persiste cache CSV sintético quando fetcher injetado (útil em testes offline)
            cache_file = client.cache_path_for(series_id, "csv")
            if not cache_file.exists():
                buf = io.StringIO()
                writer = csv.writer(buf)
                writer.writerow(["observation_date", series_id])
                for dt_s, val in obs:
                    writer.writerow([dt_s, val])
                client._write_cache_atomic(cache_file, buf.getvalue().encode("utf-8"))
            return obs, "INJECTED_FETCHER", str(cache_file)
        obs, mode, cache_path = client.fetch_series(
            series_id,
            start_date=start_date,
            force_refresh=force_refresh,
            cache_max_age_hours=cache_max_age_hours,
        )
        return obs, mode, str(cache_path)

    try:
        # 1. Séries FX (cfg_fx -> fx_series)
        for row in fx_rows:
            serie_fred = str(row["serie_fred"]).upper()
            moeda_origem = str(row["moeda_origem"]).upper()
            try:
                obs, mode, cache_file = _fetch(serie_fred)
                if not obs:
                    raise FredFetchError(f"Série FX {serie_fred} retornou 0 observações desde {start_date}.")
                ins, ign = insert_fx_observations(
                    conn,
                    serie_fred=serie_fred,
                    moeda_origem=moeda_origem,
                    observations=obs,
                    run_id=run_id,
                )
                total_inserted += ins
                total_ignored += ign
                fx_report[serie_fred] = {
                    "moeda_origem": moeda_origem,
                    "operacao_para_usd": str(row["operacao_para_usd"]),
                    "modo": mode,
                    "cache_file": cache_file,
                    "inicio": obs[0][0],
                    "fim": obs[-1][0],
                    "n_observacoes": len(obs),
                    "inseridos": ins,
                    "ignorados": ign,
                }
            except Exception as exc:
                failed_series.append(serie_fred)
                log_quality_event(
                    conn,
                    run_id=run_id,
                    entidade="FRED",
                    chave_entidade=serie_fred,
                    severidade="ERRO",
                    regra="FALHA_INGESTAO_FX",
                    detalhes={"serie": serie_fred, "moeda": moeda_origem, "erro": f"{type(exc).__name__}: {exc}"},
                )

        # 2. Série Macro PPI de transformadores (tenta candidatas em ordem, escolhe primeira ativa)
        ppi_errors: dict[str, str] = {}
        best_stale_candidate: tuple[str, list[tuple[str, float]], str, str] | None = None

        for idx, cand in enumerate(ppi_candidates):
            try:
                obs, mode, cache_file = _fetch(cand)
                if not obs:
                    ppi_errors[cand] = "0 observações desde start_date"
                    continue
                # Se uma candidata primária foi descontinuada antes de 2024 e há alternativas, tenta próxima
                last_dt = obs[-1][0]
                if last_dt < "2024-01-01" and idx + 1 < len(ppi_candidates):
                    if best_stale_candidate is None or last_dt > best_stale_candidate[1][-1][0]:
                        best_stale_candidate = (cand, obs, mode, cache_file)
                    ppi_errors[cand] = f"série aparentemente descontinuada (última obs {last_dt})"
                    continue

                ins, ign = insert_macro_observations(
                    conn,
                    serie_id=cand,
                    observations=obs,
                    fonte="FRED",
                    unidade="INDEX",
                    classe_dado="A",
                    in_sample_cutoff=in_sample_cutoff,
                    run_id=run_id,
                )
                total_inserted += ins
                total_ignored += ign
                macro_report = {
                    "serie_id": cand,
                    "modo": mode,
                    "cache_file": cache_file,
                    "inicio": obs[0][0],
                    "fim": obs[-1][0],
                    "n_observacoes": len(obs),
                    "ultimo_valor": obs[-1][1],
                    "inseridos": ins,
                    "ignorados": ign,
                    "fallback_usado": idx > 0,
                }
                if idx > 0:
                    log_quality_event(
                        conn,
                        run_id=run_id,
                        entidade="FRED",
                        chave_entidade=cand,
                        severidade="INFO",
                        regra="FRED_PPI_FALLBACK_CONFIRMADO",
                        detalhes={
                            "serie_selecionada": cand,
                            "candidatas_anteriores": ppi_errors,
                            "inicio": obs[0][0],
                            "fim": obs[-1][0],
                            "n_observacoes": len(obs),
                        },
                    )
                break
            except Exception as exc:
                ppi_errors[cand] = f"{type(exc).__name__}: {exc}"

        if macro_report is None and best_stale_candidate is not None:
            cand, obs, mode, cache_file = best_stale_candidate
            ins, ign = insert_macro_observations(
                conn,
                serie_id=cand,
                observations=obs,
                fonte="FRED",
                unidade="INDEX",
                classe_dado="A",
                in_sample_cutoff=in_sample_cutoff,
                run_id=run_id,
            )
            total_inserted += ins
            total_ignored += ign
            macro_report = {
                "serie_id": cand,
                "modo": mode,
                "cache_file": cache_file,
                "inicio": obs[0][0],
                "fim": obs[-1][0],
                "n_observacoes": len(obs),
                "ultimo_valor": obs[-1][1],
                "inseridos": ins,
                "ignorados": ign,
                "fallback_usado": True,
                "alerta_descontinuada": True,
            }
            log_quality_event(
                conn,
                run_id=run_id,
                entidade="FRED",
                chave_entidade=cand,
                severidade="ALERTA",
                regra="FRED_PPI_SERIE_DESATUALIZADA",
                detalhes={"serie_selecionada": cand, "fim": obs[-1][0], "candidatas": ppi_errors},
            )

        if macro_report is None:
            failed_series.append("PPI_TRANSFORMADORES")
            log_quality_event(
                conn,
                run_id=run_id,
                entidade="FRED",
                chave_entidade="PPI_TRANSFORMADORES",
                severidade="ERRO",
                regra="FALHA_INGESTAO_MACRO_PPI",
                detalhes={"candidatas": ppi_candidates, "erros": ppi_errors},
            )

        if not fx_report and macro_report is None:
            status = "FALHA"
            erro_resumo = f"Falha total na ingestão FRED: {failed_series}"
        elif failed_series:
            status = "PARCIAL"
            erro_resumo = f"Séries FRED com falha: {failed_series}"
        else:
            status = "SUCESSO"
            erro_resumo = None

        finish_ingestion_run(
            conn,
            run_id=run_id,
            status=status,
            registros_inseridos=total_inserted,
            registros_ignorados=total_ignored,
            erro_resumo=erro_resumo,
        )

        return {
            "run_id": run_id,
            "status": status,
            "registros_inseridos": total_inserted,
            "registros_ignorados": total_ignored,
            "fx": fx_report,
            "macro_ppi": macro_report,
            "falhas": failed_series,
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


def period_date_bounds(periodo: str) -> tuple[str, str]:
    """Converte período (``YYYYQn``, ``YYYY-MM``, ``YYYY`` ou ``YYYY-MM-DD``) em ``(inicio_iso, fim_iso)``."""
    cleaned = str(periodo).strip().upper()
    if "Q" in cleaned:
        ano, tri = parse_quarter_str(cleaned)
        start_month = (tri - 1) * 3 + 1
        end_month = tri * 3
        last_day = py_calendar.monthrange(ano, end_month)[1]
        return f"{ano:04d}-{start_month:02d}-01", f"{ano:04d}-{end_month:02d}-{last_day:02d}"

    m_month = _MONTH_RE.match(cleaned)
    if m_month:
        ano, mes = int(m_month.group(1)), int(m_month.group(2))
        if not 1 <= mes <= 12:
            raise ValueError(f"Mês inválido em período: {periodo!r}")
        last_day = py_calendar.monthrange(ano, mes)[1]
        return f"{ano:04d}-{mes:02d}-01", f"{ano:04d}-{mes:02d}-{last_day:02d}"

    m_date = _DATE_RE.match(cleaned)
    if m_date:
        dt = date.fromisoformat(m_date.group(1))
        iso = dt.isoformat()
        return iso, iso

    m_year = _YEAR_RE.match(cleaned)
    if m_year:
        ano = int(m_year.group(1))
        return f"{ano:04d}-01-01", f"{ano:04d}-12-31"

    raise ValueError(
        f"Formato de período não suportado para FX: {periodo!r}. "
        "Use 'YYYYQn', 'YYYY-MM', 'YYYY' ou 'YYYY-MM-DD'."
    )


def lookup_fx_rate_for_period(
    conn: sqlite3.Connection,
    moeda_origem: str,
    periodo: str,
    *,
    agregacao: str = "MEDIA_PERIODO",
) -> tuple[str, str, float, int, str, str] | None:
    """Obtém taxa FX de ``vw_fx_atuais`` segundo regra de período (``MEDIA_PERIODO`` ou ``FIM_PERIODO``).

    Retorna ``(serie_fred, operacao_para_usd, taxa, n_obs, data_inicio, data_fim)`` ou ``None``.
    """
    moeda = moeda_origem.strip().upper()
    if agregacao not in ("MEDIA_PERIODO", "FIM_PERIODO"):
        raise ValueError(f"Agregação FX inválida: {agregacao!r}. Use 'MEDIA_PERIODO' ou 'FIM_PERIODO'.")

    cfg = conn.execute(
        "SELECT serie_fred, operacao_para_usd FROM cfg_fx WHERE moeda_origem = ?",
        (moeda,),
    ).fetchone()
    if cfg is None:
        raise ValueError(f"Moeda '{moeda}' não configurada em cfg_fx.")

    serie_fred = str(cfg["serie_fred"])
    operacao = str(cfg["operacao_para_usd"])
    start_iso, end_iso = period_date_bounds(periodo)

    if agregacao == "MEDIA_PERIODO":
        row = conn.execute(
            """
            SELECT AVG(taxa) AS avg_taxa, COUNT(*) AS n_obs
            FROM vw_fx_atuais
            WHERE serie_fred = ?
              AND data_obs >= ?
              AND data_obs <= ?
            """,
            (serie_fred, start_iso, end_iso),
        ).fetchone()
        if row is None or row["avg_taxa"] is None or int(row["n_obs"]) == 0:
            return None
        return serie_fred, operacao, float(row["avg_taxa"]), int(row["n_obs"]), start_iso, end_iso

    # FIM_PERIODO: última observação disponível dentro do período (com fallback de até 10 dias para data pontual)
    row = conn.execute(
        """
        SELECT data_obs, taxa
        FROM vw_fx_atuais
        WHERE serie_fred = ?
          AND data_obs >= ?
          AND data_obs <= ?
        ORDER BY data_obs DESC
        LIMIT 1
        """,
        (serie_fred, start_iso, end_iso),
    ).fetchone()
    if row is None and start_iso == end_iso:
        lookback = (date.fromisoformat(end_iso) - timedelta(days=10)).isoformat()
        row = conn.execute(
            """
            SELECT data_obs, taxa
            FROM vw_fx_atuais
            WHERE serie_fred = ?
              AND data_obs >= ?
              AND data_obs <= ?
            ORDER BY data_obs DESC
            LIMIT 1
            """,
            (serie_fred, lookback, end_iso),
        ).fetchone()
    if row is None:
        return None
    return serie_fred, operacao, float(row["taxa"]), 1, start_iso, end_iso


def convert_period_value_to_usd(
    conn: sqlite3.Connection,
    valor: float,
    moeda_origem: str,
    periodo: str,
    *,
    tipo_valor: str = "FLUXO",
) -> FxConversionResult | None:
    """Converte um valor monetário de ``periodo`` para USD usando ``fx_series`` e ``db.convert_to_usd``.

    - ``tipo_valor = 'FLUXO'`` -> ``MEDIA_PERIODO`` (receita, GrossProfit, CAPEX, CFO, receita mensal TSMC)
    - ``tipo_valor = 'SALDO'`` -> ``FIM_PERIODO`` (estoques, RPO, dívida, saldos de balanço)
    """
    moeda = moeda_origem.strip().upper()
    val_orig = float(valor)
    start_iso, end_iso = period_date_bounds(periodo)

    if moeda == "USD":
        return FxConversionResult(
            moeda_origem="USD",
            periodo=str(periodo),
            valor_original=val_orig,
            valor_usd=convert_to_usd(conn, val_orig, "USD"),
            fx_serie="USD",
            fx_operacao="IDENTIDADE",
            fx_taxa=1.0,
            fx_agregacao=None,
            data_inicio=start_iso,
            data_fim=end_iso,
            n_obs=1,
        )

    tipo_norm = tipo_valor.strip().upper()
    if tipo_norm not in ("FLUXO", "SALDO"):
        raise ValueError(f"tipo_valor inválido: {tipo_valor!r}. Esperado 'FLUXO' ou 'SALDO'.")

    agregacao = "MEDIA_PERIODO" if tipo_norm == "FLUXO" else "FIM_PERIODO"
    found = lookup_fx_rate_for_period(conn, moeda, periodo, agregacao=agregacao)
    if found is None:
        return None

    serie_fred, operacao, taxa, n_obs, d_ini, d_fim = found
    valor_usd = convert_to_usd(conn, val_orig, moeda, taxa_fx=taxa)
    return FxConversionResult(
        moeda_origem=moeda,
        periodo=str(periodo),
        valor_original=val_orig,
        valor_usd=valor_usd,
        fx_serie=serie_fred,
        fx_operacao=operacao,
        fx_taxa=taxa,
        fx_agregacao=agregacao,
        data_inicio=d_ini,
        data_fim=d_fim,
        n_obs=n_obs,
    )


def summarize_fred_series(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Resumo tabular das séries FRED gravadas em ``fx_series`` e ``macro_series``."""
    summary: list[dict[str, Any]] = []

    fx_rows = conn.execute(
        """
        SELECT
            f.serie_fred,
            f.moeda_origem,
            c.convencao_cotacao,
            c.operacao_para_usd,
            MIN(f.data_obs) AS inicio,
            MAX(f.data_obs) AS fim,
            COUNT(*) AS n_obs
        FROM vw_fx_atuais f
        JOIN cfg_fx c ON c.serie_fred = f.serie_fred
        GROUP BY f.serie_fred, f.moeda_origem, c.convencao_cotacao, c.operacao_para_usd
        ORDER BY f.serie_fred ASC
        """
    ).fetchall()
    for r in fx_rows:
        last_val_row = conn.execute(
            "SELECT taxa FROM vw_fx_atuais WHERE serie_fred = ? AND data_obs = ? LIMIT 1",
            (r["serie_fred"], r["fim"]),
        ).fetchone()
        summary.append(
            {
                "serie": str(r["serie_fred"]),
                "tabela": "fx_series",
                "moeda_ou_tipo": f"FX {r['moeda_origem']}->{r['operacao_para_usd']}",
                "inicio": str(r["inicio"]),
                "fim": str(r["fim"]),
                "n_obs": int(r["n_obs"]),
                "ultimo_valor": round(float(last_val_row["taxa"]), 6) if last_val_row else None,
            }
        )

    macro_rows = conn.execute(
        """
        SELECT
            serie_id,
            fonte,
            MIN(data_obs) AS inicio,
            MAX(data_obs) AS fim,
            COUNT(DISTINCT data_obs) AS n_obs
        FROM macro_series
        WHERE fonte LIKE 'FRED%'
        GROUP BY serie_id, fonte
        ORDER BY serie_id ASC
        """
    ).fetchall()
    for r in macro_rows:
        last_val_row = conn.execute(
            """
            SELECT valor
            FROM macro_series
            WHERE serie_id = ? AND fonte = ? AND data_obs = ?
            ORDER BY coletado_em DESC, id DESC
            LIMIT 1
            """,
            (r["serie_id"], r["fonte"], r["fim"]),
        ).fetchone()
        summary.append(
            {
                "serie": str(r["serie_id"]),
                "tabela": "macro_series",
                "moeda_ou_tipo": "PPI_TRANSFORMADORES",
                "inicio": str(r["inicio"]),
                "fim": str(r["fim"]),
                "n_obs": int(r["n_obs"]),
                "ultimo_valor": round(float(last_val_row["valor"]), 4) if last_val_row else None,
            }
        )

    return summary


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Ingestão FRED (FX DEXTAUS/DEXUSEU e PPI transformadores).")
    parser.add_argument("--db", type=Path, default=DEFAULT_LIVE_DB_PATH, help="Caminho da base SQLite.")
    parser.add_argument("--start-date", type=str, default=DEFAULT_FRED_START_DATE, help="Data inicial (YYYY-MM-DD).")
    parser.add_argument("--force-refresh", action="store_true", help="Ignora cache local e baixa novamente do FRED.")
    args = parser.parse_args(argv)

    conn = init_db(db_path=args.db)
    try:
        rep = ingest_fred_data(conn, start_date=args.start_date, force_refresh=args.force_refresh)
        summary = summarize_fred_series(conn)
        print(json.dumps({"ingestao": rep, "resumo": summary}, indent=2, ensure_ascii=False))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
