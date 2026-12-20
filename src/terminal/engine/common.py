"""Utilitários compartilhados do Motor Determinístico MVP 2 (Bloco 3B).

Garantias centrais:
- 100% Python determinístico sobre SQLite (zero LLM, zero chamadas externas).
- Corte Point-in-Time obrigatório via ``pit_select_financeiro(conn, data_ref)`` (``data_publicacao <= data_ref``
  e precedência ``EDGAR > MANUAL``).
- Flag ``in_sample``: ``1`` para ``data_ref <= '2026-12-19'`` (tag ``thesis-v1``), ``0`` após.
- ``FCF_MARGIN`` nunca é lido ou usado em nenhum cálculo de semáforo, sinal ou F1–F5.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from datetime import date
from typing import Any, Mapping, Sequence

from terminal.db import (
    finish_ingestion_run,
    pit_select_financeiro,
    start_ingestion_run,
    transaction,
    utc_now_iso,
)
from terminal.ingest.fred import period_date_bounds
from terminal.normalize.calendar import (
    format_quarter,
    parse_quarter_str,
    previous_quarters,
    quarter_to_index,
)

# Data oficial de congelamento / tag git thesis-v1 para o motor MVP 2
ENGINE_IN_SAMPLE_CUTOFF = "2026-12-19"
THESIS_VERSION = "thesis-v1"

BIG4_TICKERS: tuple[str, ...] = ("MSFT", "AMZN", "GOOGL", "META")
F1_CLOUD_TICKERS: tuple[str, ...] = ("AMZN", "MSFT", "GOOGL")
F2_RPO_TICKERS: tuple[str, ...] = ("MSFT", "AMZN", "GOOGL", "ORCL")
SEMIS_DIO_TICKERS: tuple[str, ...] = ("NVDA", "AMD", "MU", "AVGO")
SW_USAGE_BASED_TICKERS: tuple[str, ...] = ("SNOW", "DDOG", "MDB", "NET")
SW_INCUMBENTES_TICKERS: tuple[str, ...] = ("NOW", "CRM")
CIBER_TICKERS: tuple[str, ...] = ("CRWD", "PANW")
FOREIGN_MANUAL_TICKERS: tuple[str, ...] = ("TSM", "ASML", "ASX")
SHARE_JUSANTE_BASKETS: tuple[str, ...] = ("SW_INCUMBENTES", "SW_USAGE_BASED", "CIBERSEGURANCA", "ROBOTICA")
SHARE_MONTANTE_BASKETS: tuple[str, ...] = (
    "COMPUTE_FOUNDRY",
    "MEMORIA_PACKAGING",
    "REDES_OPTICA",
    "ENERGIA_ELETRICA",
)
SHARE_EXCLUDED_BASKETS: tuple[str, ...] = ("HYPERSCALERS", "ESTENDIDA_CREDITO", "CTRL_SP500_EW", "CTRL_SEMIS_EX_CESTA")
SHARE_EXCLUDED_TICKERS: frozenset[str] = frozenset({"VST", "ABB", "FANUY"})
PPI_SERIES_CANDIDATES: tuple[str, ...] = ("PCU335311335311", "PCU3353113353111", "WPU1174")

_QUARTER_PATTERN = re.compile(r"^(\d{4})Q([1-4])$")
_MONTH_PATTERN = re.compile(r"^(\d{4})-(\d{2})$")
_YEAR_PATTERN = re.compile(r"^(\d{4})$")


def normalize_data_ref(data_ref: str | None = None) -> str:
    """Resolve ``data_ref`` no formato ``YYYY-MM-DD`` (padrão: data local atual)."""
    if data_ref is None:
        return date.today().isoformat()
    cleaned = str(data_ref).strip()[:10]
    date.fromisoformat(cleaned)
    return cleaned


def is_in_sample_date(data_ref: str, cutoff: str = ENGINE_IN_SAMPLE_CUTOFF) -> int:
    """Retorna ``1`` se ``data_ref <= cutoff`` (``2026-12-19``), senão ``0``."""
    return 1 if normalize_data_ref(data_ref) <= normalize_data_ref(cutoff) else 0


def is_quarter_period(periodo: str) -> bool:
    return bool(_QUARTER_PATTERN.match(str(periodo).strip().upper()))


def is_month_period(periodo: str) -> bool:
    return bool(_MONTH_PATTERN.match(str(periodo).strip()))


def is_year_period(periodo: str) -> bool:
    return bool(_YEAR_PATTERN.match(str(periodo).strip()))


def sort_quarters(periodos: Sequence[str]) -> list[str]:
    """Ordena trimestres ``YYYYQn`` cronologicamente sem duplicatas."""
    valid = {str(p).strip().upper() for p in periodos if is_quarter_period(str(p))}
    return sorted(valid, key=lambda p: quarter_to_index(*parse_quarter_str(p)))


def shift_month(ym: str, delta_months: int) -> str:
    """Desloca um período mensal ``YYYY-MM`` em ``delta_months`` meses."""
    m = _MONTH_PATTERN.match(ym.strip())
    if not m:
        raise ValueError(f"Período mensal inválido: {ym!r}")
    total = int(m.group(1)) * 12 + (int(m.group(2)) - 1) + delta_months
    return f"{total // 12:04d}-{(total % 12) + 1:02d}"


def safe_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def safe_yoy(curr: float | None, prev: float | None) -> float | None:
    """Calcula ``(curr / prev) - 1`` somente quando ambos são finitos e ``prev > 0``."""
    if curr is None or prev is None or prev <= 0:
        return None
    return round((curr / prev) - 1.0, 6)


def safe_median(values: Sequence[float]) -> float | None:
    clean = sorted(float(v) for v in values if v is not None and math.isfinite(float(v)))
    n = len(clean)
    if n == 0:
        return None
    mid = n // 2
    if n % 2 == 1:
        return round(clean[mid], 6)
    return round(0.5 * (clean[mid - 1] + clean[mid]), 6)


def pit_convert_to_usd(
    conn: sqlite3.Connection,
    *,
    valor: float,
    moeda: str,
    periodo: str,
    data_ref: str,
    tipo_valor: str = "FLUXO",
) -> tuple[float | None, dict[str, Any]]:
    """Converte moeda não-USD para USD respeitando estritamente ``data_obs <= data_ref`` em ``fx_series``."""
    m = moeda.strip().upper()
    if m == "USD":
        return float(valor), {"fx_serie": "USD", "fx_operacao": "IDENTIDADE", "fx_taxa": 1.0}

    cfg = conn.execute(
        "SELECT serie_fred, operacao_para_usd FROM cfg_fx WHERE moeda_origem = ?",
        (m,),
    ).fetchone()
    if cfg is None:
        return None, {"erro": f"Moeda {m} não configurada em cfg_fx"}

    serie_fred = str(cfg["serie_fred"])
    operacao = str(cfg["operacao_para_usd"])
    start_iso, end_iso = period_date_bounds(periodo)
    effective_end = min(end_iso, data_ref)
    if effective_end < start_iso:
        return None, {"erro": f"Período {periodo} posterior a data_ref={data_ref}"}

    agregacao = "MEDIA_PERIODO" if tipo_valor == "FLUXO" else "FIM_PERIODO"
    if agregacao == "MEDIA_PERIODO":
        row = conn.execute(
            """
            SELECT AVG(taxa) AS taxa, COUNT(*) AS n_obs
            FROM vw_fx_atuais
            WHERE serie_fred = ? AND data_obs >= ? AND data_obs <= ?
            """,
            (serie_fred, start_iso, effective_end),
        ).fetchone()
        if row is None or row["taxa"] is None or int(row["n_obs"]) == 0:
            return None, {"erro": f"FX {serie_fred} indisponível em [{start_iso}, {effective_end}]"}
        taxa = float(row["taxa"])
    else:
        row = conn.execute(
            """
            SELECT taxa
            FROM vw_fx_atuais
            WHERE serie_fred = ? AND data_obs >= ? AND data_obs <= ?
            ORDER BY data_obs DESC
            LIMIT 1
            """,
            (serie_fred, start_iso, effective_end),
        ).fetchone()
        if row is None or row["taxa"] is None:
            return None, {"erro": f"FX {serie_fred} fim de período indisponível até {effective_end}"}
        taxa = float(row["taxa"])

    if taxa <= 0:
        return None, {"erro": f"FX {serie_fred} não positiva ({taxa})"}
    usd_val = float(valor) / taxa if operacao == "DIVIDIR" else float(valor) * taxa
    return round(usd_val, 6), {
        "fx_serie": serie_fred,
        "fx_operacao": operacao,
        "fx_taxa": round(taxa, 8),
        "fx_agregacao": agregacao,
    }


def load_pit_financial_bundle(
    conn: sqlite3.Connection,
    data_ref: str,
) -> dict[str, Any]:
    """Carrega todos os fatos financeiros via ``pit_select_financeiro(conn, data_ref)``.

    Separa fatos trimestrais (``YYYYQn``), mensais (``YYYY-MM``) e anuais (``YYYY``),
    garantindo corte Point-in-Time (``data_publicacao <= data_ref``) e precedência ``EDGAR > MANUAL``.
    """
    ref_iso = normalize_data_ref(data_ref)
    rows = pit_select_financeiro(conn, ref_iso, tipo_periodo="Q")

    quarterly: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
    monthly: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
    annual: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}

    balance_concepts = {"estoques", "rpo_total", "crpo", "arr", "ngs_arr", "arr_declarado", "divida"}

    for row in rows:
        ticker = str(row["ticker"]).strip().upper()
        conceito = str(row["conceito"]).strip().lower()
        periodo = str(row["periodo"]).strip().upper()
        moeda = str(row.get("moeda") or "USD").strip().upper()

        val_usd = safe_float(row.get("valor_usd"))
        fx_info: dict[str, Any] = {
            "fx_serie": row.get("fx_serie"),
            "fx_operacao": row.get("fx_operacao"),
            "fx_taxa": safe_float(row.get("fx_taxa")),
            "fx_agregacao": row.get("fx_agregacao"),
        }
        if val_usd is None and row.get("valor") is not None:
            raw_val = safe_float(row.get("valor"))
            if raw_val is not None:
                if moeda == "USD":
                    val_usd = raw_val
                else:
                    tipo_val = "SALDO" if conceito in balance_concepts else "FLUXO"
                    conv_val, conv_meta = pit_convert_to_usd(
                        conn,
                        valor=raw_val,
                        moeda=moeda,
                        periodo=periodo,
                        data_ref=ref_iso,
                        tipo_valor=tipo_val,
                    )
                    val_usd = conv_val
                    fx_info.update(conv_meta)

        enriched = {
            **row,
            "valor_usd_resolvido": val_usd,
            "fx_resolvido": fx_info,
        }

        if is_quarter_period(periodo):
            quarterly.setdefault(ticker, {}).setdefault(periodo, {})[conceito] = enriched
        elif is_month_period(periodo):
            monthly.setdefault(ticker, {}).setdefault(periodo, {})[conceito] = enriched
        elif is_year_period(periodo):
            annual.setdefault(ticker, {}).setdefault(periodo, {})[conceito] = enriched

    # Anexa metadados de categoria de inputs_manuais (apenas para P1/PJM/IFR/ARR_PRIVADO com filtro PiT estrito)
    manual_by_cat: dict[str, list[dict[str, Any]]] = {}
    manual_rows = conn.execute(
        """
        SELECT categoria, entidade, metrica, periodo, valor, moeda, valor_usd,
               classe_dado, is_proxy, in_sample, fonte, data_publicacao, observacao
        FROM inputs_manuais
        WHERE data_publicacao IS NOT NULL
          AND SUBSTR(data_publicacao, 1, 10) <= ?
        ORDER BY categoria ASC, entidade ASC, metrica ASC, periodo ASC, SUBSTR(data_publicacao, 1, 10) DESC, registrado_em DESC, id DESC
        """,
        (ref_iso,),
    ).fetchall()
    seen_manual: set[tuple[str, str, str, str]] = set()
    for r in manual_rows:
        key = (str(r["categoria"]), str(r["entidade"]).upper(), str(r["metrica"]).upper(), str(r["periodo"]).upper())
        if key in seen_manual:
            continue
        seen_manual.add(key)
        manual_by_cat.setdefault(str(r["categoria"]), []).append(dict(r))

    return {
        "data_ref": ref_iso,
        "quarterly": quarterly,
        "monthly": monthly,
        "annual": annual,
        "manual_by_categoria": manual_by_cat,
    }


def get_pit_quarter_value(
    quarterly: Mapping[str, Mapping[str, Mapping[str, Mapping[str, Any]]]],
    ticker: str,
    periodo: str,
    conceito: str,
) -> float | None:
    rec = quarterly.get(ticker.upper(), {}).get(periodo.upper(), {}).get(conceito.lower())
    if rec is None:
        return None
    return safe_float(rec.get("valor_usd_resolvido"))


def compute_pit_ttm(
    quarterly: Mapping[str, Mapping[str, Mapping[str, Mapping[str, Any]]]],
    ticker: str,
    periodo: str,
    conceito: str,
) -> float | None:
    """Soma exata de 4 trimestres calendário consecutivos; retorna ``None`` se faltar qualquer trimestre."""
    window = previous_quarters(periodo, count=4)
    vals: list[float] = []
    for q in window:
        v = get_pit_quarter_value(quarterly, ticker, q, conceito)
        if v is None:
            return None
        vals.append(v)
    return round(sum(vals), 6)


def resolve_reference_quarter(
    quarterly: Mapping[str, Mapping[str, Mapping[str, Mapping[str, Any]]]],
    *,
    preferred_tickers: Sequence[str] = BIG4_TICKERS,
    explicit_quarter: str | None = None,
) -> str | None:
    """Resolve o trimestre de referência mais recente com cobertura consolidada."""
    if explicit_quarter is not None:
        ano, tri = parse_quarter_str(explicit_quarter)
        return format_quarter(ano, tri)

    # Prioriza o trimestre mais recente presente em todos os Big4 (com receita_total ou capex_total/cfo)
    per_sets: list[set[str]] = []
    for t in preferred_tickers:
        t_map = quarterly.get(t.upper(), {})
        valid_q = {
            p
            for p, c_map in t_map.items()
            if is_quarter_period(p)
            and any(k in c_map for k in ("receita_total", "capex_total", "cfo", "rpo_total", "receita_nuvem"))
        }
        if valid_q:
            per_sets.append(valid_q)

    if len(per_sets) == len(preferred_tickers):
        common = set.intersection(*per_sets)
        if common:
            return sort_quarters(list(common))[-1]

    # Fallback: último trimestre disponível em qualquer emissor no recorte PiT
    all_q: set[str] = set()
    for t_map in quarterly.values():
        for p in t_map:
            if is_quarter_period(p):
                all_q.add(p)
    if all_q:
        return sort_quarters(list(all_q))[-1]
    return None


def load_existing_latest_kpis(
    conn: sqlite3.Connection,
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Carrega o registo mais recente por ``(kpi_id, entidade, periodo)`` para idempotência."""
    rows = conn.execute(
        """
        SELECT k.kpi_id, k.entidade, k.periodo, k.valor, k.valor_is_na, k.motivo_na,
               k.cobertura_ok, k.in_sample, k.metadados_json
        FROM kpi_valores k
        WHERE k.id = (
            SELECT k2.id
            FROM kpi_valores k2
            WHERE k2.kpi_id = k.kpi_id
              AND k2.entidade = k.entidade
              AND k2.periodo = k.periodo
            ORDER BY k2.calculado_em DESC, k2.id DESC
            LIMIT 1
        )
        """
    ).fetchall()
    return {
        (str(r["kpi_id"]), str(r["entidade"]), str(r["periodo"])): dict(r)
        for r in rows
    }


