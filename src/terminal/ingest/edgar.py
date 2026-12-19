"""Camada B — Ingestão SEC EDGAR (companyfacts JSON) dos 4 Hyperscalers com cache local e auditoria.

Disciplina do contrato v1.1:
- Coleta via ``https://data.sec.gov/api/xbrl/companyfacts/CIK{cik10}.json`` usando os CIKs de
  ``config/universo.yaml`` (espelhados em ``cfg_ativos``) e as tags de ``config/xbrl_tags.yaml``
  (espelhadas em ``cfg_xbrl_tags``).
- Envia cabeçalho ``User-Agent`` identificável (exigido pela SEC), respeita rate limit ``<= 5 req/s``
  com backoff exponencial e salva o JSON bruto em ``cache/edgar/`` (nunca imprime JSON bruto no stdout).
- Backfill >= 20 trimestres (extração desde ``2020Q1`` para TTM completo a partir de ``2021Q1``),
  gravando de forma append-only e idempotente em ``fatos_edgar`` com ``filed_at`` (data de publicação),
  ``coletado_em`` e auditoria em ``ingestao_runs``.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import requests

from terminal.db import (
    PROJECT_ROOT,
    finish_ingestion_run,
    init_db,
    start_ingestion_run,
    transaction,
    utc_now_iso,
)
from terminal.ingest.prices import DEFAULT_LIVE_DB_PATH, log_quality_event
from terminal.normalize.calendar import parse_quarter_str, quarter_to_index
from terminal.normalize.fundamentals import (
    DEFAULT_IN_SAMPLE_CUTOFF,
    HYPERSCALER_SOURCE_CONCEITOS,
    HYPERSCALER_TICKERS,
    NormalizedEdgarFact,
    TagSpec,
    build_derived_issuer_facts,
    load_hyperscaler_ttm_from_db,
    normalize_concept_from_companyfacts,
    persist_hyperscaler_kpis,
)

SEC_COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik10}.json"
DEFAULT_EDGAR_CACHE_DIR = PROJECT_ROOT / "cache" / "edgar"
DEFAULT_SEC_USER_AGENT = "AITerminalResearch/0.1 (contact: research@ai-terminal.local)"
DEFAULT_MIN_REQUEST_INTERVAL_S = 0.25  # <= 4 req/s (margem segura abaixo do limite de 5 req/s)
DEFAULT_CACHE_MAX_AGE_HOURS = 24.0
DEFAULT_EXTRACT_MIN_PERIODO = "2020Q1"
DEFAULT_DISPLAY_MIN_PERIODO = "2021Q1"

FactsFetcher = Callable[[str], Mapping[str, Any]]


class EdgarFetchError(RuntimeError):
    """Erro ao baixar ou ler JSON ``companyfacts`` da SEC EDGAR."""


def format_cik10(cik: str | int) -> str:
    """Normaliza um CIK para string numérica de 10 dígitos com zeros à esquerda."""
    digits = "".join(ch for ch in str(cik) if ch.isdigit())
    if not digits:
        raise ValueError(f"CIK inválido: {cik!r}")
    return digits.zfill(10)


class SecEdgarClient:
    """Cliente HTTP para a SEC EDGAR com User-Agent identificável, rate limit <= 5 req/s e backoff."""

    def __init__(
        self,
        *,
        user_agent: str | None = None,
        cache_dir: Path | str = DEFAULT_EDGAR_CACHE_DIR,
        min_interval_seconds: float = DEFAULT_MIN_REQUEST_INTERVAL_S,
        timeout: float = 30.0,
        max_retries: int = 4,
        backoff_base_seconds: float = 1.0,
        session: requests.Session | None = None,
    ) -> None:
        self.user_agent = (
            user_agent
            or os.environ.get("SEC_EDGAR_USER_AGENT")
            or DEFAULT_SEC_USER_AGENT
        )
        self.cache_dir = Path(cache_dir)
        self.min_interval_seconds = max(0.2, float(min_interval_seconds))  # garante <= 5 req/s
        self.timeout = float(timeout)
        self.max_retries = max(1, int(max_retries))
        self.backoff_base_seconds = float(backoff_base_seconds)
        self._session = session or requests.Session()
        self._last_request_monotonic: float | None = None

    def cache_path_for(self, cik: str | int) -> Path:
        return self.cache_dir / f"CIK{format_cik10(cik)}.json"

    def _throttle(self) -> None:
        now = time.monotonic()
        if self._last_request_monotonic is not None:
            elapsed = now - self._last_request_monotonic
            remaining = self.min_interval_seconds - elapsed
            if remaining > 0:
                time.sleep(remaining)
        self._last_request_monotonic = time.monotonic()

    def _read_cache_if_fresh(self, path: Path, max_age_hours: float | None) -> dict[str, Any] | None:
        if not path.exists():
            return None
        if max_age_hours is not None:
            age_seconds = time.time() - path.stat().st_mtime
            if age_seconds > max_age_hours * 3600.0:
                return None
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict) or "facts" not in data:
            return None
        return data

    def _write_cache_atomic(self, path: Path, raw_bytes: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(".json.tmp")
        tmp_path.write_bytes(raw_bytes)
        tmp_path.replace(path)

    def fetch_companyfacts(
        self,
        cik: str | int,
        *,
        force_refresh: bool = False,
        cache_max_age_hours: float | None = DEFAULT_CACHE_MAX_AGE_HOURS,
    ) -> dict[str, Any]:
        """Baixa (ou lê do cache local) o JSON ``companyfacts`` para ``cik`` e persiste em ``cache/edgar/``."""
        cik10 = format_cik10(cik)
        cache_path = self.cache_path_for(cik10)

        if not force_refresh:
            cached = self._read_cache_if_fresh(cache_path, cache_max_age_hours)
            if cached is not None:
                return cached

        url = SEC_COMPANYFACTS_URL.format(cik10=cik10)
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json",
            "Accept-Encoding": "gzip, deflate",
            "Host": "data.sec.gov",
        }

        last_error: str = "erro desconhecido"
        for attempt in range(self.max_retries):
            self._throttle()
            try:
                resp = self._session.get(url, headers=headers, timeout=self.timeout)
            except requests.RequestException as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt + 1 < self.max_retries:
                    time.sleep(self.backoff_base_seconds * (2**attempt))
                    continue
                raise EdgarFetchError(f"Falha de rede ao consultar SEC EDGAR para CIK {cik10}: {last_error}") from exc

            if resp.status_code == 200:
                try:
                    payload = resp.json()
                except ValueError as exc:
                    raise EdgarFetchError(f"JSON inválido retornado pela SEC EDGAR para CIK {cik10}: {exc}") from exc
                if not isinstance(payload, dict) or "facts" not in payload:
                    raise EdgarFetchError(f"Payload companyfacts inesperado (sem chave 'facts') para CIK {cik10}.")
                self._write_cache_atomic(cache_path, resp.content)
                return payload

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
                raise EdgarFetchError(
                    f"SEC EDGAR retornou {last_error} após {self.max_retries} tentativas para CIK {cik10}."
                )

            raise EdgarFetchError(f"SEC EDGAR retornou HTTP {resp.status_code} para CIK {cik10}.")

        raise EdgarFetchError(f"Falha ao obter companyfacts para CIK {cik10}: {last_error}")


def load_issuer_tag_specs(
    conn: sqlite3.Connection,
    ticker: str,
    conceito: str,
) -> tuple[list[TagSpec], str, bool]:
    """Resolve lista ordenada de ``TagSpec`` (emissor específico > padrão '*') a partir de ``cfg_xbrl_tags``."""
    rows = conn.execute(
        """
        SELECT emissor_ticker, prioridade, taxonomia, tag_xbrl, tipo_fluxo, unidade, derivar_q4
        FROM cfg_xbrl_tags
        WHERE conceito = ?
          AND emissor_ticker IN (?, '*')
        ORDER BY
            CASE WHEN emissor_ticker = ? THEN 0 ELSE 1 END ASC,
            prioridade ASC
        """,
        (conceito, ticker.upper(), ticker.upper()),
    ).fetchall()

    if not rows:
        return [], "FLUXO_TRIMESTRAL", True

    tipo_fluxo = str(rows[0]["tipo_fluxo"])
    derivar_q4 = bool(rows[0]["derivar_q4"])
    seen: set[tuple[str, str]] = set()
    specs: list[TagSpec] = []
    priority_counter = 1
    for r in rows:
        key = (str(r["taxonomia"]), str(r["tag_xbrl"]))
        if key in seen:
            continue
        seen.add(key)
        specs.append(
            TagSpec(
                prioridade=priority_counter,
                taxonomia=key[0],
                tag_xbrl=key[1],
                unidade=str(r["unidade"] or "USD"),
            )
        )
        priority_counter += 1

    return specs, tipo_fluxo, derivar_q4


def insert_edgar_facts(
    conn: sqlite3.Connection,
    facts: Sequence[NormalizedEdgarFact],
    *,
    run_id: int | None = None,
) -> tuple[int, int]:
    """Insere fatos normalizados em ``fatos_edgar`` de forma append-only e idempotente."""
    if not facts:
        return 0, 0

    now = utc_now_iso()
    inserted = 0
    ignored = 0
    sql = """
        INSERT OR IGNORE INTO fatos_edgar (
            ticker, cik, conceito, frame_calendario, ano_calendario, trimestre_calendario,
            tipo_periodo, data_inicio, data_fim, valor, unidade, moeda, taxonomia, tag_xbrl,
            form_sec, accession_number, filed_at, derivado, formula_derivacao,
            classe_dado, in_sample, run_id, coletado_em
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """

    with transaction(conn):
        for f in facts:
            cur = conn.execute(
                sql,
                (
                    f.ticker,
                    f.cik,
                    f.conceito,
                    f.frame_calendario,
                    int(f.ano_calendario),
                    int(f.trimestre_calendario) if f.trimestre_calendario is not None else None,
                    f.tipo_periodo,
                    f.data_inicio,
                    f.data_fim,
                    float(f.valor),
                    f.unidade,
                    f.moeda,
                    f.taxonomia,
                    f.tag_xbrl,
                    f.form_sec,
                    f.accession_number,
                    f.filed_at,
                    int(f.derivado),
                    f.formula_derivacao,
                    f.classe_dado,
                    int(f.in_sample),
                    run_id,
                    now,
                ),
            )
            if cur.rowcount > 0:
                inserted += 1
            else:
                ignored += 1

    return inserted, ignored


def ingest_hyperscalers_edgar(
    conn: sqlite3.Connection,
    *,
    tickers: Sequence[str] = HYPERSCALER_TICKERS,
    cache_dir: Path | str = DEFAULT_EDGAR_CACHE_DIR,
    user_agent: str | None = None,
    force_refresh: bool = False,
    cache_max_age_hours: float | None = DEFAULT_CACHE_MAX_AGE_HOURS,
    min_extract_periodo: str = DEFAULT_EXTRACT_MIN_PERIODO,
    min_display_periodo: str = DEFAULT_DISPLAY_MIN_PERIODO,
    in_sample_cutoff: str = DEFAULT_IN_SAMPLE_CUTOFF,
    persist_raw_audit: bool = True,
    persist_kpis: bool = True,
    facts_fetcher: FactsFetcher | None = None,
    tipo_execucao: str = "MANUAL",
) -> dict[str, Any]:
    """Executa ingestão SEC EDGAR + normalização + persistência de fatos e KPIs para os hyperscalers."""
    norm_tickers = [t.strip().upper() for t in tickers]
    run_id = start_ingestion_run(
        conn,
        fonte="SEC_EDGAR",
        tipo_execucao=tipo_execucao,
        parametros={
            "tickers": norm_tickers,
            "min_extract_periodo": min_extract_periodo,
            "min_display_periodo": min_display_periodo,
            "force_refresh": force_refresh,
            "cache_dir": str(cache_dir),
        },
    )

    client = SecEdgarClient(user_agent=user_agent, cache_dir=cache_dir)
    total_inserted = 0
    total_ignored = 0
    kpis_inserted = 0
    kpis_ignored = 0
    issuers_ok: list[str] = []
    issuers_failed: list[str] = []
    per_issuer: dict[str, dict[str, Any]] = {}

    try:
        placeholders = ",".join("?" for _ in norm_tickers)
        rows = conn.execute(
            f"""
            SELECT ticker, cik, cobertura_edgar
            FROM cfg_ativos
            WHERE ativo = 1 AND ticker IN ({placeholders})
            """,
            norm_tickers,
        ).fetchall()
        asset_by_ticker = {str(r["ticker"]).upper(): dict(r) for r in rows}

        min_disp_idx = quarter_to_index(*parse_quarter_str(min_display_periodo))

        for ticker in norm_tickers:
            asset = asset_by_ticker.get(ticker)
            if asset is None or not asset.get("cik"):
                issuers_failed.append(ticker)
                log_quality_event(
                    conn,
                    run_id=run_id,
                    entidade="EDGAR",
                    chave_entidade=ticker,
                    severidade="ERRO",
                    regra="CIK_AUSENTE",
                    detalhes={"ticker": ticker, "motivo": "Ativo não encontrado em cfg_ativos ou sem CIK."},
                )
                continue

            cik10 = format_cik10(asset["cik"])
            try:
                if facts_fetcher is not None:
                    companyfacts = facts_fetcher(cik10)
                    # Salva cópia no cache se diretório foi fornecido e JSON ainda não existir
                    cache_file = client.cache_path_for(cik10)
                    if not cache_file.exists():
                        cache_file.parent.mkdir(parents=True, exist_ok=True)
                        cache_file.write_text(json.dumps(companyfacts), encoding="utf-8")
                else:
                    companyfacts = client.fetch_companyfacts(
                        cik10,
                        force_refresh=force_refresh,
                        cache_max_age_hours=cache_max_age_hours,
                    )

                concepts_q: dict[str, dict[str, NormalizedEdgarFact]] = {}
                all_audit_facts: list[NormalizedEdgarFact] = []

                for conceito in HYPERSCALER_SOURCE_CONCEITOS:
                    specs, tipo_fluxo, derivar_q4 = load_issuer_tag_specs(conn, ticker, conceito)
                    if not specs:
                        continue
                    q_map, audit_list = normalize_concept_from_companyfacts(
                        companyfacts,
                        ticker=ticker,
                        cik=cik10,
                        conceito=conceito,
                        tag_specs=specs,
                        tipo_fluxo=tipo_fluxo,
                        derivar_q4=derivar_q4,
                        min_periodo=min_extract_periodo,
                        in_sample_cutoff=in_sample_cutoff,
                    )
                    concepts_q[conceito] = q_map
                    if persist_raw_audit:
                        all_audit_facts.extend(audit_list)

                enriched_q, quality_notes = build_derived_issuer_facts(
                    ticker=ticker,
                    cik=cik10,
                    concepts_q=concepts_q,
                    in_sample_cutoff=in_sample_cutoff,
                )

                for note in quality_notes:
                    log_quality_event(
                        conn,
                        run_id=run_id,
                        entidade="EDGAR",
                        chave_entidade=ticker,
                        severidade=note["severidade"],
                        regra=note["regra"],
                        detalhes=note["detalhes"],
                    )

                facts_to_insert: list[NormalizedEdgarFact] = []
                for q_map in enriched_q.values():
                    facts_to_insert.extend(q_map.values())
                if persist_raw_audit:
                    facts_to_insert.extend(all_audit_facts)

                ins, ign = insert_edgar_facts(conn, facts_to_insert, run_id=run_id)
                total_inserted += ins
                total_ignored += ign
                issuers_ok.append(ticker)

                # Estatísticas de cobertura (>= min_display_periodo)
                capex_periods = sorted(
                    [
                        p
                        for p in enriched_q.get("capex_total", {})
                        if quarter_to_index(*parse_quarter_str(p)) >= min_disp_idx
                    ],
                    key=lambda p: quarter_to_index(*parse_quarter_str(p)),
                )
                rev_periods = sorted(
                    [
                        p
                        for p in enriched_q.get("receita_total", {})
                        if quarter_to_index(*parse_quarter_str(p)) >= min_disp_idx
                    ],
                    key=lambda p: quarter_to_index(*parse_quarter_str(p)),
                )
                per_issuer[ticker] = {
                    "cik": cik10,
                    "cache_file": str(client.cache_path_for(cik10)),
                    "fatos_inseridos": ins,
                    "fatos_ignorados": ign,
                    "trimestres_capex_desde_2021Q1": len(capex_periods),
                    "trimestres_receita_desde_2021Q1": len(rev_periods),
                    "primeiro_trimestre": capex_periods[0] if capex_periods else None,
                    "ultimo_trimestre": capex_periods[-1] if capex_periods else None,
                }
            except Exception as exc:
                issuers_failed.append(ticker)
                log_quality_event(
                    conn,
                    run_id=run_id,
                    entidade="EDGAR",
                    chave_entidade=ticker,
                    severidade="ERRO",
                    regra="EXCECAO_COLETA_EDGAR",
                    detalhes={"ticker": ticker, "cik": cik10, "erro": f"{type(exc).__name__}: {exc}"},
                )

        if persist_kpis and issuers_ok:
            ttm_df = load_hyperscaler_ttm_from_db(
                conn,
                tickers=norm_tickers,
                min_periodo=min_display_periodo,
                include_big4=True,
            )
            kpis_inserted, kpis_ignored = persist_hyperscaler_kpis(
                conn,
                ttm_df,
                run_id=run_id,
                in_sample_cutoff=in_sample_cutoff,
            )

        if not issuers_ok and norm_tickers:
            final_status = "FALHA"
            erro_resumo = f"Nenhum emissor EDGAR coletado; falhas: {issuers_failed}"
        elif issuers_failed:
            final_status = "PARCIAL"
            erro_resumo = f"Emissores com falha: {issuers_failed}"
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

        return {
            "run_id": run_id,
            "status": final_status,
            "emissores_ok": issuers_ok,
            "emissores_falha": issuers_failed,
            "registros_inseridos": total_inserted,
            "registros_ignorados": total_ignored,
            "kpis_inseridos": kpis_inserted,
            "kpis_ignorados": kpis_ignored,
            "por_emissor": per_issuer,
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


def summarize_hyperscalers_edgar(
    conn: sqlite3.Connection,
    *,
    tickers: Sequence[str] = HYPERSCALER_TICKERS,
    min_periodo: str = DEFAULT_DISPLAY_MIN_PERIODO,
) -> list[dict[str, Any]]:
    """Retorna resumo tabular dos 4 hyperscalers + Big4 a partir de ``fatos_edgar``."""
    ttm_df = load_hyperscaler_ttm_from_db(
        conn,
        tickers=tickers,
        min_periodo=min_periodo,
        include_big4=True,
    )
    if ttm_df.empty:
        return []

    summary: list[dict[str, Any]] = []
    order = [*[t.upper() for t in tickers], "BIG4"]
    for ent in order:
        sub = ttm_df[ttm_df["entidade"] == ent].sort_values(["ano_calendario", "trimestre_calendario"])
        if sub.empty:
            continue
        valid_ttm = sub[sub["cobertura_ok"] == 1]
        valid_da = sub[sub["cobertura_da_ok"] == 1] if "cobertura_da_ok" in sub.columns else valid_ttm
        latest = valid_ttm.iloc[-1] if not valid_ttm.empty else sub.iloc[-1]
        summary.append(
            {
                "entidade": ent,
                "n_trimestres": int(len(sub)),
                "n_trimestres_ttm_ok": int(len(valid_ttm)),
                "n_trimestres_da_ttm_ok": int(len(valid_da)),
                "primeiro_trimestre": str(sub["periodo"].iloc[0]),
                "ultimo_trimestre": str(latest["periodo"]),
                "ultimo_filed_at": latest["filed_at"],
                "CAPEX_total_TTM_usd_bi": (
                    round(float(latest["CAPEX_total_TTM"]) / 1e9, 2)
                    if latest["CAPEX_total_TTM"] is not None
                    else None
                ),
                "Revenue_TTM_usd_bi": (
                    round(float(latest["Revenue_TTM"]) / 1e9, 2)
                    if latest["Revenue_TTM"] is not None
                    else None
                ),
                "CFO_TTM_usd_bi": (
                    round(float(latest["CFO_TTM"]) / 1e9, 2)
                    if latest["CFO_TTM"] is not None
                    else None
                ),
                "CAPEX_sobre_CFO": (
                    round(float(latest["CAPEX_sobre_CFO"]), 4)
                    if latest["CAPEX_sobre_CFO"] is not None
                    else None
                ),
                "DA_sobre_Receita": (
                    round(float(latest["DA_sobre_Receita"]), 4)
                    if latest["DA_sobre_Receita"] is not None
                    else None
                ),
                "FCF_Margin_Exibicao": (
                    round(float(latest["FCF_Margin_Exibicao"]), 4)
                    if latest["FCF_Margin_Exibicao"] is not None
                    else None
                ),
                "tem_derivado_ultimo": bool(latest["tem_derivado_trimestre"]),
            }
        )
    return summary


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Ingestão SEC EDGAR (companyfacts) dos 4 Hyperscalers.")
    parser.add_argument("--db", type=Path, default=DEFAULT_LIVE_DB_PATH, help="Caminho da base SQLite.")
    parser.add_argument("--force-refresh", action="store_true", help="Ignora cache local e baixa novamente da SEC.")
    parser.add_argument("--user-agent", type=str, default=None, help="Header User-Agent para SEC EDGAR.")
    args = parser.parse_args(argv)

    conn = init_db(db_path=args.db)
    try:
        report = ingest_hyperscalers_edgar(
            conn,
            force_refresh=args.force_refresh,
            user_agent=args.user_agent,
        )
        summary = summarize_hyperscalers_edgar(conn)
        print(json.dumps({"ingestao": report, "resumo": summary}, indent=2, ensure_ascii=False))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
