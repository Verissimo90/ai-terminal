"""Normalização de fatos SEC EDGAR: desacumulação YTD, derivação de Q4, CAPEX total e TTM.

Regras do contrato v1.1:
- Calendarização obrigatória via ``calendar.map_end_date_to_calendar_quarter`` (``desvio_dias <= 45``).
- Fluxos acumulados em 10-Q (``FLUXO_YTD``) convertidos para trimestral isolado:
  ``Q2 = 6M - Q1``, ``Q3 = 9M - 6M``, marcados com ``derivado = 1`` e ``classe_dado = 'B'``.
- Derivação explícita do 4º trimestre fiscal: ``Q4 = FY - 9M`` (ou fallback ``FY - (Q1 + Q2 + Q3)``),
  marcado com ``derivado = 1`` e ``classe_dado = 'B'``.
- Campos obrigatórios por hyperscaler: ``Revenue``, ``CFO``, ``CAPEX_caixa``, ``CAPEX_arrend_fin``
  (0 se ausente/n.a. com nota), ``CAPEX_total`` (``CAPEX_caixa + CAPEX_arrend_fin``, derivado Classe B),
  ``DA``, ``GrossProfit`` (com derivação auxiliar ``Revenue - COGS`` se ausente) e ``OpIncome``.
- Métricas TTM (soma móvel de 4 trimestres calendário consecutivos):
  ``CAPEX_total_TTM``, ``Revenue_TTM``, ``CFO_TTM``, ``DA_TTM``, ``CAPEX_sobre_CFO``,
  ``DA_sobre_Receita`` e ``FCF_Margin_Exibicao`` (explicitamente ``apenas_exibicao = 1``).
"""

from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Mapping, Sequence

import pandas as pd

from terminal.normalize.calendar import (
    DEFAULT_MAX_DESVIO_DIAS,
    CalendarizationError,
    classify_period_duration,
    detect_quarter_sequence_gaps,
    format_quarter,
    map_end_date_to_calendar_quarter,
    parse_iso_date,
    parse_quarter_str,
    previous_quarters,
    quarter_to_index,
    shift_quarter,
)

HYPERSCALER_TICKERS: tuple[str, ...] = ("MSFT", "AMZN", "GOOGL", "META")
SEMIS_DIO_TICKERS: tuple[str, ...] = ("NVDA", "AMD", "MU", "AVGO")
CHAIN_US_EXTRA_TICKERS: tuple[str, ...] = (
    "NOW",
    "CRM",
    "SNOW",
    "DDOG",
    "MDB",
    "NET",
    "CRWD",
    "PANW",
    "ORCL",
    "VRT",
    "ETN",
    "GEV",
    "VST",
    "MRVL",
    "COHR",
    "LITE",
    "AMKR",
    "ROK",
    "CRWV",
)

ALLOWED_SEC_FORMS: frozenset[str] = frozenset({"10-Q", "10-K", "10-Q/A", "10-K/A"})

# Mapeamento canônico entre conceitos em cfg_xbrl_tags/fatos_edgar e rótulos de saída
CONCEITO_TO_FIELD: dict[str, str] = {
    "receita_total": "Revenue",
    "cfo": "CFO",
    "capex_caixa": "CAPEX_caixa",
    "capex_arrendamento_financeiro": "CAPEX_arrend_fin",
    "capex_total": "CAPEX_total",
    "depreciacao_amortizacao": "DA",
    "lucro_bruto": "GrossProfit",
    "custo_mercadoria_vendida": "COGS",
    "lucro_operacional": "OpIncome",
    "estoques": "Inventory",
    "emissao_divida": "Divida_emissao",
    "amortizacao_divida": "Divida_pagamento",
    "rpo_total": "RPO",
    "crpo": "cRPO",
}

FIELD_TO_CONCEITO: dict[str, str] = {v: k for k, v in CONCEITO_TO_FIELD.items()}

HYPERSCALER_SOURCE_CONCEITOS: tuple[str, ...] = (
    "receita_total",
    "cfo",
    "capex_caixa",
    "capex_arrendamento_financeiro",
    "depreciacao_amortizacao",
    "lucro_bruto",
    "custo_mercadoria_vendida",
    "lucro_operacional",
    "emissao_divida",
    "amortizacao_divida",
    "rpo_total",
)

SEMIS_DIO_SOURCE_CONCEITOS: tuple[str, ...] = (
    "receita_total",
    "lucro_bruto",
    "custo_mercadoria_vendida",
    "estoques",
    "lucro_operacional",
    "cfo",
    "capex_caixa",
    "capex_arrendamento_financeiro",
)

CHAIN_US_SOURCE_CONCEITOS: tuple[str, ...] = (
    "receita_total",
    "lucro_bruto",
    "custo_mercadoria_vendida",
    "lucro_operacional",
    "cfo",
    "capex_caixa",
    "capex_arrendamento_financeiro",
    "rpo_total",
    "crpo",
)

CORE_OUTPUT_FIELDS: tuple[str, ...] = (
    "Revenue",
    "CFO",
    "CAPEX_caixa",
    "CAPEX_arrend_fin",
    "CAPEX_total",
    "DA",
    "GrossProfit",
    "OpIncome",
)

FLOW_OUTPUT_FIELDS: tuple[str, ...] = (
    *CORE_OUTPUT_FIELDS,
    "COGS",
    "Divida_emissao",
    "Divida_pagamento",
)

BALANCE_OUTPUT_FIELDS: tuple[str, ...] = (
    "Inventory",
    "RPO",
    "cRPO",
)

SPORADIC_FINANCING_CONCEITOS: frozenset[str] = frozenset({"emissao_divida", "amortizacao_divida"})


def get_source_conceitos_for_ticker(ticker: str) -> tuple[str, ...]:
    """Retorna a lista de conceitos XBRL a extrair conforme o papel do emissor no universo."""
    t = ticker.strip().upper()
    if t in HYPERSCALER_TICKERS:
        return HYPERSCALER_SOURCE_CONCEITOS
    if t in SEMIS_DIO_TICKERS:
        return SEMIS_DIO_SOURCE_CONCEITOS
    if t == "CRWV":
        return (*CHAIN_US_SOURCE_CONCEITOS, "emissao_divida", "amortizacao_divida")
    return CHAIN_US_SOURCE_CONCEITOS

DEFAULT_IN_SAMPLE_CUTOFF = "2026-12-18"


@dataclass(frozen=True)
class TagSpec:
    """Especificação priorizada de uma tag XBRL para um conceito."""

    prioridade: int
    taxonomia: str
    tag_xbrl: str
    unidade: str = "USD"


@dataclass(frozen=True)
class RawPeriodFact:
    """Observação bruta deduplicada por período ``(start, end)`` extraída do ``companyfacts``."""

    start: date | None
    end: date
    duration_kind: str  # 'Q', 'YTD_6M', 'YTD_9M', 'FY', 'SALDO'
    valor: float
    unidade: str
    taxonomia: str
    tag_xbrl: str
    form_sec: str
    accession_number: str
    filed_at: str
    prioridade_tag: int


@dataclass(frozen=True)
class NormalizedEdgarFact:
    """Fato normalizado pronto para persistência append-only em ``fatos_edgar``."""

    ticker: str
    cik: str
    conceito: str
    frame_calendario: str
    ano_calendario: int
    trimestre_calendario: int | None
    tipo_periodo: str  # 'Q', 'YTD', 'FY'
    data_inicio: str | None
    data_fim: str
    valor: float
    unidade: str
    moeda: str
    taxonomia: str
    tag_xbrl: str
    form_sec: str
    accession_number: str
    filed_at: str
    derivado: int
    formula_derivacao: str | None
    classe_dado: str
    in_sample: int
    desvio_dias: int = 0

    @property
    def periodo(self) -> str:
        if self.trimestre_calendario is None:
            return f"{self.ano_calendario:04d}"
        return format_quarter(self.ano_calendario, self.trimestre_calendario)


def _is_in_sample(filed_at: str | None, cutoff: str = DEFAULT_IN_SAMPLE_CUTOFF) -> int:
    if not filed_at:
        return 1
    return 1 if str(filed_at)[:10] <= cutoff else 0


def _form_rank(form: str) -> tuple[int, int]:
    """Desempate entre formulários: emendas > 10-K > 10-Q."""
    f = form.upper().strip()
    is_amend = 1 if f.endswith("/A") else 0
    is_10k = 1 if f.startswith("10-K") else 0
    return (is_amend, is_10k)


