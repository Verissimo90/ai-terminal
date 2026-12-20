"""Pipeline de validação e sincronização de ``manual_inputs.yaml`` com conversão FX auditável (Bloco 3A).

Disciplina do contrato v1.1:
- Valida estrutura e campos obrigatórios de ``manual_inputs.yaml``, tolerando listas vazias (0 linhas, sem erro).
- Sincroniza de forma append-only e idempotente para ``inputs_manuais``, ``vida_util_servidores`` e
  ``flags_circularidade``, preservando precedência estrita ``EDGAR > MANUAL`` (``pit_select_financeiro``).
- Converte moedas não-USD (``TWD``, ``EUR``) via ``convert_to_usd`` usando ``fx_series``:
  - Fluxos (``RECEITA``, ``GrossProfit``, ``CAPEX``, ``CFO``, receita mensal TSMC): ``MEDIA_PERIODO``.
  - Saldos (``ESTOQUES``, ``RPO``, ``CRPO``, ``DIVIDA``, balanço): ``FIM_PERIODO``.
- Grava ``fx_serie``, ``fx_operacao``, ``fx_taxa`` e ``fx_agregacao`` auditáveis em ``inputs_manuais``.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

from terminal.db import (
    DEFAULT_MANUAL_INPUTS_PATH,
    _stable_hash,
    finish_ingestion_run,
    load_yaml,
    start_ingestion_run,
    transaction,
    utc_now_iso,
)
from terminal.ingest.fred import convert_period_value_to_usd
from terminal.ingest.prices import log_quality_event

VALID_DATA_CLASSES: frozenset[str] = frozenset({"A", "B", "C", "D"})

BALANCE_METRICS: frozenset[str] = frozenset(
    {
        "ESTOQUES",
        "INVENTORY",
        "INVENTORIES",
        "RPO",
        "RPO_TOTAL",
        "CRPO",
        "DIVIDA",
        "DIVIDA_TOTAL",
        "DEBT",
        "SALDO",
        "ARR",
        "ARR_DECLARADO",
        "NGS_ARR",
    }
)

FLOW_METRICS: frozenset[str] = frozenset(
    {
        "RECEITA",
        "RECEITA_TOTAL",
        "REVENUE",
        "GROSSPROFIT",
        "GROSS_PROFIT",
        "LUCRO_BRUTO",
        "CAPEX",
        "CAPEX_CAIXA",
        "CAPEX_TOTAL",
        "CFO",
        "OPINCOME",
        "LUCRO_OPERACIONAL",
        "DA",
        "DEPRECIACAO_AMORTIZACAO",
        "RECEITA_NUVEM",
        "RECEITA_MENSAL_TWD",
    }
)

MANUAL_LIST_SECTIONS: tuple[str, ...] = (
    "receita_nuvem_trimestral",
    "rpo_backlog_trimestral",
    "emissores_estrangeiros_3_campos",
    "tsmc_receita_mensal",
    "arr_ciberseguranca",
    "arr_privados",
    "vida_util_servidores",
    "flags_circularidade",
    "p1_benchmarks",
    "p2_leiloes_pjm",
    "p6_ifr_robotica",
)


def classify_manual_metric_fx_type(metrica: str, *, explicit_tipo_valor: str | None = None) -> str:
    """Classifica métrica manual em ``'FLUXO'`` (média do período) ou ``'SALDO'`` (fim de período)."""
    if explicit_tipo_valor:
        norm = explicit_tipo_valor.strip().upper()
        if norm in ("FLUXO", "SALDO"):
            return norm
        raise ValueError(f"tipo_valor inválido em manual_inputs.yaml: {explicit_tipo_valor!r}")

    key = metrica.strip().upper()
    if key in BALANCE_METRICS:
        return "SALDO"
    if key in FLOW_METRICS:
        return "FLUXO"
    return "FLUXO"


def validate_manual_inputs_payload(data: dict[str, Any]) -> list[str]:
    """Valida a estrutura de ``manual_inputs.yaml``. Levanta ``ValueError`` em violações críticas."""
    warnings: list[str] = []
    if not isinstance(data, dict):
        raise ValueError(f"manual_inputs.yaml deve conter mapeamento na raiz, obtido {type(data).__name__}.")

    for section in MANUAL_LIST_SECTIONS:
        val = data.get(section)
        if val is None:
            continue
        if not isinstance(val, list):
            raise ValueError(f"Seção '{section}' em manual_inputs.yaml deve ser uma lista.")
        for idx, entry in enumerate(val):
            if not isinstance(entry, dict):
                raise ValueError(f"Entrada #{idx} em '{section}' deve ser um mapeamento YAML.")

    def _require(section: str, idx: int, entry: dict[str, Any], fields: tuple[str, ...]) -> None:
        for f in fields:
            if f not in entry or entry[f] is None or (isinstance(entry[f], str) and not entry[f].strip()):
                raise ValueError(f"Campo obrigatório '{f}' ausente na entrada #{idx} de '{section}'.")
        cls = entry.get("classe_dado")
        if cls is not None and str(cls).upper() not in VALID_DATA_CLASSES:
            raise ValueError(f"classe_dado inválida ({cls!r}) na entrada #{idx} de '{section}'.")

    for idx, entry in enumerate(data.get("receita_nuvem_trimestral") or []):
        _require("receita_nuvem_trimestral", idx, entry, ("ticker", "periodo", "valor_usd", "fonte"))

    for idx, entry in enumerate(data.get("rpo_backlog_trimestral") or []):
        if "valor_usd" in entry and entry["valor_usd"] is not None:
            _require("rpo_backlog_trimestral", idx, entry, ("ticker", "periodo", "valor_usd", "fonte"))
        else:
            _require("rpo_backlog_trimestral", idx, entry, ("ticker", "periodo", "valor", "moeda", "fonte"))

    for idx, entry in enumerate(data.get("emissores_estrangeiros_3_campos") or []):
        _require("emissores_estrangeiros_3_campos", idx, entry, ("ticker", "periodo", "moeda", "fonte"))

    for idx, entry in enumerate(data.get("tsmc_receita_mensal") or []):
        _require("tsmc_receita_mensal", idx, entry, ("periodo", "valor_twd", "fonte"))

    for idx, entry in enumerate(data.get("arr_ciberseguranca") or []):
        _require("arr_ciberseguranca", idx, entry, ("ticker", "periodo", "valor_usd", "fonte"))

    for idx, entry in enumerate(data.get("arr_privados") or []):
        _require("arr_privados", idx, entry, ("entidade", "periodo", "valor_usd", "fonte"))

    for idx, entry in enumerate(data.get("vida_util_servidores") or []):
        _require(
            "vida_util_servidores",
            idx,
            entry,
            ("ticker", "data_efetiva", "periodo_quebra", "vida_util_nova_anos", "fonte"),
        )
        if float(entry["vida_util_nova_anos"]) <= 0:
            raise ValueError(f"vida_util_nova_anos deve ser > 0 na entrada #{idx} de 'vida_util_servidores'.")

    for idx, entry in enumerate(data.get("flags_circularidade") or []):
        _require(
            "flags_circularidade",
            idx,
            entry,
            ("ticker", "periodo", "tipo_evento", "fonte_documento", "resumo"),
        )

    for section in ("p1_benchmarks", "p2_leiloes_pjm", "p6_ifr_robotica"):
        for idx, entry in enumerate(data.get(section) or []):
            _require(section, idx, entry, ("metrica", "periodo", "valor", "fonte"))

    # F-09: coerência temporal para blocos trimestrais (YYYYQ[1-4]): data_publicacao >= period_end
    quarter_end_md = {"1": (3, 31), "2": (6, 30), "3": (9, 30), "4": (12, 31)}
    for section in MANUAL_LIST_SECTIONS:
        for idx, entry in enumerate(data.get(section) or []):
            periodo_str = str(entry.get("periodo", "") or "").strip()
            pub_str = str(entry.get("data_publicacao", "") or "").strip()
            m_q = re.fullmatch(r"(\d{4})Q([1-4])", periodo_str)
            if m_q and re.fullmatch(r"\d{4}-\d{2}-\d{2}", pub_str):
                y = int(m_q.group(1))
                mm, dd = quarter_end_md[m_q.group(2)]
                period_end = date(y, mm, dd).isoformat()
                if pub_str < period_end:
                    raise ValueError(
                        f"Coerência temporal violada na entrada #{idx} de '{section}': "
                        f"data_publicacao ({pub_str}) < period_end ({period_end}) para periodo={periodo_str}."
                    )

    return warnings


def _has_fx_audit_columns(conn: sqlite3.Connection) -> bool:
    cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(inputs_manuais)").fetchall()}
    return {"fx_serie", "fx_operacao", "fx_taxa", "fx_agregacao"}.issubset(cols)


def sync_manual_inputs_with_fx(
    conn: sqlite3.Connection,
    manual_inputs_path: Path | str = DEFAULT_MANUAL_INPUTS_PATH,
    *,
    run_id: int | None = None,
    log_missing_fx: bool = True,
) -> dict[str, Any]:
    """Valida e sincroniza ``manual_inputs.yaml`` aplicando conversão FX auditável via ``fx_series``."""
    path = Path(manual_inputs_path)
    if not path.exists():
        return {
            "inputs_manuais": 0,
            "inputs_manuais_ignorados": 0,
            "vida_util_servidores": 0,
            "flags_circularidade": 0,
            "fx_convertidos": 0,
            "fx_pendentes": 0,
        }

    data = load_yaml(path)
    validate_manual_inputs_payload(data)

    now = utc_now_iso()
    has_fx_cols = _has_fx_audit_columns(conn)
    counts = {
        "inputs_manuais": 0,
        "inputs_manuais_ignorados": 0,
        "vida_util_servidores": 0,
        "flags_circularidade": 0,
        "fx_convertidos": 0,
        "fx_pendentes": 0,
    }
    missing_fx_events: list[dict[str, Any]] = []

    def _insert_manual(
        categoria: str,
        entidade: str,
        metrica: str,
        periodo: str,
        valor: float,
        moeda: str,
        valor_usd_explicit: float | None,
        classe_dado: str,
        is_proxy: bool,
        in_sample: bool,
        fonte: str,
        data_publicacao: str | None,
        observacao: str | None,
        raw_entry: dict[str, Any],
        tipo_valor_override: str | None = None,
    ) -> None:
        moeda_norm = str(moeda).strip().upper()
        val_num = float(valor)
        tipo_valor = classify_manual_metric_fx_type(metrica, explicit_tipo_valor=tipo_valor_override)

        valor_usd_final: float | None = float(valor_usd_explicit) if valor_usd_explicit is not None else None
        fx_serie: str | None = None
        fx_operacao: str | None = None
        fx_taxa: float | None = None
        fx_agregacao: str | None = None

        if moeda_norm == "USD":
            conv = convert_period_value_to_usd(conn, val_num, "USD", str(periodo), tipo_valor=tipo_valor)
            if conv is not None:
                valor_usd_final = conv.valor_usd
                fx_serie = conv.fx_serie
                fx_operacao = conv.fx_operacao
                fx_taxa = conv.fx_taxa
                fx_agregacao = conv.fx_agregacao
        else:
            conv = convert_period_value_to_usd(conn, val_num, moeda_norm, str(periodo), tipo_valor=tipo_valor)
            if conv is not None:
                valor_usd_final = conv.valor_usd
                fx_serie = conv.fx_serie
                fx_operacao = conv.fx_operacao
                fx_taxa = round(conv.fx_taxa, 8)
                fx_agregacao = conv.fx_agregacao
                counts["fx_convertidos"] += 1
            else:
                counts["fx_pendentes"] += 1
                missing_fx_events.append(
                    {
                        "categoria": categoria,
                        "entidade": entidade,
                        "metrica": metrica,
                        "periodo": str(periodo),
                        "moeda": moeda_norm,
                        "tipo_valor": tipo_valor,
                    }
                )

        hash_payload: dict[str, Any] = {
            "categoria": categoria,
            "entidade": entidade,
            "metrica": metrica,
            "periodo": str(periodo),
            "valor": val_num,
            "moeda": moeda_norm,
            "fonte": fonte,
            "raw": raw_entry,
        }
        if moeda_norm != "USD" and fx_taxa is not None:
            hash_payload["fx_serie"] = fx_serie
            hash_payload["fx_operacao"] = fx_operacao
            hash_payload["fx_taxa"] = fx_taxa
            hash_payload["fx_agregacao"] = fx_agregacao

        hash_origem = _stable_hash(hash_payload)

        if has_fx_cols:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO inputs_manuais (
                    categoria, entidade, metrica, periodo, valor, moeda, valor_usd,
                    fx_serie, fx_operacao, fx_taxa, fx_agregacao,
                    classe_dado, is_proxy, in_sample, fonte, data_publicacao, observacao,
                    hash_origem, run_id, registrado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    categoria,
                    entidade,
                    metrica,
                    str(periodo),
                    val_num,
                    moeda_norm,
                    valor_usd_final,
                    fx_serie,
                    fx_operacao,
                    fx_taxa,
                    fx_agregacao,
                    str(classe_dado).upper(),
                    1 if is_proxy else 0,
                    1 if in_sample else 0,
                    fonte,
                    data_publicacao,
                    observacao,
                    hash_origem,
                    run_id,
                    now,
                ),
            )
        else:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO inputs_manuais (
                    categoria, entidade, metrica, periodo, valor, moeda, valor_usd,
                    classe_dado, is_proxy, in_sample, fonte, data_publicacao, observacao,
                    hash_origem, run_id, registrado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    categoria,
                    entidade,
                    metrica,
                    str(periodo),
                    val_num,
                    moeda_norm,
                    valor_usd_final,
                    str(classe_dado).upper(),
                    1 if is_proxy else 0,
                    1 if in_sample else 0,
                    fonte,
                    data_publicacao,
                    observacao,
                    hash_origem,
                    run_id,
                    now,
                ),
            )
        if cur.rowcount > 0:
            counts["inputs_manuais"] += 1
        else:
            counts["inputs_manuais_ignorados"] += 1

    with transaction(conn):
        for entry in data.get("receita_nuvem_trimestral", []) or []:
            _insert_manual(
                categoria="RECEITA_NUVEM",
                entidade=str(entry["ticker"]).upper(),
                metrica=entry.get("metrica", "RECEITA_NUVEM"),
                periodo=entry["periodo"],
                valor=entry["valor_usd"],
                moeda="USD",
                valor_usd_explicit=entry["valor_usd"],
                classe_dado=entry.get("classe_dado", "C"),
                is_proxy=bool(entry.get("is_proxy", False)),
                in_sample=bool(entry.get("in_sample", False)),
                fonte=entry["fonte"],
                data_publicacao=entry.get("data_publicacao"),
                observacao=entry.get("observacao"),
                raw_entry=entry,
                tipo_valor_override="FLUXO",
            )

        for entry in data.get("rpo_backlog_trimestral", []) or []:
            moeda_rpo = str(entry.get("moeda", "USD")).upper()
            val_rpo = entry["valor_usd"] if ("valor_usd" in entry and entry["valor_usd"] is not None) else entry["valor"]
            _insert_manual(
                categoria="RPO_BACKLOG",
                entidade=str(entry["ticker"]).upper(),
                metrica=entry.get("metrica", "RPO_TOTAL"),
                periodo=entry["periodo"],
                valor=val_rpo,
                moeda=moeda_rpo,
                valor_usd_explicit=entry.get("valor_usd"),
                classe_dado=entry.get("classe_dado", "A"),
                is_proxy=bool(entry.get("is_proxy", False)),
                in_sample=bool(entry.get("in_sample", False)),
                fonte=entry["fonte"],
                data_publicacao=entry.get("data_publicacao"),
                observacao=entry.get("observacao"),
                raw_entry=entry,
                tipo_valor_override=entry.get("tipo_valor", "SALDO"),
            )

        for entry in data.get("emissores_estrangeiros_3_campos", []) or []:
            moeda = str(entry["moeda"]).upper()
            campos_estrangeiros = (
                ("receita", "RECEITA", "receita_usd", "FLUXO"),
                ("capex", "CAPEX", "capex_usd", "FLUXO"),
                ("cfo", "CFO", "cfo_usd", "FLUXO"),
                ("GrossProfit", "GrossProfit", "GrossProfit_usd", "FLUXO"),
                ("lucro_bruto", "GrossProfit", "lucro_bruto_usd", "FLUXO"),
                ("estoques", "ESTOQUES", "estoques_usd", "SALDO"),
                ("inventory", "ESTOQUES", "inventory_usd", "SALDO"),
                ("divida", "DIVIDA", "divida_usd", "SALDO"),
            )
            seen_metricas: set[str] = set()
            for campo, metrica_nome, campo_usd, tipo_val in campos_estrangeiros:
                if campo in entry and entry[campo] is not None and metrica_nome not in seen_metricas:
                    seen_metricas.add(metrica_nome)
                    _insert_manual(
                        categoria="ESTRANGEIRO_3_CAMPOS",
                        entidade=str(entry["ticker"]).upper(),
                        metrica=metrica_nome,
                        periodo=entry["periodo"],
                        valor=entry[campo],
                        moeda=moeda,
                        valor_usd_explicit=entry.get(campo_usd),
                        classe_dado=entry.get("classe_dado", "A"),
                        is_proxy=False,
                        in_sample=bool(entry.get("in_sample", False)),
                        fonte=entry["fonte"],
                        data_publicacao=entry.get("data_publicacao"),
                        observacao=entry.get("observacao"),
                        raw_entry={"campo": metrica_nome, **entry},
                        tipo_valor_override=tipo_val,
                    )

        for entry in data.get("tsmc_receita_mensal", []) or []:
            _insert_manual(
                categoria="TSMC_RECEITA_MENSAL",
                entidade="TSM",
                metrica="RECEITA_MENSAL_TWD",
                periodo=entry["periodo"],
                valor=entry["valor_twd"],
                moeda="TWD",
                valor_usd_explicit=entry.get("valor_usd"),
                classe_dado=entry.get("classe_dado", "A"),
                is_proxy=False,
                in_sample=bool(entry.get("in_sample", False)),
                fonte=entry["fonte"],
                data_publicacao=entry.get("data_publicacao"),
                observacao=entry.get("observacao"),
                raw_entry=entry,
                tipo_valor_override="FLUXO",
            )

        for entry in data.get("arr_ciberseguranca", []) or []:
            _insert_manual(
                categoria="ARR_CIBER",
                entidade=str(entry["ticker"]).upper(),
                metrica=entry.get("metrica", "ARR"),
                periodo=entry["periodo"],
                valor=entry["valor_usd"],
                moeda="USD",
                valor_usd_explicit=entry["valor_usd"],
                classe_dado=entry.get("classe_dado", "A"),
                is_proxy=False,
                in_sample=bool(entry.get("in_sample", False)),
                fonte=entry["fonte"],
                data_publicacao=entry.get("data_publicacao"),
                observacao=entry.get("observacao"),
                raw_entry=entry,
                tipo_valor_override="SALDO",
            )

        for entry in data.get("arr_privados", []) or []:
            _insert_manual(
                categoria="ARR_PRIVADO",
                entidade=str(entry["entidade"]).upper(),
                metrica=entry.get("metrica", "ARR_DECLARADO"),
                periodo=entry["periodo"],
                valor=entry["valor_usd"],
                moeda="USD",
                valor_usd_explicit=entry["valor_usd"],
                classe_dado=entry.get("classe_dado", "C"),
                is_proxy=False,
                in_sample=bool(entry.get("in_sample", False)),
                fonte=entry["fonte"],
                data_publicacao=entry.get("data_publicacao"),
                observacao=entry.get("observacao"),
                raw_entry=entry,
                tipo_valor_override="SALDO",
            )

        for key, categoria, default_entidade, default_classe in (
            ("p1_benchmarks", "P1_BENCHMARK", "FRONTIER", "C"),
            ("p2_leiloes_pjm", "PJM_LEILAO", "PJM", "A"),
            ("p6_ifr_robotica", "IFR_ROBOTICA", "IFR", "A"),
        ):
            for entry in data.get(key, []) or []:
                _insert_manual(
                    categoria=categoria,
                    entidade=str(entry.get("entidade", default_entidade)).upper(),
                    metrica=entry["metrica"],
                    periodo=entry["periodo"],
                    valor=entry["valor"],
                    moeda=entry.get("moeda", "USD"),
                    valor_usd_explicit=entry.get("valor_usd"),
                    classe_dado=entry.get("classe_dado", default_classe),
                    is_proxy=bool(entry.get("is_proxy", False)),
                    in_sample=bool(entry.get("in_sample", False)),
                    fonte=entry["fonte"],
                    data_publicacao=entry.get("data_publicacao"),
                    observacao=entry.get("observacao"),
                    raw_entry=entry,
                    tipo_valor_override=entry.get("tipo_valor"),
                )

        for entry in data.get("vida_util_servidores", []) or []:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO vida_util_servidores (
                    ticker, data_efetiva, periodo_quebra, vida_util_anterior_anos,
                    vida_util_nova_anos, quebra_serie, fonte, observacao, run_id, registrado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(entry["ticker"]).upper(),
                    entry["data_efetiva"],
                    entry["periodo_quebra"],
                    entry.get("vida_util_anterior_anos"),
                    float(entry["vida_util_nova_anos"]),
                    1 if entry.get("quebra_serie", True) else 0,
                    entry["fonte"],
                    entry.get("observacao"),
                    run_id,
                    now,
                ),
            )
            if cur.rowcount > 0:
                counts["vida_util_servidores"] += 1

        for entry in data.get("flags_circularidade", []) or []:
            hash_origem = _stable_hash(entry)
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO flags_circularidade (
                    ticker, contraparte, periodo, tipo_evento, valor_estimado_usd,
                    flag_ativo, classe_dado, fonte_documento, data_documento, resumo,
                    hash_origem, run_id, registrado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(entry["ticker"]).upper(),
                    entry.get("contraparte"),
                    str(entry["periodo"]),
                    entry["tipo_evento"],
                    entry.get("valor_estimado_usd"),
                    1 if entry.get("flag_ativo", True) else 0,
                    str(entry.get("classe_dado", "A")).upper(),
                    entry["fonte_documento"],
                    entry.get("data_documento"),
                    entry["resumo"],
                    hash_origem,
                    run_id,
                    now,
                ),
            )
            if cur.rowcount > 0:
                counts["flags_circularidade"] += 1

    if log_missing_fx and missing_fx_events:
        for ev in missing_fx_events:
            log_quality_event(
                conn,
                run_id=run_id,
                entidade="MANUAL_INPUTS",
                chave_entidade=f"{ev['entidade']}:{ev['metrica']}:{ev['periodo']}",
                severidade="ALERTA",
                regra="FX_INDISPONIVEL_CONVERSAO_MANUAL",
                detalhes=ev,
            )

    return counts


def ingest_manual_inputs(
    conn: sqlite3.Connection,
    *,
    manual_inputs_path: Path | str = DEFAULT_MANUAL_INPUTS_PATH,
    tipo_execucao: str = "MANUAL",
) -> dict[str, Any]:
    """Executa o pipeline completo de ``manual_inputs.yaml`` com auditoria em ``ingestao_runs``."""
    path = Path(manual_inputs_path)
    run_id = start_ingestion_run(
        conn,
        fonte="MANUAL_INPUTS",
        tipo_execucao=tipo_execucao,
        parametros={"manual_inputs_path": str(path)},
    )
    try:
        counts = sync_manual_inputs_with_fx(
            conn,
            manual_inputs_path=path,
            run_id=run_id,
            log_missing_fx=True,
        )
        total_ins = (
            counts["inputs_manuais"]
            + counts["vida_util_servidores"]
            + counts["flags_circularidade"]
        )
        total_ign = counts["inputs_manuais_ignorados"]
        finish_ingestion_run(
            conn,
            run_id=run_id,
            status="SUCESSO",
            registros_inseridos=total_ins,
            registros_ignorados=total_ign,
            erro_resumo=None,
        )
        return {
            "run_id": run_id,
            "status": "SUCESSO",
            "registros_inseridos": total_ins,
            "registros_ignorados": total_ign,
            **counts,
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