def persist_kpi_rows_idempotent(
    conn: sqlite3.Connection,
    rows_to_write: Sequence[Mapping[str, Any]],
    *,
    run_id: int | None = None,
) -> tuple[int, int]:
    """Persiste linhas em ``kpi_valores`` de forma estritamente idempotente (pula se idêntico)."""
    if not rows_to_write:
        return 0, 0

    existing = load_existing_latest_kpis(conn)
    now = utc_now_iso()
    inserted = 0
    ignored = 0

    with transaction(conn):
        for item in rows_to_write:
            kpi_id = str(item["kpi_id"])
            entidade = str(item["entidade"])
            periodo = str(item["periodo"])
            valor = safe_float(item.get("valor"))
            valor_is_na = 1 if valor is None else int(item.get("valor_is_na", 0))
            if valor_is_na == 1:
                valor = None
            motivo_na = item.get("motivo_na") if valor_is_na == 1 else None
            classe_dado = str(item.get("classe_dado", "B")).upper()
            cobertura_ok = int(item.get("cobertura_ok", 0 if valor is None else 1))
            n_obs = item.get("n_observacoes")
            status_cal = str(item.get("status_calibracao", "PENDENTE_CALIBRACAO"))
            in_sample = int(item.get("in_sample", 1))
            apenas_exibicao = int(item.get("apenas_exibicao", 0))
            meta_json = json.dumps(item.get("metadados") or {}, sort_keys=True, ensure_ascii=False)

            key = (kpi_id, entidade, periodo)
            prev = existing.get(key)
            if prev is not None:
                prev_val = safe_float(prev.get("valor"))
                vals_equal = (
                    (prev_val is None and valor is None)
                    or (prev_val is not None and valor is not None and abs(prev_val - valor) <= 1e-6)
                )
                if (
                    vals_equal
                    and int(prev["valor_is_na"]) == valor_is_na
                    and (prev["motivo_na"] or None) == (motivo_na or None)
                    and int(prev["cobertura_ok"]) == cobertura_ok
                    and int(prev["in_sample"]) == in_sample
                    and str(prev["metadados_json"]) == meta_json
                ):
                    ignored += 1
                    continue

            cur = conn.execute(
                """
                INSERT OR IGNORE INTO kpi_valores (
                    kpi_id, entidade, periodo, valor, valor_is_na, motivo_na,
                    classe_dado, cobertura_ok, n_observacoes, status_calibracao,
                    in_sample, apenas_exibicao, metadados_json, run_id, calculado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    kpi_id,
                    entidade,
                    periodo,
                    valor,
                    valor_is_na,
                    motivo_na,
                    classe_dado,
                    cobertura_ok,
                    n_obs,
                    status_cal,
                    in_sample,
                    apenas_exibicao,
                    meta_json,
                    run_id,
                    now,
                ),
            )
            if cur.rowcount > 0:
                inserted += 1
                existing[key] = {
                    "valor": valor,
                    "valor_is_na": valor_is_na,
                    "motivo_na": motivo_na,
                    "cobertura_ok": cobertura_ok,
                    "in_sample": in_sample,
                    "metadados_json": meta_json,
                }
            else:
                ignored += 1

    return inserted, ignored


def evaluate_mvp2_engine(
    conn: sqlite3.Connection,
    *,
    data_ref: str | None = None,
    periodo_referencia: str | None = None,
    in_sample_cutoff: str = ENGINE_IN_SAMPLE_CUTOFF,
    tipo_execucao: str = "CLI",
) -> dict[str, Any]:
    """Orquestra o Bloco 3B completo (KPIs derivados -> Falseabilidade F1–F5 -> Sinais S1–S5 -> Semáforos P1–P6)."""
    from terminal.engine.falsifiability import evaluate_and_persist_falsifiability
    from terminal.engine.kpis import compute_and_persist_engine_kpis
    from terminal.engine.signals import evaluate_and_persist_signals_and_pillars

    ref_iso = normalize_data_ref(data_ref)
    in_sample = is_in_sample_date(ref_iso, cutoff=in_sample_cutoff)

    run_id = start_ingestion_run(
        conn,
        fonte="ENGINE_MVP2",
        tipo_execucao=tipo_execucao,
        parametros={
            "data_ref": ref_iso,
            "periodo_referencia": periodo_referencia,
            "in_sample": in_sample,
            "in_sample_cutoff": in_sample_cutoff,
        },
    )

    try:
        kpi_result = compute_and_persist_engine_kpis(
            conn,
            data_ref=ref_iso,
            periodo_referencia=periodo_referencia,
            in_sample_cutoff=in_sample_cutoff,
            run_id=run_id,
        )
        ref_quarter = kpi_result["periodo_referencia"]

        fals_result = evaluate_and_persist_falsifiability(
            conn,
            data_ref=ref_iso,
            periodo_referencia=ref_quarter,
            kpi_context=kpi_result["context"],
            in_sample_cutoff=in_sample_cutoff,
            run_id=run_id,
        )

        sig_result = evaluate_and_persist_signals_and_pillars(
            conn,
            data_ref=ref_iso,
            periodo_referencia=ref_quarter,
            kpi_context=kpi_result["context"],
            falsifiability_result=fals_result,
            in_sample_cutoff=in_sample_cutoff,
            run_id=run_id,
        )

        total_inserted = (
            int(kpi_result["kpis_inseridos"])
            + int(fals_result["registros_inseridos"])
            + int(sig_result["sinais_inseridos"])
            + int(sig_result["pilares_inseridos"])
        )
        total_ignored = (
            int(kpi_result["kpis_ignorados"])
            + int(fals_result["registros_ignorados"])
            + int(sig_result["sinais_ignorados"])
            + int(sig_result["pilares_ignorados"])
        )

        finish_ingestion_run(
            conn,
            run_id=run_id,
            status="SUCESSO",
            registros_inseridos=total_inserted,
            registros_ignorados=total_ignored,
            erro_resumo=None,
        )

        return {
            "run_id": run_id,
            "status": "SUCESSO",
            "data_ref": ref_iso,
            "periodo_referencia": ref_quarter,
            "in_sample": in_sample,
            "kpis": {
                "inseridos": kpi_result["kpis_inseridos"],
                "ignorados": kpi_result["kpis_ignorados"],
                "resumo": kpi_result["resumo"],
            },
            "falseabilidade": {
                "inseridos": fals_result["registros_inseridos"],
                "ignorados": fals_result["registros_ignorados"],
                "condicoes": fals_result["condicoes"],
                "veredito": fals_result["veredito"],
            },
            "sinais": {
                "inseridos": sig_result["sinais_inseridos"],
                "ignorados": sig_result["sinais_ignorados"],
                "estados": sig_result["sinais"],
            },
            "pilares": {
                "inseridos": sig_result["pilares_inseridos"],
                "ignorados": sig_result["pilares_ignorados"],
                "estados": sig_result["pilares"],
            },
            "inputs_manuais_faltantes": sig_result["inputs_manuais_faltantes"],
        }
    except Exception as exc:
        finish_ingestion_run(
            conn,
            run_id=run_id,
            status="FALHA",
            registros_inseridos=0,
            registros_ignorados=0,
            erro_resumo=f"{type(exc).__name__}: {exc}",
        )
        raise