def _select_distinct_vintages(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Retorna a sequência cronológica de vintages distintos para um mesmo ``(start, end)``.

    Preserva simultaneamente:
    1. Acurácia contábil (restatements em 10-K/A ou comparativos revisados geram novo vintage).
    2. Disciplina Point-in-Time (comparativo que repete o mesmo número dentro de ``tol``
       preserva a data de publicação original, enquanto mudanças reais preservam o vintage
       pré-restatement para consultas históricas ``data_publicacao <= data_ref``).
    """
    ordered = sorted(
        candidates,
        key=lambda r: (
            str(r.get("filed") or ""),
            _form_rank(str(r.get("form") or "")),
            str(r.get("accn") or ""),
        ),
    )
    vintages: list[dict[str, Any]] = []
    for item in ordered:
        val = float(item["val"])
        filed_day = str(item.get("filed") or "")[:10]
        if not vintages:
            vintages.append(item)
            continue
        prev = vintages[-1]
        prev_val = float(prev["val"])
        tol = 1e-6 * max(1.0, abs(prev_val))
        if abs(val - prev_val) <= tol:
            continue
        if filed_day == str(prev.get("filed") or "")[:10]:
            vintages[-1] = item
        else:
            vintages.append(item)
    return vintages


def _select_authoritative_observation(candidates: list[dict[str, Any]]) -> dict[str, Any]:
    """Seleciona o vintage autoritativo (mais recente) com o ``filed`` mais antigo desse valor."""
    return _select_distinct_vintages(candidates)[-1]


def extract_tag_period_facts(
    companyfacts: Mapping[str, Any],
    tag_spec: TagSpec,
    *,
    tipo_fluxo: str,
    allowed_forms: frozenset[str] = ALLOWED_SEC_FORMS,
) -> list[RawPeriodFact]:
    """Extrai e deduplica fatos por ``(start, end)`` de uma tag XBRL específica do JSON ``companyfacts``."""
    facts_root = companyfacts.get("facts") or {}
    tax_node = facts_root.get(tag_spec.taxonomia) or {}
    tag_node = tax_node.get(tag_spec.tag_xbrl) or {}
    units_node = tag_node.get("units") or {}
    raw_items = units_node.get(tag_spec.unidade) or []
    if not raw_items:
        return []

    is_balance = tipo_fluxo in ("SALDO", "PONTO_NO_TEMPO")
    grouped: dict[tuple[date | None, date, str], list[dict[str, Any]]] = {}

    for item in raw_items:
        form = str(item.get("form") or "").strip().upper()
        if form not in allowed_forms:
            continue
        val_raw = item.get("val")
        end_raw = item.get("end")
        filed_raw = item.get("filed")
        if val_raw is None or not end_raw or not filed_raw:
            continue
        try:
            val_num = float(val_raw)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(val_num):
            continue
        try:
            end_dt = parse_iso_date(str(end_raw))
        except ValueError:
            continue

        if is_balance:
            key = (None, end_dt, "SALDO")
        else:
            start_raw = item.get("start")
            if not start_raw:
                continue
            try:
                start_dt = parse_iso_date(str(start_raw))
            except ValueError:
                continue
            dur_kind = classify_period_duration(start_dt, end_dt)
            if dur_kind is None:
                continue
            key = (start_dt, end_dt, dur_kind)

        grouped.setdefault(key, []).append(item)

    results: list[RawPeriodFact] = []
    for (start_dt, end_dt, dur_kind), bucket in grouped.items():
        for chosen in _select_distinct_vintages(bucket):
            results.append(
                RawPeriodFact(
                    start=start_dt,
                    end=end_dt,
                    duration_kind=dur_kind,
                    valor=float(chosen["val"]),
                    unidade=tag_spec.unidade,
                    taxonomia=tag_spec.taxonomia,
                    tag_xbrl=tag_spec.tag_xbrl,
                    form_sec=str(chosen.get("form") or "").strip().upper(),
                    accession_number=str(chosen.get("accn") or "").strip(),
                    filed_at=str(chosen.get("filed") or "").strip()[:10],
                    prioridade_tag=tag_spec.prioridade,
                )
            )

    results.sort(key=lambda f: (f.end, f.start or date.min, f.duration_kind, f.filed_at, f.accession_number))
    return results


def _cluster_fiscal_year_start(candidate: date, existing_starts: list[date], tol_days: int = 4) -> date:
    """Agrupa datas ``start`` dentro de ±``tol_days`` (acomoda calendários de 52/53 semanas)."""
    for st in existing_starts:
        if abs((candidate - st).days) <= tol_days:
            return st
    existing_starts.append(candidate)
    return candidate


def _normalize_single_tag_flows(
    raw_facts: Sequence[RawPeriodFact],
    *,
    ticker: str,
    cik: str,
    conceito: str,
    tipo_fluxo: str,
    derivar_q4: bool = True,
    max_desvio_dias: int = DEFAULT_MAX_DESVIO_DIAS,
    in_sample_cutoff: str = DEFAULT_IN_SAMPLE_CUTOFF,
) -> tuple[dict[str, NormalizedEdgarFact], list[NormalizedEdgarFact]]:
    """Normaliza uma série de fatos de uma única tag em trimestres calendário isolados + YTD/FY brutos.

    Retorna:
    - ``standalone_by_quarter``: mapa ``'YYYYQn' -> NormalizedEdgarFact`` (``tipo_periodo='Q'``)
    - ``audit_raw_facts``: lista de fatos brutos ``YTD`` e ``FY`` para auditoria em ``fatos_edgar``
    """
    standalone_by_quarter: dict[str, NormalizedEdgarFact] = {}
    audit_raw_facts: list[NormalizedEdgarFact] = []

    def _register_standalone(periodo: str, fact: NormalizedEdgarFact) -> None:
        """Mantém o vintage mais recente em ``standalone_by_quarter`` e preserva vintages pré-restatement."""
        prev = standalone_by_quarter.get(periodo)
        if prev is None:
            standalone_by_quarter[periodo] = fact
            return
        tol = 1e-6 * max(1.0, abs(prev.valor))
        if abs(fact.valor - prev.valor) <= tol:
            # Mesmo valor dentro da tolerância: mantém o filed mais antigo
            if fact.filed_at < prev.filed_at:
                standalone_by_quarter[periodo] = fact
            return
        if fact.filed_at > prev.filed_at:
            audit_raw_facts.append(prev)
            standalone_by_quarter[periodo] = fact
        elif fact.filed_at < prev.filed_at:
            audit_raw_facts.append(fact)
        else:
            # Mesmo dia: mantém versão de maior precedência
            if _form_rank(fact.form_sec) >= _form_rank(prev.form_sec):
                standalone_by_quarter[periodo] = fact

    if not raw_facts:
        return standalone_by_quarter, audit_raw_facts

    if tipo_fluxo in ("SALDO", "PONTO_NO_TEMPO"):
        for f in raw_facts:
            try:
                cq = map_end_date_to_calendar_quarter(f.end, max_desvio_dias=max_desvio_dias)
            except CalendarizationError:
                continue
            _register_standalone(
                cq.periodo,
                NormalizedEdgarFact(
                    ticker=ticker,
                    cik=cik,
                    conceito=conceito,
                    frame_calendario=cq.frame_calendario,
                    ano_calendario=cq.ano,
                    trimestre_calendario=cq.trimestre,
                    tipo_periodo="Q",
                    data_inicio=None,
                    data_fim=f.end.isoformat(),
                    valor=f.valor,
                    unidade=f.unidade,
                    moeda=f.unidade if len(f.unidade) == 3 else "USD",
                    taxonomia=f.taxonomia,
                    tag_xbrl=f.tag_xbrl,
                    form_sec=f.form_sec,
                    accession_number=f.accession_number,
                    filed_at=f.filed_at,
                    derivado=0,
                    formula_derivacao=None,
                    classe_dado="A",
                    in_sample=_is_in_sample(f.filed_at, in_sample_cutoff),
                    desvio_dias=cq.desvio_dias,
                ),
            )
        return standalone_by_quarter, audit_raw_facts

    # 1. Registra todos os trimestres isolados (Q) reportados diretamente (derivado=0, Classe A)
    direct_q_facts: list[tuple[RawPeriodFact, Any]] = []
    ytd_6m_facts: list[RawPeriodFact] = []
    ytd_9m_facts: list[RawPeriodFact] = []
    fy_facts: list[RawPeriodFact] = []

    for f in raw_facts:
        if f.start is None:
            continue
        if f.duration_kind == "Q":
            try:
                cq = map_end_date_to_calendar_quarter(f.end, max_desvio_dias=max_desvio_dias)
            except CalendarizationError:
                continue
            direct_q_facts.append((f, cq))
            _register_standalone(
                cq.periodo,
                NormalizedEdgarFact(
                    ticker=ticker,
                    cik=cik,
                    conceito=conceito,
                    frame_calendario=cq.frame_calendario,
                    ano_calendario=cq.ano,
                    trimestre_calendario=cq.trimestre,
                    tipo_periodo="Q",
                    data_inicio=f.start.isoformat(),
                    data_fim=f.end.isoformat(),
                    valor=f.valor,
                    unidade=f.unidade,
                    moeda=f.unidade if len(f.unidade) == 3 else "USD",
                    taxonomia=f.taxonomia,
                    tag_xbrl=f.tag_xbrl,
                    form_sec=f.form_sec,
                    accession_number=f.accession_number,
                    filed_at=f.filed_at,
                    derivado=0,
                    formula_derivacao=None,
                    classe_dado="A",
                    in_sample=_is_in_sample(f.filed_at, in_sample_cutoff),
                    desvio_dias=cq.desvio_dias,
                ),
            )
        elif f.duration_kind == "YTD_6M":
            ytd_6m_facts.append(f)
            try:
                cq = map_end_date_to_calendar_quarter(f.end, max_desvio_dias=max_desvio_dias)
                audit_raw_facts.append(
                    NormalizedEdgarFact(
                        ticker=ticker,
                        cik=cik,
                        conceito=conceito,
                        frame_calendario=cq.frame_calendario,
                        ano_calendario=cq.ano,
                        trimestre_calendario=cq.trimestre,
                        tipo_periodo="YTD",
                        data_inicio=f.start.isoformat(),
                        data_fim=f.end.isoformat(),
                        valor=f.valor,
                        unidade=f.unidade,
                        moeda=f.unidade if len(f.unidade) == 3 else "USD",
                        taxonomia=f.taxonomia,
                        tag_xbrl=f.tag_xbrl,
                        form_sec=f.form_sec,
                        accession_number=f.accession_number,
                        filed_at=f.filed_at,
                        derivado=0,
                        formula_derivacao=None,
                        classe_dado="A",
                        in_sample=_is_in_sample(f.filed_at, in_sample_cutoff),
                        desvio_dias=cq.desvio_dias,
                    )
                )
            except CalendarizationError:
                pass
        elif f.duration_kind == "YTD_9M":
            ytd_9m_facts.append(f)
            try:
                cq = map_end_date_to_calendar_quarter(f.end, max_desvio_dias=max_desvio_dias)
                audit_raw_facts.append(
                    NormalizedEdgarFact(
                        ticker=ticker,
                        cik=cik,
                        conceito=conceito,
                        frame_calendario=cq.frame_calendario,
                        ano_calendario=cq.ano,
                        trimestre_calendario=cq.trimestre,
                        tipo_periodo="YTD",
                        data_inicio=f.start.isoformat(),
                        data_fim=f.end.isoformat(),
                        valor=f.valor,
                        unidade=f.unidade,
                        moeda=f.unidade if len(f.unidade) == 3 else "USD",
                        taxonomia=f.taxonomia,
                        tag_xbrl=f.tag_xbrl,
                        form_sec=f.form_sec,
                        accession_number=f.accession_number,
                        filed_at=f.filed_at,
                        derivado=0,
                        formula_derivacao=None,
                        classe_dado="A",
                        in_sample=_is_in_sample(f.filed_at, in_sample_cutoff),
                        desvio_dias=cq.desvio_dias,
                    )
                )
            except CalendarizationError:
                pass
        elif f.duration_kind == "FY":
            # Somente 10-K / 10-K/A reportam ano fiscal completo (evita TTM de 12M divulgado em 10-Q, ex.: AMZN)
            if not f.form_sec.startswith("10-K"):
                continue
            fy_facts.append(f)
            try:
                cq = map_end_date_to_calendar_quarter(f.end, max_desvio_dias=max_desvio_dias)
                audit_raw_facts.append(
                    NormalizedEdgarFact(
                        ticker=ticker,
                        cik=cik,
                        conceito=conceito,
                        frame_calendario=f"CY{cq.ano:04d}",
                        ano_calendario=cq.ano,
                        trimestre_calendario=None,
                        tipo_periodo="FY",
                        data_inicio=f.start.isoformat(),
                        data_fim=f.end.isoformat(),
                        valor=f.valor,
                        unidade=f.unidade,
                        moeda=f.unidade if len(f.unidade) == 3 else "USD",
                        taxonomia=f.taxonomia,
                        tag_xbrl=f.tag_xbrl,
                        form_sec=f.form_sec,
                        accession_number=f.accession_number,
                        filed_at=f.filed_at,
                        derivado=0,
                        formula_derivacao=None,
                        classe_dado="A",
                        in_sample=_is_in_sample(f.filed_at, in_sample_cutoff),
                        desvio_dias=cq.desvio_dias,
                    )
                )
            except CalendarizationError:
                pass

    # 2. Agrupa por início do ano fiscal (fy_start) para desacumulação YTD e derivação de Q4
    fy_starts: list[date] = []
    buckets: dict[date, dict[str, list[RawPeriodFact]]] = {}

    def _bucket_for(start_dt: date) -> dict[str, list[RawPeriodFact]]:
        root = _cluster_fiscal_year_start(start_dt, fy_starts)
        return buckets.setdefault(root, {"q1": [], "ytd_6m": [], "ytd_9m": [], "fy": []})

    def _iter_aligned_pairs(
        primary: list[RawPeriodFact], secondary: list[RawPeriodFact]
    ) -> list[tuple[RawPeriodFact, RawPeriodFact]]:
        """Emparelha vintages cronologicamente preservando alterações em qualquer componente."""
        if not primary or not secondary:
            return []
        p_sorted = sorted(primary, key=lambda x: (x.filed_at, x.accession_number))
        s_sorted = sorted(secondary, key=lambda x: (x.filed_at, x.accession_number))
        dates = sorted({x.filed_at for x in p_sorted} | {x.filed_at for x in s_sorted})
        pairs: list[tuple[RawPeriodFact, RawPeriodFact]] = []
        for dt in dates:
            p_avail = [x for x in p_sorted if x.filed_at <= dt]
            s_avail = [x for x in s_sorted if x.filed_at <= dt]
            if not p_avail or not s_avail:
                continue
            cand = (p_avail[-1], s_avail[-1])
            if not pairs or pairs[-1] != cand:
                pairs.append(cand)
        return pairs

    for f in fy_facts:
        assert f.start is not None
        _bucket_for(f.start)["fy"].append(f)
    for f in ytd_9m_facts:
        assert f.start is not None
        _bucket_for(f.start)["ytd_9m"].append(f)
    for f in ytd_6m_facts:
        assert f.start is not None
        _bucket_for(f.start)["ytd_6m"].append(f)

    # Q1 fiscal é o fato Q cujo start coincide (±4 dias) com o início do ano fiscal
    for f, _cq in direct_q_facts:
        assert f.start is not None
        for root in list(fy_starts):
            if abs((f.start - root).days) <= 4:
                buckets[root]["q1"].append(f)
                break

    for fy_start, b in sorted(buckets.items()):
        q1_list: list[RawPeriodFact] = sorted(b["q1"], key=lambda x: (x.filed_at, x.accession_number))
        ytd_6m_list: list[RawPeriodFact] = sorted(b["ytd_6m"], key=lambda x: (x.filed_at, x.accession_number))
        ytd_9m_list: list[RawPeriodFact] = sorted(b["ytd_9m"], key=lambda x: (x.filed_at, x.accession_number))
        fy_list: list[RawPeriodFact] = sorted(b["fy"], key=lambda x: (x.filed_at, x.accession_number))

        ytd_6m: RawPeriodFact | None = ytd_6m_list[-1] if ytd_6m_list else None
        ytd_9m: RawPeriodFact | None = ytd_9m_list[-1] if ytd_9m_list else None
        fy: RawPeriodFact | None = fy_list[-1] if fy_list else None

        is_sporadic_fin = conceito in SPORADIC_FINANCING_CONCEITOS

        # Derivação Q2 = 6M - Q1 (quando Q2 isolado não foi reportado diretamente)
        if ytd_6m is not None:
            try:
                cq2 = map_end_date_to_calendar_quarter(ytd_6m.end, max_desvio_dias=max_desvio_dias)
            except CalendarizationError:
                cq2 = None
            if cq2 is not None and cq2.periodo not in standalone_by_quarter:
                if q1_list:
                    for y6, q1_v in _iter_aligned_pairs(ytd_6m_list, q1_list):
                        q2_start = (q1_v.end + timedelta(days=1)).isoformat()
                        filed_q2 = max(y6.filed_at, q1_v.filed_at)
                        anchor_accn = y6.accession_number if y6.filed_at >= q1_v.filed_at else q1_v.accession_number
                        anchor_form = y6.form_sec if y6.filed_at >= q1_v.filed_at else q1_v.form_sec
                        _register_standalone(
                            cq2.periodo,
                            NormalizedEdgarFact(
                                ticker=ticker,
                                cik=cik,
                                conceito=conceito,
                                frame_calendario=cq2.frame_calendario,
                                ano_calendario=cq2.ano,
                                trimestre_calendario=cq2.trimestre,
                                tipo_periodo="Q",
                                data_inicio=q2_start,
                                data_fim=y6.end.isoformat(),
                                valor=round(y6.valor - q1_v.valor, 6),
                                unidade=y6.unidade,
                                moeda=y6.unidade if len(y6.unidade) == 3 else "USD",
                                taxonomia=y6.taxonomia,
                                tag_xbrl=y6.tag_xbrl,
                                form_sec=anchor_form,
                                accession_number=anchor_accn,
                                filed_at=filed_q2,
                                derivado=1,
                                formula_derivacao="YTD_6M - Q1",
                                classe_dado="B",
                                in_sample=_is_in_sample(filed_q2, in_sample_cutoff),
                                desvio_dias=cq2.desvio_dias,
                            ),
                        )
                elif is_sporadic_fin:
                    # Fluxo esporádico de financiamento omitido no Q1 10-Q (ex.: emissão $0 no Q1)
                    q2_start = (fy_start + timedelta(days=90)).isoformat()
                    for y6 in ytd_6m_list:
                        _register_standalone(
                            cq2.periodo,
                            NormalizedEdgarFact(
                                ticker=ticker,
                                cik=cik,
                                conceito=conceito,
                                frame_calendario=cq2.frame_calendario,
                                ano_calendario=cq2.ano,
                                trimestre_calendario=cq2.trimestre,
                                tipo_periodo="Q",
                                data_inicio=q2_start,
                                data_fim=y6.end.isoformat(),
                                valor=round(y6.valor, 6),
                                unidade=y6.unidade,
                                moeda=y6.unidade if len(y6.unidade) == 3 else "USD",
                                taxonomia=y6.taxonomia,
                                tag_xbrl=y6.tag_xbrl,
                                form_sec=y6.form_sec,
                                accession_number=y6.accession_number,
                                filed_at=y6.filed_at,
                                derivado=1,
                                formula_derivacao="YTD_6M - 0 (Q1 ausente)",
                                classe_dado="B",
                                in_sample=_is_in_sample(y6.filed_at, in_sample_cutoff),
                                desvio_dias=cq2.desvio_dias,
                            ),
                        )

        # Derivação Q3 = 9M - 6M (ou fallback 9M - (Q1 + Q2))
        if ytd_9m is not None:
            try:
                cq3 = map_end_date_to_calendar_quarter(ytd_9m.end, max_desvio_dias=max_desvio_dias)
            except CalendarizationError:
                cq3 = None
            if cq3 is not None and cq3.periodo not in standalone_by_quarter:
                if ytd_6m_list:
                    for y9, y6 in _iter_aligned_pairs(ytd_9m_list, ytd_6m_list):
                        q3_start = (y6.end + timedelta(days=1)).isoformat()
                        filed_q3 = max(y9.filed_at, y6.filed_at)
                        anchor_accn = y9.accession_number if y9.filed_at >= y6.filed_at else y6.accession_number
                        anchor_form = y9.form_sec if y9.filed_at >= y6.filed_at else y6.form_sec
                        _register_standalone(
                            cq3.periodo,
                            NormalizedEdgarFact(
                                ticker=ticker,
                                cik=cik,
                                conceito=conceito,
                                frame_calendario=cq3.frame_calendario,
                                ano_calendario=cq3.ano,
                                trimestre_calendario=cq3.trimestre,
                                tipo_periodo="Q",
                                data_inicio=q3_start,
                                data_fim=y9.end.isoformat(),
                                valor=round(y9.valor - y6.valor, 6),
                                unidade=y9.unidade,
                                moeda=y9.unidade if len(y9.unidade) == 3 else "USD",
                                taxonomia=y9.taxonomia,
                                tag_xbrl=y9.tag_xbrl,
                                form_sec=anchor_form,
                                accession_number=anchor_accn,
                                filed_at=filed_q3,
                                derivado=1,
                                formula_derivacao="YTD_9M - YTD_6M",
                                classe_dado="B",
                                in_sample=_is_in_sample(filed_q3, in_sample_cutoff),
                                desvio_dias=cq3.desvio_dias,
                            ),
                        )
                else:
                    prev2 = previous_quarters(cq3.periodo, count=3)
                    p_q1, p_q2 = prev2[0], prev2[1]
                    if p_q1 in standalone_by_quarter and p_q2 in standalone_by_quarter:
                        f_q1 = standalone_by_quarter[p_q1]
                        f_q2 = standalone_by_quarter[p_q2]
                        if f_q1.data_inicio and abs((parse_iso_date(f_q1.data_inicio) - fy_start).days) <= 4:
                            for y9 in ytd_9m_list:
                                filed_q3 = max(y9.filed_at, f_q1.filed_at, f_q2.filed_at)
                                q3_start = (parse_iso_date(f_q2.data_fim) + timedelta(days=1)).isoformat()
                                _register_standalone(
                                    cq3.periodo,
                                    NormalizedEdgarFact(
                                        ticker=ticker,
                                        cik=cik,
                                        conceito=conceito,
                                        frame_calendario=cq3.frame_calendario,
                                        ano_calendario=cq3.ano,
                                        trimestre_calendario=cq3.trimestre,
                                        tipo_periodo="Q",
                                        data_inicio=q3_start,
                                        data_fim=y9.end.isoformat(),
                                        valor=round(y9.valor - (f_q1.valor + f_q2.valor), 6),
                                        unidade=y9.unidade,
                                        moeda=y9.unidade if len(y9.unidade) == 3 else "USD",
                                        taxonomia=y9.taxonomia,
                                        tag_xbrl=y9.tag_xbrl,
                                        form_sec=y9.form_sec,
                                        accession_number=y9.accession_number,
                                        filed_at=filed_q3,
                                        derivado=1,
                                        formula_derivacao="YTD_9M - (Q1 + Q2)",
                                        classe_dado="B",
                                        in_sample=_is_in_sample(filed_q3, in_sample_cutoff),
                                        desvio_dias=cq3.desvio_dias,
                                    ),
                                )
                    elif is_sporadic_fin:
                        prior_vals = [
                            standalone_by_quarter[p].valor
                            for p in (p_q1, p_q2)
                            if p in standalone_by_quarter
                        ]
                        q3_start = (fy_start + timedelta(days=180)).isoformat()
                        for y9 in ytd_9m_list:
                            _register_standalone(
                                cq3.periodo,
                                NormalizedEdgarFact(
                                    ticker=ticker,
                                    cik=cik,
                                    conceito=conceito,
                                    frame_calendario=cq3.frame_calendario,
                                    ano_calendario=cq3.ano,
                                    trimestre_calendario=cq3.trimestre,
                                    tipo_periodo="Q",
                                    data_inicio=q3_start,
                                    data_fim=y9.end.isoformat(),
                                    valor=round(y9.valor - sum(prior_vals), 6),
                                    unidade=y9.unidade,
                                    moeda=y9.unidade if len(y9.unidade) == 3 else "USD",
                                    taxonomia=y9.taxonomia,
                                    tag_xbrl=y9.tag_xbrl,
                                    form_sec=y9.form_sec,
                                    accession_number=y9.accession_number,
                                    filed_at=y9.filed_at,
                                    derivado=1,
                                    formula_derivacao="YTD_9M - prior_Q (ausentes=0)",
                                    classe_dado="B",
                                    in_sample=_is_in_sample(y9.filed_at, in_sample_cutoff),
                                    desvio_dias=cq3.desvio_dias,
                                ),
                            )

        # Derivação Q4 = FY - 9M (preferencial) ou fallback FY - (Q1 + Q2 + Q3)
        if derivar_q4 and fy is not None:
            try:
                cq4 = map_end_date_to_calendar_quarter(fy.end, max_desvio_dias=max_desvio_dias)
            except CalendarizationError:
                cq4 = None
            if cq4 is not None and cq4.periodo not in standalone_by_quarter:
                if ytd_9m_list:
                    for fy_v, y9 in _iter_aligned_pairs(fy_list, ytd_9m_list):
                        q4_start = (y9.end + timedelta(days=1)).isoformat()
                        filed_q4 = max(fy_v.filed_at, y9.filed_at)
                        anchor_accn = fy_v.accession_number if fy_v.filed_at >= y9.filed_at else y9.accession_number
                        anchor_form = fy_v.form_sec if fy_v.filed_at >= y9.filed_at else y9.form_sec
                        _register_standalone(
                            cq4.periodo,
                            NormalizedEdgarFact(
                                ticker=ticker,
                                cik=cik,
                                conceito=conceito,
                                frame_calendario=cq4.frame_calendario,
                                ano_calendario=cq4.ano,
                                trimestre_calendario=cq4.trimestre,
                                tipo_periodo="Q",
                                data_inicio=q4_start,
                                data_fim=fy_v.end.isoformat(),
                                valor=round(fy_v.valor - y9.valor, 6),
                                unidade=fy_v.unidade,
                                moeda=fy_v.unidade if len(fy_v.unidade) == 3 else "USD",
                                taxonomia=fy_v.taxonomia,
                                tag_xbrl=fy_v.tag_xbrl,
                                form_sec=anchor_form,
                                accession_number=anchor_accn,
                                filed_at=filed_q4,
                                derivado=1,
                                formula_derivacao="FY - YTD_9M",
                                classe_dado="B",
                                in_sample=_is_in_sample(filed_q4, in_sample_cutoff),
                                desvio_dias=cq4.desvio_dias,
                            ),
                        )
                else:
                    prev3 = previous_quarters(cq4.periodo, count=4)[:3]
                    if all(p in standalone_by_quarter for p in prev3):
                        f1, f2, f3 = (standalone_by_quarter[p] for p in prev3)
                        if f1.data_inicio and abs((parse_iso_date(f1.data_inicio) - fy_start).days) <= 4:
                            for fy_v in fy_list:
                                filed_q4 = max(fy_v.filed_at, f1.filed_at, f2.filed_at, f3.filed_at)
                                q4_start = (parse_iso_date(f3.data_fim) + timedelta(days=1)).isoformat()
                                _register_standalone(
                                    cq4.periodo,
                                    NormalizedEdgarFact(
                                        ticker=ticker,
                                        cik=cik,
                                        conceito=conceito,
                                        frame_calendario=cq4.frame_calendario,
                                        ano_calendario=cq4.ano,
                                        trimestre_calendario=cq4.trimestre,
                                        tipo_periodo="Q",
                                        data_inicio=q4_start,
                                        data_fim=fy_v.end.isoformat(),
                                        valor=round(fy_v.valor - (f1.valor + f2.valor + f3.valor), 6),
                                        unidade=fy_v.unidade,
                                        moeda=fy_v.unidade if len(fy_v.unidade) == 3 else "USD",
                                        taxonomia=fy_v.taxonomia,
                                        tag_xbrl=fy_v.tag_xbrl,
                                        form_sec=fy_v.form_sec,
                                        accession_number=fy_v.accession_number,
                                        filed_at=filed_q4,
                                        derivado=1,
                                        formula_derivacao="FY - (Q1 + Q2 + Q3)",
                                        classe_dado="B",
                                        in_sample=_is_in_sample(filed_q4, in_sample_cutoff),
                                        desvio_dias=cq4.desvio_dias,
                                    ),
                                )
                    elif is_sporadic_fin:
                        prior_vals = [
                            standalone_by_quarter[p].valor
                            for p in prev3
                            if p in standalone_by_quarter
                        ]
                        q4_start = (fy_start + timedelta(days=270)).isoformat()
                        for fy_v in fy_list:
                            formula = "FY_ZERO" if fy_v.valor == 0.0 and not prior_vals else "FY - prior_Q (ausentes=0)"
                            _register_standalone(
                                cq4.periodo,
                                NormalizedEdgarFact(
                                    ticker=ticker,
                                    cik=cik,
                                    conceito=conceito,
                                    frame_calendario=cq4.frame_calendario,
                                    ano_calendario=cq4.ano,
                                    trimestre_calendario=cq4.trimestre,
                                    tipo_periodo="Q",
                                    data_inicio=q4_start,
                                    data_fim=fy_v.end.isoformat(),
                                    valor=round(fy_v.valor - sum(prior_vals), 6),
                                    unidade=fy_v.unidade,
                                    moeda=fy_v.unidade if len(fy_v.unidade) == 3 else "USD",
                                    taxonomia=fy_v.taxonomia,
                                    tag_xbrl=fy_v.tag_xbrl,
                                    form_sec=fy_v.form_sec,
                                    accession_number=fy_v.accession_number,
                                    filed_at=fy_v.filed_at,
                                    derivado=1,
                                    formula_derivacao=formula,
                                    classe_dado="B",
                                    in_sample=_is_in_sample(fy_v.filed_at, in_sample_cutoff),
                                    desvio_dias=cq4.desvio_dias,
                                ),
                            )

    return standalone_by_quarter, audit_raw_facts


def normalize_concept_from_companyfacts(
    companyfacts: Mapping[str, Any],
    *,
    ticker: str,
    cik: str,
    conceito: str,
    tag_specs: Sequence[TagSpec],
    tipo_fluxo: str,
    derivar_q4: bool = True,
    min_periodo: str = "2020Q1",
    max_desvio_dias: int = DEFAULT_MAX_DESVIO_DIAS,
    in_sample_cutoff: str = DEFAULT_IN_SAMPLE_CUTOFF,
) -> tuple[dict[str, NormalizedEdgarFact], list[NormalizedEdgarFact]]:
    """Extrai e normaliza um conceito resolvendo múltiplas tags por prioridade.

    Estratégia:
    1. Executa desacumulação e derivação de Q4 dentro de cada tag isoladamente (evita misturar
       definições distintas na mesma subtração).
    2. Mescla trimestres calendário por ordem de prioridade de tag (prioridade menor vence).
    3. Caso algum trimestre ainda falte por troca de tag no meio do ano fiscal, aplica fallback
       combinado por período ``(start, end)`` apenas para os trimestres ausentes.
    """
    min_idx = quarter_to_index(*parse_quarter_str(min_periodo))
    merged_q: dict[str, NormalizedEdgarFact] = {}
    merged_audit: dict[tuple[str, str, str, int, str], NormalizedEdgarFact] = {}
    covered_audit_slots: set[tuple[str, str, str]] = set()
    combined_raw_by_period: dict[tuple[date | None, date, str], list[RawPeriodFact]] = {}

    sorted_specs = sorted(tag_specs, key=lambda s: s.prioridade)

    for spec in sorted_specs:
        raw_facts = extract_tag_period_facts(companyfacts, spec, tipo_fluxo=tipo_fluxo)
        if not raw_facts:
            continue

        by_pkey: dict[tuple[date | None, date, str], list[RawPeriodFact]] = {}
        for rf in raw_facts:
            by_pkey.setdefault((rf.start, rf.end, rf.duration_kind), []).append(rf)
        for pkey, vlist in by_pkey.items():
            if pkey not in combined_raw_by_period:
                combined_raw_by_period[pkey] = vlist

        q_map, audit_list = _normalize_single_tag_flows(
            raw_facts,
            ticker=ticker,
            cik=cik,
            conceito=conceito,
            tipo_fluxo=tipo_fluxo,
            derivar_q4=derivar_q4,
            max_desvio_dias=max_desvio_dias,
            in_sample_cutoff=in_sample_cutoff,
        )

        newly_covered_q: set[str] = set()
        for periodo, fact in q_map.items():
            if periodo not in merged_q:
                merged_q[periodo] = fact
                newly_covered_q.add(periodo)

        newly_covered_audit: set[tuple[str, str, str]] = set()
        for af in audit_list:
            if af.tipo_periodo == "Q":
                if af.periodo not in newly_covered_q:
                    continue
            else:
                slot = (af.frame_calendario, af.tipo_periodo, af.data_fim)
                if slot in covered_audit_slots:
                    continue
                newly_covered_audit.add(slot)
            akey = (af.frame_calendario, af.tipo_periodo, af.data_fim, af.derivado, af.accession_number)
            if akey not in merged_audit:
                merged_audit[akey] = af
        covered_audit_slots.update(newly_covered_audit)

    # Fallback cruzado entre tags somente para trimestres ainda ausentes
    if len(sorted_specs) > 1 and combined_raw_by_period:
        flattened_raw = [rf for vlist in combined_raw_by_period.values() for rf in vlist]
        fallback_q, fallback_audit = _normalize_single_tag_flows(
            flattened_raw,
            ticker=ticker,
            cik=cik,
            conceito=conceito,
            tipo_fluxo=tipo_fluxo,
            derivar_q4=derivar_q4,
            max_desvio_dias=max_desvio_dias,
            in_sample_cutoff=in_sample_cutoff,
        )
        newly_covered_fb_q: set[str] = set()
        for periodo, fact in fallback_q.items():
            if periodo not in merged_q:
                merged_q[periodo] = fact
                newly_covered_fb_q.add(periodo)
        newly_covered_fb_audit: set[tuple[str, str, str]] = set()
        for af in fallback_audit:
            if af.tipo_periodo == "Q":
                if af.periodo not in newly_covered_fb_q:
                    continue
            else:
                slot = (af.frame_calendario, af.tipo_periodo, af.data_fim)
                if slot in covered_audit_slots:
                    continue
                newly_covered_fb_audit.add(slot)
            akey = (af.frame_calendario, af.tipo_periodo, af.data_fim, af.derivado, af.accession_number)
            if akey not in merged_audit:
                merged_audit[akey] = af
        covered_audit_slots.update(newly_covered_fb_audit)

    # Filtra a partir de min_periodo (mantendo >= 2020Q1 para TTM completo a partir de 2021Q1)
    filtered_q = {
        p: f
        for p, f in sorted(merged_q.items(), key=lambda kv: quarter_to_index(*parse_quarter_str(kv[0])))
        if quarter_to_index(*parse_quarter_str(p)) >= min_idx
    }

    min_year = parse_quarter_str(min_periodo)[0]
    filtered_audit = [
        af
        for af in merged_audit.values()
        if (
            af.trimestre_calendario is None and af.ano_calendario >= min_year
        )
        or (
            af.trimestre_calendario is not None
            and quarter_to_index(af.ano_calendario, af.trimestre_calendario) >= min_idx
        )
    ]
    filtered_audit.sort(
        key=lambda f: (f.ano_calendario, f.trimestre_calendario or 0, f.tipo_periodo, f.filed_at, f.accession_number)
    )
    return filtered_q, filtered_audit


def build_derived_issuer_facts(
    *,
    ticker: str,
    cik: str,
    concepts_q: dict[str, dict[str, NormalizedEdgarFact]],
    in_sample_cutoff: str = DEFAULT_IN_SAMPLE_CUTOFF,
) -> tuple[dict[str, dict[str, NormalizedEdgarFact]], list[dict[str, Any]]]:
    """Deriva ``capex_arrendamento_financeiro`` (0 se ausente), ``capex_total`` e fallback de ``lucro_bruto``.

    Retorna ``(concepts_q_enriquecido, quality_notes)``.
    """
    enriched: dict[str, dict[str, NormalizedEdgarFact]] = {k: dict(v) for k, v in concepts_q.items()}
    notes: list[dict[str, Any]] = []

    capex_caixa_map = enriched.setdefault("capex_caixa", {})
    capex_lease_map = enriched.setdefault("capex_arrendamento_financeiro", {})
    capex_total_map = enriched.setdefault("capex_total", {})

    missing_lease_quarters: list[str] = []

    for periodo, cx in sorted(capex_caixa_map.items(), key=lambda kv: quarter_to_index(*parse_quarter_str(kv[0]))):
        lease = capex_lease_map.get(periodo)
        if lease is None:
            missing_lease_quarters.append(periodo)
            lease = NormalizedEdgarFact(
                ticker=ticker,
                cik=cik,
                conceito="capex_arrendamento_financeiro",
                frame_calendario=cx.frame_calendario,
                ano_calendario=cx.ano_calendario,
                trimestre_calendario=cx.trimestre_calendario,
                tipo_periodo="Q",
                data_inicio=cx.data_inicio,
                data_fim=cx.data_fim,
                valor=0.0,
                unidade="USD",
                moeda="USD",
                taxonomia="derived",
                tag_xbrl="AUSENTE_OU_NA_ASSUMIDO_ZERO",
                form_sec=cx.form_sec,
                accession_number=cx.accession_number,
                filed_at=cx.filed_at,
                derivado=1,
                formula_derivacao="AUSENTE_OU_NA_ASSUMIDO_ZERO",
                classe_dado="B",
                in_sample=_is_in_sample(cx.filed_at, in_sample_cutoff),
                desvio_dias=cx.desvio_dias,
            )
            capex_lease_map[periodo] = lease
            formula_total = "capex_caixa + 0 (capex_arrendamento_financeiro ausente/n.a.)"
        else:
            formula_total = "capex_caixa + capex_arrendamento_financeiro"

        filed_tot = max(cx.filed_at, lease.filed_at)
        capex_total_map[periodo] = NormalizedEdgarFact(
            ticker=ticker,
            cik=cik,
            conceito="capex_total",
            frame_calendario=cx.frame_calendario,
            ano_calendario=cx.ano_calendario,
            trimestre_calendario=cx.trimestre_calendario,
            tipo_periodo="Q",
            data_inicio=cx.data_inicio,
            data_fim=cx.data_fim,
            valor=round(cx.valor + lease.valor, 6),
            unidade="USD",
            moeda="USD",
            taxonomia="derived",
            tag_xbrl="CAPEX_total",
            form_sec=cx.form_sec,
            accession_number=cx.accession_number,
            filed_at=filed_tot,
            derivado=1,
            formula_derivacao=formula_total,
            classe_dado="B",
            in_sample=_is_in_sample(filed_tot, in_sample_cutoff),
            desvio_dias=cx.desvio_dias,
        )

    if missing_lease_quarters:
        notes.append(
            {
                "regra": "CAPEX_ARREND_FIN_ASSUMIDO_ZERO",
                "severidade": "INFO",
                "detalhes": {
                    "ticker": ticker,
                    "n_trimestres": len(missing_lease_quarters),
                    "primeiro_trimestre": missing_lease_quarters[0],
                    "ultimo_trimestre": missing_lease_quarters[-1],
                    "nota": "capex_arrendamento_financeiro ausente ou não aplicável no XBRL; registrado como 0 (derivado Classe B).",
                },
            }
        )

    # Derivação auxiliar de GrossProfit = Revenue - COGS quando a tag GrossProfit não for reportada
    rev_map = enriched.get("receita_total", {})
    cogs_map = enriched.get("custo_mercadoria_vendida", {})
    gp_map = enriched.setdefault("lucro_bruto", {})
    derived_gp_quarters: list[str] = []

    for periodo, rev in sorted(rev_map.items(), key=lambda kv: quarter_to_index(*parse_quarter_str(kv[0]))):
        if periodo in gp_map:
            continue
        cogs = cogs_map.get(periodo)
        if cogs is None:
            continue
        filed_gp = max(rev.filed_at, cogs.filed_at)
        gp_map[periodo] = NormalizedEdgarFact(
            ticker=ticker,
            cik=cik,
            conceito="lucro_bruto",
            frame_calendario=rev.frame_calendario,
            ano_calendario=rev.ano_calendario,
            trimestre_calendario=rev.trimestre_calendario,
            tipo_periodo="Q",
            data_inicio=rev.data_inicio,
            data_fim=rev.data_fim,
            valor=round(rev.valor - cogs.valor, 6),
            unidade="USD",
            moeda="USD",
            taxonomia="derived",
            tag_xbrl="Revenue_minus_COGS",
            form_sec=rev.form_sec,
            accession_number=rev.accession_number,
            filed_at=filed_gp,
            derivado=1,
            formula_derivacao="receita_total - custo_mercadoria_vendida",
            classe_dado="B",
            in_sample=_is_in_sample(filed_gp, in_sample_cutoff),
            desvio_dias=rev.desvio_dias,
        )
        derived_gp_quarters.append(periodo)

    if derived_gp_quarters:
        notes.append(
            {
                "regra": "GROSS_PROFIT_DERIVADO_COGS",
                "severidade": "INFO",
                "detalhes": {
                    "ticker": ticker,
                    "n_trimestres": len(derived_gp_quarters),
                    "primeiro_trimestre": derived_gp_quarters[0],
                    "ultimo_trimestre": derived_gp_quarters[-1],
                    "formula": "receita_total - custo_mercadoria_vendida",
                },
            }
        )

    # Derivação auxiliar simétrica: COGS = Revenue - GrossProfit quando COGS ausente (útil para P2.4 DIO_TTM)
    cogs_map = enriched.setdefault("custo_mercadoria_vendida", {})
    derived_cogs_quarters: list[str] = []
    for periodo, rev in sorted(rev_map.items(), key=lambda kv: quarter_to_index(*parse_quarter_str(kv[0]))):
        if periodo in cogs_map:
            continue
        gp = gp_map.get(periodo)
        if gp is None or gp.tag_xbrl == "Revenue_minus_COGS":
            continue
        filed_cogs = max(rev.filed_at, gp.filed_at)
        cogs_map[periodo] = NormalizedEdgarFact(
            ticker=ticker,
            cik=cik,
            conceito="custo_mercadoria_vendida",
            frame_calendario=rev.frame_calendario,
            ano_calendario=rev.ano_calendario,
            trimestre_calendario=rev.trimestre_calendario,
            tipo_periodo="Q",
            data_inicio=rev.data_inicio,
            data_fim=rev.data_fim,
            valor=round(rev.valor - gp.valor, 6),
            unidade="USD",
            moeda="USD",
            taxonomia="derived",
            tag_xbrl="Revenue_minus_GrossProfit",
            form_sec=rev.form_sec,
            accession_number=rev.accession_number,
            filed_at=filed_cogs,
            derivado=1,
            formula_derivacao="receita_total - lucro_bruto",
            classe_dado="B",
            in_sample=_is_in_sample(filed_cogs, in_sample_cutoff),
            desvio_dias=rev.desvio_dias,
        )
        derived_cogs_quarters.append(periodo)

    if derived_cogs_quarters:
        notes.append(
            {
                "regra": "COGS_DERIVADO_GROSS_PROFIT",
                "severidade": "INFO",
                "detalhes": {
                    "ticker": ticker,
                    "n_trimestres": len(derived_cogs_quarters),
                    "primeiro_trimestre": derived_cogs_quarters[0],
                    "ultimo_trimestre": derived_cogs_quarters[-1],
                    "formula": "receita_total - lucro_bruto",
                },
            }
        )

    # Big4 (P4.4): documenta componentes de dívida ausentes em trimestres onde o fluxo de caixa (CFO/CAPEX) foi reportado
    t_upper = ticker.strip().upper()
    if t_upper in HYPERSCALER_TICKERS:
        cf_anchor_map = enriched.get("cfo") or capex_caixa_map
        for conceito_div, regra_nome in (
            ("emissao_divida", "DIVIDA_EMISSAO_AUSENTE_ASSUMIDO_ZERO"),
            ("amortizacao_divida", "DIVIDA_PAGAMENTO_AUSENTE_ASSUMIDO_ZERO"),
        ):
            div_map = enriched.setdefault(conceito_div, {})
            had_any_reported = len(div_map) > 0
            missing_div_q: list[str] = []
            for periodo, anchor in sorted(
                cf_anchor_map.items(),
                key=lambda kv: quarter_to_index(*parse_quarter_str(kv[0])),
            ):
                if periodo in div_map:
                    continue
                missing_div_q.append(periodo)
                div_map[periodo] = NormalizedEdgarFact(
                    ticker=ticker,
                    cik=cik,
                    conceito=conceito_div,
                    frame_calendario=anchor.frame_calendario,
                    ano_calendario=anchor.ano_calendario,
                    trimestre_calendario=anchor.trimestre_calendario,
                    tipo_periodo="Q",
                    data_inicio=anchor.data_inicio,
                    data_fim=anchor.data_fim,
                    valor=0.0,
                    unidade="USD",
                    moeda="USD",
                    taxonomia="derived",
                    tag_xbrl="AUSENTE_OU_NA_ASSUMIDO_ZERO",
                    form_sec=anchor.form_sec,
                    accession_number=anchor.accession_number,
                    filed_at=anchor.filed_at,
                    derivado=1,
                    formula_derivacao="AUSENTE_OU_NA_ASSUMIDO_ZERO",
                    classe_dado="B",
                    in_sample=_is_in_sample(anchor.filed_at, in_sample_cutoff),
                    desvio_dias=anchor.desvio_dias,
                )
            if missing_div_q:
                notes.append(
                    {
                        "regra": regra_nome,
                        "severidade": "INFO" if had_any_reported else "ALERTA",
                        "detalhes": {
                            "ticker": ticker,
                            "conceito": conceito_div,
                            "reportado_em_algum_trimestre": had_any_reported,
                            "n_trimestres_ausentes": len(missing_div_q),
                            "primeiro_trimestre": missing_div_q[0],
                            "ultimo_trimestre": missing_div_q[-1],
                            "nota": (
                                f"{conceito_div} ausente em trimestres com fluxo de caixa reportado; "
                                "registrado como 0 (derivado Classe B) para cálculo auditável de P4.4."
                            ),
                        },
                    }
                )

    # Auditoria de lacunas internas e conceitos obrigatórios ausentes (nunca interpolar!)
    required_concepts: list[str] = ["receita_total", "lucro_bruto", "lucro_operacional", "cfo", "capex_caixa"]
    if t_upper in SEMIS_DIO_TICKERS:
        required_concepts.extend(["custo_mercadoria_vendida", "estoques"])
    for req_conc in required_concepts:
        cmap = enriched.get(req_conc, {})
        if not cmap:
            notes.append(
                {
                    "regra": "CONCEITO_OBRIGATORIO_AUSENTE_EDGAR",
                    "severidade": "ALERTA",
                    "detalhes": {
                        "ticker": ticker,
                        "conceito": req_conc,
                        "nota": "Nenhum fato XBRL encontrado; nunca preenchido por interpolação.",
                    },
                }
            )
            continue
        periods_2021 = [
            p for p in cmap if quarter_to_index(*parse_quarter_str(p)) >= quarter_to_index(2021, 1)
        ]
        gaps = detect_quarter_sequence_gaps(periods_2021)
        if gaps:
            notes.append(
                {
                    "regra": "GAP_TRIMESTRAL_EDGAR",
                    "severidade": "ALERTA",
                    "detalhes": {
                        "ticker": ticker,
                        "conceito": req_conc,
                        "trimestres_ausentes": gaps,
                        "n_gaps": len(gaps),
                        "nota": "Lacuna trimestral detectada no XBRL; mantida como ausente sem interpolação.",
                    },
                }
            )

    return enriched, notes


def compute_issuer_ttm_dataframe(
    quarterly_records: Sequence[Mapping[str, Any]],
    *,
    min_periodo: str | None = "2021Q1",
) -> pd.DataFrame:
    """Calcula métricas TTM (soma móvel de 4 trimestres calendário consecutivos) por emissor.

    Inclui métricas MVP 1 (Big4) e MVP 2 Bloco 3A:
    - ``P4_4``: ``(Divida_emissao_TTM - Divida_pagamento_TTM) / CAPEX_total_TTM``
    - ``DIO_TTM`` (``P2.4``): ``(Inventory / COGS_TTM) * 365`` + ``DIO_TTM_YoY`` / ``DIO_TTM_YoY_dias``
    - ``Revenue_TTM_YoY`` e ``GrossProfit_TTM_YoY`` (base para ``P3.2`` e ``Share_jusante`` do Sinal 4)
    """
    cols = [
        "entidade",
        "periodo",
        "ano_calendario",
        "trimestre_calendario",
        "filed_at",
        "tem_derivado_trimestre",
        "tem_derivado_ttm",
        "n_campos_derivados_trimestre",
        "notas_derivacao",
        *FLOW_OUTPUT_FIELDS,
        *BALANCE_OUTPUT_FIELDS,
        *(f"{f}_TTM" for f in FLOW_OUTPUT_FIELDS),
        "Revenue_TTM_YoY",
        "GrossProfit_TTM_YoY",
        "Divida_liquida_emissao_TTM",
        "P4_4",
        "DIO_TTM",
        "DIO_TTM_YoY",
        "DIO_TTM_YoY_dias",
        "CAPEX_sobre_CFO",
        "DA_sobre_Receita",
        "CAPEX_sobre_Receita",
        "FCF_Margin_Exibicao",
        "cobertura_ok",
        "cobertura_da_ok",
        "cobertura_p4_4_ok",
        "cobertura_dio_ok",
        "n_emissores",
    ]
    if not quarterly_records:
        return pd.DataFrame(columns=cols)

    # Organiza fatos por (ticker, periodo, field)
    by_ticker: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
    for rec in quarterly_records:
        conceito = str(rec["conceito"]).strip().lower()
        field = CONCEITO_TO_FIELD.get(conceito)
        if field is None:
            continue
        ticker = str(rec["ticker"]).strip().upper()
        raw_per = rec.get("periodo") or rec.get("frame_calendario")
        if not raw_per:
            continue
        ano, tri = parse_quarter_str(str(raw_per))
        periodo = format_quarter(ano, tri)
        by_ticker.setdefault(ticker, {}).setdefault(periodo, {})[field] = {
            "valor": float(rec["valor"]),
            "filed_at": str(rec.get("filed_at") or "")[:10] or None,
            "derivado": int(rec.get("derivado") or 0),
            "formula_derivacao": rec.get("formula_derivacao"),
        }

    min_idx = quarter_to_index(*parse_quarter_str(min_periodo)) if min_periodo else None
    out_rows: list[dict[str, Any]] = []

    for ticker, period_map in sorted(by_ticker.items()):
        sorted_periods = sorted(period_map.keys(), key=lambda p: quarter_to_index(*parse_quarter_str(p)))
        # Pré-calcula todos os períodos para viabilizar YoY exato contra t-4 antes do filtro min_periodo
        computed_by_period: dict[str, dict[str, Any]] = {}

        for periodo in sorted_periods:
            ano, tri = parse_quarter_str(periodo)
            q_data = period_map[periodo]
            window = previous_quarters(periodo, count=4)

            filed_dates = [v["filed_at"] for v in q_data.values() if v.get("filed_at")]
            latest_filed = max(filed_dates) if filed_dates else None

            derived_fields_q = [
                f"{fname}({v['formula_derivacao']})" if v.get("formula_derivacao") else fname
                for fname, v in q_data.items()
                if v["derivado"] == 1
            ]
            tem_deriv_ttm = False
            for wp in window:
                wdata = period_map.get(wp, {})
                if any(v["derivado"] == 1 for v in wdata.values()):
                    tem_deriv_ttm = True
                    break

            row: dict[str, Any] = {
                "entidade": ticker,
                "periodo": periodo,
                "ano_calendario": ano,
                "trimestre_calendario": tri,
                "filed_at": latest_filed,
                "tem_derivado_trimestre": bool(derived_fields_q),
                "tem_derivado_ttm": tem_deriv_ttm,
                "n_campos_derivados_trimestre": len(derived_fields_q),
                "notas_derivacao": "; ".join(derived_fields_q) if derived_fields_q else "Reportado (Classe A)",
            }

            # Valores trimestrais isolados (fluxos) e saldos de fim de trimestre
            for field in FLOW_OUTPUT_FIELDS:
                row[field] = q_data[field]["valor"] if field in q_data else None
            for field in BALANCE_OUTPUT_FIELDS:
                row[field] = q_data[field]["valor"] if field in q_data else None

            # Somas TTM de 4 trimestres calendário consecutivos (apenas fluxos!)
            for field in FLOW_OUTPUT_FIELDS:
                vals = [
                    period_map[wp][field]["valor"]
                    for wp in window
                    if wp in period_map and field in period_map[wp]
                ]
                row[f"{field}_TTM"] = round(sum(vals), 6) if len(vals) == 4 else None

            capex_ttm = row["CAPEX_total_TTM"]
            cfo_ttm = row["CFO_TTM"]
            rev_ttm = row["Revenue_TTM"]
            da_ttm = row["DA_TTM"]
            cogs_ttm = row["COGS_TTM"]
            inv_q = row["Inventory"]
            div_iss_ttm = row["Divida_emissao_TTM"]
            div_rep_ttm = row["Divida_pagamento_TTM"]

            div_liq_ttm = (
                round(div_iss_ttm - div_rep_ttm, 6)
                if (div_iss_ttm is not None and div_rep_ttm is not None)
                else None
            )
            row["Divida_liquida_emissao_TTM"] = div_liq_ttm
            row["P4_4"] = (
                round(div_liq_ttm / capex_ttm, 6)
                if (div_liq_ttm is not None and capex_ttm is not None and capex_ttm > 0)
                else None
            )
            row["DIO_TTM"] = (
                round((inv_q / cogs_ttm) * 365.0, 6)
                if (inv_q is not None and cogs_ttm is not None and cogs_ttm > 0)
                else None
            )

            row["CAPEX_sobre_CFO"] = (
                round(capex_ttm / cfo_ttm, 6)
                if (capex_ttm is not None and cfo_ttm is not None and cfo_ttm > 0)
                else None
            )
            row["DA_sobre_Receita"] = (
                round(da_ttm / rev_ttm, 6)
                if (da_ttm is not None and rev_ttm is not None and rev_ttm > 0)
                else None
            )
            row["CAPEX_sobre_Receita"] = (
                round(capex_ttm / rev_ttm, 6)
                if (capex_ttm is not None and rev_ttm is not None and rev_ttm > 0)
                else None
            )
            row["FCF_Margin_Exibicao"] = (
                round((cfo_ttm - capex_ttm) / rev_ttm, 6)
                if (cfo_ttm is not None and capex_ttm is not None and rev_ttm is not None and rev_ttm > 0)
                else None
            )
            row["cobertura_ok"] = (
                1
                if (
                    capex_ttm is not None
                    and cfo_ttm is not None
                    and rev_ttm is not None
                )
                else 0
            )
            row["cobertura_da_ok"] = 1 if (da_ttm is not None and rev_ttm is not None) else 0
            row["cobertura_p4_4_ok"] = 1 if row["P4_4"] is not None else 0
            row["cobertura_dio_ok"] = 1 if row["DIO_TTM"] is not None else 0
            row["n_emissores"] = 1
            computed_by_period[periodo] = row

        # Segunda passagem: calcula YoY contra exatamente 4 trimestres anteriores (t - 4)
        for periodo in sorted_periods:
            row = computed_by_period[periodo]
            prev_p = shift_quarter(periodo, -4)
            prev_row = computed_by_period.get(prev_p)

            rev_now = row["Revenue_TTM"]
            rev_prev = prev_row["Revenue_TTM"] if prev_row else None
            row["Revenue_TTM_YoY"] = (
                round((rev_now / rev_prev) - 1.0, 6)
                if (rev_now is not None and rev_prev is not None and rev_prev > 0)
                else None
            )

            gp_now = row["GrossProfit_TTM"]
            gp_prev = prev_row["GrossProfit_TTM"] if prev_row else None
            row["GrossProfit_TTM_YoY"] = (
                round((gp_now / gp_prev) - 1.0, 6)
                if (gp_now is not None and gp_prev is not None and gp_prev > 0)
                else None
            )

            dio_now = row["DIO_TTM"]
            dio_prev = prev_row["DIO_TTM"] if prev_row else None
            row["DIO_TTM_YoY"] = (
                round((dio_now / dio_prev) - 1.0, 6)
                if (dio_now is not None and dio_prev is not None and dio_prev > 0)
                else None
            )
            row["DIO_TTM_YoY_dias"] = (
                round(dio_now - dio_prev, 6)
                if (dio_now is not None and dio_prev is not None)
                else None
            )

            ano, tri = parse_quarter_str(periodo)
            if min_idx is not None and quarter_to_index(ano, tri) < min_idx:
                continue
            out_rows.append(row)

    df = pd.DataFrame.from_records(out_rows, columns=cols)
    if not df.empty:
        df = df.sort_values(["entidade", "ano_calendario", "trimestre_calendario"]).reset_index(drop=True)
    return df


def compute_big4_consolidated_ttm(
    issuer_ttm_df: pd.DataFrame,
    *,
    tickers: Sequence[str] = HYPERSCALER_TICKERS,
    require_full_coverage: bool = True,
) -> pd.DataFrame:
    """Consolida os 4 hyperscalers (``BIG4``) em soma agregada por trimestre calendário."""
    if issuer_ttm_df.empty:
        return pd.DataFrame(columns=issuer_ttm_df.columns)

    expected = [t.upper() for t in tickers]
    sub = issuer_ttm_df[issuer_ttm_df["entidade"].isin(expected)].copy()
    if sub.empty:
        return pd.DataFrame(columns=issuer_ttm_df.columns)

    by_period: dict[str, dict[str, Any]] = {}
    ordered_periods: list[str] = []

    for (ano, tri, periodo), grp in sub.groupby(["ano_calendario", "trimestre_calendario", "periodo"], sort=True):
        present_tickers = sorted(grp["entidade"].unique().tolist())
        n_emissores = len(present_tickers)
        full_present = n_emissores == len(expected)
        if require_full_coverage and not full_present:
            continue

        filed_vals = [str(v) for v in grp["filed_at"].dropna().tolist() if str(v)]
        latest_filed = max(filed_vals) if filed_vals else None

        row: dict[str, Any] = {
            "entidade": "BIG4",
            "periodo": periodo,
            "ano_calendario": int(ano),
            "trimestre_calendario": int(tri),
            "filed_at": latest_filed,
            "tem_derivado_trimestre": bool(grp["tem_derivado_trimestre"].any()),
            "tem_derivado_ttm": bool(grp["tem_derivado_ttm"].any()),
            "n_campos_derivados_trimestre": int(grp["n_campos_derivados_trimestre"].sum()),
            "notas_derivacao": f"Consolidado Big4 ({n_emissores}/{len(expected)} emissores; inclui derivados Classe B)",
        }

        for field in FLOW_OUTPUT_FIELDS:
            if field in grp.columns:
                s_q = grp[field].dropna()
                row[field] = round(float(s_q.sum()), 6) if len(s_q) == n_emissores and n_emissores > 0 else None
            else:
                row[field] = None
            ttm_col = f"{field}_TTM"
            if ttm_col in grp.columns:
                s_ttm = grp[ttm_col].dropna()
                row[ttm_col] = round(float(s_ttm.sum()), 6) if len(s_ttm) == n_emissores and n_emissores > 0 else None
            else:
                row[ttm_col] = None

        for field in BALANCE_OUTPUT_FIELDS:
            row[field] = None

        capex_ttm = row["CAPEX_total_TTM"]
        cfo_ttm = row["CFO_TTM"]
        rev_ttm = row["Revenue_TTM"]
        da_ttm = row["DA_TTM"]
        div_iss_ttm = row["Divida_emissao_TTM"]
        div_rep_ttm = row["Divida_pagamento_TTM"]

        div_liq_ttm = (
            round(div_iss_ttm - div_rep_ttm, 6)
            if (div_iss_ttm is not None and div_rep_ttm is not None)
            else None
        )
        row["Divida_liquida_emissao_TTM"] = div_liq_ttm
        row["P4_4"] = (
            round(div_liq_ttm / capex_ttm, 6)
            if (div_liq_ttm is not None and capex_ttm is not None and capex_ttm > 0)
            else None
        )
        row["DIO_TTM"] = None
        row["DIO_TTM_YoY"] = None
        row["DIO_TTM_YoY_dias"] = None

        row["CAPEX_sobre_CFO"] = (
            round(capex_ttm / cfo_ttm, 6)
            if (capex_ttm is not None and cfo_ttm is not None and cfo_ttm > 0)
            else None
        )
        row["DA_sobre_Receita"] = (
            round(da_ttm / rev_ttm, 6)
            if (da_ttm is not None and rev_ttm is not None and rev_ttm > 0)
            else None
        )
        row["CAPEX_sobre_Receita"] = (
            round(capex_ttm / rev_ttm, 6)
            if (capex_ttm is not None and rev_ttm is not None and rev_ttm > 0)
            else None
        )
        row["FCF_Margin_Exibicao"] = (
            round((cfo_ttm - capex_ttm) / rev_ttm, 6)
            if (cfo_ttm is not None and capex_ttm is not None and rev_ttm is not None and rev_ttm > 0)
            else None
        )
        row["cobertura_ok"] = (
            1
            if (
                full_present
                and capex_ttm is not None
                and cfo_ttm is not None
                and rev_ttm is not None
            )
            else 0
        )
        row["cobertura_da_ok"] = (
            1 if (full_present and da_ttm is not None and rev_ttm is not None) else 0
        )
        row["cobertura_p4_4_ok"] = 1 if (full_present and row["P4_4"] is not None) else 0
        row["cobertura_dio_ok"] = 0
        row["n_emissores"] = n_emissores

        by_period[str(periodo)] = row
        ordered_periods.append(str(periodo))

    out_rows: list[dict[str, Any]] = []
    for periodo in ordered_periods:
        row = by_period[periodo]
        prev_row = by_period.get(shift_quarter(periodo, -4))
        rev_now = row["Revenue_TTM"]
        rev_prev = prev_row["Revenue_TTM"] if prev_row else None
        row["Revenue_TTM_YoY"] = (
            round((rev_now / rev_prev) - 1.0, 6)
            if (rev_now is not None and rev_prev is not None and rev_prev > 0)
            else None
        )
        gp_now = row["GrossProfit_TTM"]
        gp_prev = prev_row["GrossProfit_TTM"] if prev_row else None
        row["GrossProfit_TTM_YoY"] = (
            round((gp_now / gp_prev) - 1.0, 6)
            if (gp_now is not None and gp_prev is not None and gp_prev > 0)
            else None
        )
        out_rows.append(row)

    df = pd.DataFrame.from_records(out_rows, columns=issuer_ttm_df.columns)
    if not df.empty:
        df = df.sort_values(["ano_calendario", "trimestre_calendario"]).reset_index(drop=True)
    return df


def load_chain_ttm_from_db(
    conn: sqlite3.Connection,
    *,
    tickers: Sequence[str] | None = None,
    min_periodo: str | None = "2021Q1",
) -> pd.DataFrame:
    """Lê ``vw_fatos_edgar_atuais`` para qualquer conjunto de emissores EDGAR e retorna TTM + DIO + YoY."""
    if tickers is None:
        rows_cfg = conn.execute(
            "SELECT ticker FROM cfg_ativos WHERE ativo = 1 AND cobertura_edgar = 1 ORDER BY ticker ASC"
        ).fetchall()
        norm_tickers = [str(r["ticker"]).strip().upper() for r in rows_cfg]
    else:
        norm_tickers = [t.strip().upper() for t in tickers]

    if not norm_tickers:
        return pd.DataFrame()

    placeholders = ",".join("?" for _ in norm_tickers)
    rows = conn.execute(
        f"""
        SELECT
            ticker,
            conceito,
            frame_calendario,
            ano_calendario,
            trimestre_calendario,
            valor,
            filed_at,
            derivado,
            formula_derivacao
        FROM vw_fatos_edgar_atuais
        WHERE tipo_periodo = 'Q'
          AND ticker IN ({placeholders})
        ORDER BY ticker ASC, ano_calendario ASC, trimestre_calendario ASC, conceito ASC
        """,
        norm_tickers,
    ).fetchall()

    records = [dict(r) for r in rows]
    return compute_issuer_ttm_dataframe(records, min_periodo=min_periodo)


def load_hyperscaler_ttm_from_db(
    conn: sqlite3.Connection,
    *,
    tickers: Sequence[str] = HYPERSCALER_TICKERS,
    min_periodo: str | None = "2021Q1",
    include_big4: bool = True,
) -> pd.DataFrame:
    """Lê ``vw_fatos_edgar_atuais`` (SQLite local apenas) e retorna TTM dos hyperscalers + Big4."""
    norm_tickers = [t.strip().upper() for t in tickers]
    if not norm_tickers:
        return pd.DataFrame()

    issuer_df = load_chain_ttm_from_db(conn, tickers=norm_tickers, min_periodo=min_periodo)
    if not include_big4 or issuer_df.empty:
        return issuer_df

    big4_df = compute_big4_consolidated_ttm(issuer_df, tickers=norm_tickers, require_full_coverage=True)
    if big4_df.empty:
        return issuer_df
    return pd.concat([big4_df, issuer_df], ignore_index=True)


def _load_existing_kpi_map(conn: sqlite3.Connection) -> dict[tuple[str, str, str], tuple[float | None, int]]:
    existing_rows = conn.execute(
        """
        SELECT k.kpi_id, k.entidade, k.periodo, k.valor, k.cobertura_ok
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
        (str(r["kpi_id"]), str(r["entidade"]), str(r["periodo"])): (r["valor"], int(r["cobertura_ok"]))
        for r in existing_rows
    }


def persist_hyperscaler_kpis(
    conn: sqlite3.Connection,
    ttm_df: pd.DataFrame,
    *,
    run_id: int | None = None,
    in_sample_cutoff: str = DEFAULT_IN_SAMPLE_CUTOFF,
) -> tuple[int, int]:
    """Persiste KPIs TTM (P2.1, P4.1, P4.3, P4.4 e FCF_MARGIN apenas exibição) em ``kpi_valores``."""
    if ttm_df.empty:
        return 0, 0

    from terminal.db import transaction, utc_now_iso

    kpi_specs = (
        ("P2.1", "CAPEX_sobre_Receita", 0, "PENDENTE_CALIBRACAO", "cobertura_ok"),
        ("P4.1", "CAPEX_sobre_CFO", 0, "PENDENTE_CALIBRACAO", "cobertura_ok"),
        ("P4.3", "DA_sobre_Receita", 0, "PENDENTE_CALIBRACAO", "cobertura_da_ok"),
        ("P4.4", "P4_4", 0, "PENDENTE_CALIBRACAO", "cobertura_p4_4_ok"),
        ("FCF_MARGIN", "FCF_Margin_Exibicao", 1, "FIXO_CONTRATO", "cobertura_ok"),
    )

    existing_map = _load_existing_kpi_map(conn)
    now = utc_now_iso()
    inserted = 0
    ignored = 0

    with transaction(conn):
        for row in ttm_df.itertuples(index=False):
            entidade = str(row.entidade)
            periodo = str(row.periodo)
            filed_at = getattr(row, "filed_at", None)
            in_sample = _is_in_sample(filed_at, in_sample_cutoff)
            cobertura_ok = int(row.cobertura_ok)

            for kpi_id, col_name, apenas_exibicao, status_cal, cov_col in kpi_specs:
                val = getattr(row, col_name, None)
                if val is None or (isinstance(val, float) and math.isnan(val)):
                    continue
                val_float = float(val)
                kpi_cov = int(getattr(row, cov_col, cobertura_ok))
                prev = existing_map.get((kpi_id, entidade, periodo))
                if (
                    prev is not None
                    and prev[0] is not None
                    and abs(float(prev[0]) - val_float) <= 1e-6
                    and prev[1] == kpi_cov
                ):
                    ignored += 1
                    continue

                meta: dict[str, Any] = {
                    "filed_at": filed_at,
                    "tem_derivado_ttm": bool(row.tem_derivado_ttm),
                    "n_emissores": int(row.n_emissores),
                    "apenas_exibicao": bool(apenas_exibicao),
                }
                if kpi_id == "P4.4":
                    meta["divida_emissao_ttm"] = getattr(row, "Divida_emissao_TTM", None)
                    meta["divida_pagamento_ttm"] = getattr(row, "Divida_pagamento_TTM", None)
                    meta["divida_liquida_ttm"] = getattr(row, "Divida_liquida_emissao_TTM", None)
                    meta["capex_total_ttm"] = getattr(row, "CAPEX_total_TTM", None)

                conn.execute(
                    """
                    INSERT OR IGNORE INTO kpi_valores (
                        kpi_id, entidade, periodo, valor, valor_is_na, motivo_na,
                        classe_dado, cobertura_ok, n_observacoes, status_calibracao,
                        in_sample, apenas_exibicao, metadados_json, run_id, calculado_em
                    ) VALUES (?, ?, ?, ?, 0, NULL, 'B', ?, 4, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        kpi_id,
                        entidade,
                        periodo,
                        val_float,
                        kpi_cov,
                        status_cal,
                        in_sample,
                        apenas_exibicao,
                        json.dumps(meta, sort_keys=True, ensure_ascii=False),
                        run_id,
                        now,
                    ),
                )
                existing_map[(kpi_id, entidade, periodo)] = (val_float, kpi_cov)
                inserted += 1

    return inserted, ignored


def persist_chain_kpis(
    conn: sqlite3.Connection,
    chain_ttm_df: pd.DataFrame,
    *,
    run_id: int | None = None,
    in_sample_cutoff: str = DEFAULT_IN_SAMPLE_CUTOFF,
) -> tuple[int, int]:
    """Persiste KPIs da cadeia EDGAR (P2.4 DIO_TTM/YoY e bases Revenue_TTM/YoY, GrossProfit_TTM)."""
    if chain_ttm_df.empty:
        return 0, 0

    from terminal.db import transaction, utc_now_iso

    existing_map = _load_existing_kpi_map(conn)
    now = utc_now_iso()
    inserted = 0
    ignored = 0

    semis_set = set(SEMIS_DIO_TICKERS)
    with transaction(conn):
        for row in chain_ttm_df.itertuples(index=False):
            entidade = str(row.entidade).upper()
            periodo = str(row.periodo)
            filed_at = getattr(row, "filed_at", None)
            in_sample = _is_in_sample(filed_at, in_sample_cutoff)

            specs_for_row: list[tuple[str, str, int, dict[str, Any]]] = [
                ("REVENUE_TTM", "Revenue_TTM", 1, {"filed_at": filed_at}),
                ("REVENUE_TTM_YOY", "Revenue_TTM_YoY", 1, {"filed_at": filed_at}),
                ("GROSS_PROFIT_TTM", "GrossProfit_TTM", 1, {"filed_at": filed_at}),
            ]
            if entidade in semis_set:
                dio_yoy = getattr(row, "DIO_TTM_YoY", None)
                dio_yoy_dias = getattr(row, "DIO_TTM_YoY_dias", None)
                dio_meta = {
                    "filed_at": filed_at,
                    "inventory": getattr(row, "Inventory", None),
                    "cogs_ttm": getattr(row, "COGS_TTM", None),
                    "dio_ttm_yoy": None if (dio_yoy is None or (isinstance(dio_yoy, float) and math.isnan(dio_yoy))) else float(dio_yoy),
                    "dio_ttm_yoy_dias": None if (dio_yoy_dias is None or (isinstance(dio_yoy_dias, float) and math.isnan(dio_yoy_dias))) else float(dio_yoy_dias),
                }
                specs_for_row.append(("P2.4", "DIO_TTM", int(getattr(row, "cobertura_dio_ok", 0)), dio_meta))
                specs_for_row.append(("P2.4_YOY", "DIO_TTM_YoY", int(getattr(row, "cobertura_dio_ok", 0)), dio_meta))

            for kpi_id, col_name, kpi_cov, meta in specs_for_row:
                val = getattr(row, col_name, None)
                if val is None or (isinstance(val, float) and math.isnan(val)):
                    continue
                val_float = float(val)
                prev = existing_map.get((kpi_id, entidade, periodo))
                if (
                    prev is not None
                    and prev[0] is not None
                    and abs(float(prev[0]) - val_float) <= 1e-6
                    and prev[1] == kpi_cov
                ):
                    ignored += 1
                    continue

                conn.execute(
                    """
                    INSERT OR IGNORE INTO kpi_valores (
                        kpi_id, entidade, periodo, valor, valor_is_na, motivo_na,
                        classe_dado, cobertura_ok, n_observacoes, status_calibracao,
                        in_sample, apenas_exibicao, metadados_json, run_id, calculado_em
                    ) VALUES (?, ?, ?, ?, 0, NULL, 'B', ?, 4, 'PENDENTE_CALIBRACAO', ?, 0, ?, ?, ?)
                    """,
                    (
                        kpi_id,
                        entidade,
                        periodo,
                        val_float,
                        kpi_cov,
                        in_sample,
                        json.dumps(meta, sort_keys=True, ensure_ascii=False),
                        run_id,
                        now,
                    ),
                )
                existing_map[(kpi_id, entidade, periodo)] = (val_float, kpi_cov)
                inserted += 1

    return inserted, ignored
