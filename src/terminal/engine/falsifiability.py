"""Motor determinístico de Falseabilidade da Tese (F1–F5 e Veredito Agregado, v1.1).

Regras fechadas de ``thesis_log.md``:
- F1: P4.2 (E_L) cai em >= 2/3 (AMZN, MSFT, GOOGL; META = N/A) com CAPEX_TTM YoY > 0 por 3 tri consecutivos
      (ALERTA aos 2; ATIVADA aos 3; INCOMPLETO se faltar Rec_nuvem).
- F2: YoY de RPO de nuvem desacelera em >= 3/4 (MSFT, AMZN, GOOGL, ORCL) e CAPEX_TTM agregado Big4 não cai
      por 3 tri consecutivos (ALERTA aos 2; ATIVADA aos 3; regra de quórum explícita quando AMZN ausente).
- F3: P4.1 > 1.0 em >= 2/4 hyperscalers E P4.4 agregado > 0 e não menor que t-1 por 3 tri consecutivos
      (ALERTA aos 2; ATIVADA aos 3).
- F4: P3.2 a(t) < 0 E desaceleração do YoY de cRPO/RPO de NOW e CRM (ambos) por >= 2 tri numa janela de 4 tri
      (ATIVADA; P3.3 ARR privado é apenas contexto e nunca trava F4).
- F5: Receita mensal TSMC em USD (NTD / DEXTAUS) com YoY < 0 por 3 meses consecutivos E P2.4 (DIO_TTM) com
      YoY crescente em >= 3/4 (NVDA, AMD, MU, AVGO) por 2 tri consecutivos (INCOMPLETO se faltar TSMC mensal,
      reportando explicitamente em detalhes_json o sub-estado do braço DIO_TTM).
- Veredito agregado (TESE_GERAL): FALHOU (>= 2 entre F1, F2, F3), ATRASOU (F4, F5 ou F3 isolada),
  INCOMPLETO (regras sem cobertura impedindo fechamento) ou DE_PE (nenhuma ativada e cobertura mínima atendida).
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Mapping

from terminal.db import transaction, utc_now_iso
from terminal.engine.common import (
    BIG4_TICKERS,
    ENGINE_IN_SAMPLE_CUTOFF,
    F1_CLOUD_TICKERS,
    F2_RPO_TICKERS,
    SEMIS_DIO_TICKERS,
    SW_INCUMBENTES_TICKERS,
    THESIS_VERSION,
    is_in_sample_date,
    normalize_data_ref,
    shift_month,
)
from terminal.engine.kpis import compute_and_persist_engine_kpis
from terminal.normalize.calendar import previous_quarters, shift_quarter


def _evaluate_trailing_streak(
    ref_quarter: str,
    quarter_evaluator: Any,
    *,
    required_for_active: int = 3,
    required_for_alert: int = 2,
    max_lookback: int = 8,
) -> dict[str, Any]:
    """Avalia uma regra de N trimestres consecutivos terminando em ``ref_quarter`` com lógica de 3 valores."""
    history: list[dict[str, Any]] = []
    streak = 0
    blocked_by_incomplete = False
    blocking_reason: str | None = None

    for step in range(max_lookback):
        q = shift_quarter(ref_quarter, -step)
        ev = quarter_evaluator(q)
        history.append({"periodo": q, **ev})
        verdict = ev["veredito"]  # True, False ou None (indeterminado/incompleto)

        if verdict is True:
            streak += 1
            if streak >= required_for_active:
                # Continua apenas enquanto TRUE para reportar contagem exata sem deixar indeterminado passado bloquear
                continue
        elif verdict is False:
            break
        else:
            # Indeterminado: só bloqueia se ainda não atingiu required_for_active
            if streak < required_for_active:
                blocked_by_incomplete = True
                blocking_reason = ev.get("motivo") or f"Dados insuficientes no trimestre {q}."
            break

    if streak >= required_for_active:
        estado = "ATIVADA"
        cobertura_ok = 1
    elif blocked_by_incomplete:
        estado = "INCOMPLETO"
        cobertura_ok = 0
    elif streak >= required_for_alert:
        estado = "ALERTA"
        cobertura_ok = 1
    else:
        estado = "NORMAL"
        cobertura_ok = 1

    return {
        "estado": estado,
        "cobertura_ok": cobertura_ok,
        "trimestres_consecutivos": streak,
        "motivo_bloqueio": blocking_reason,
        "trimestres_avaliados": history,
    }


def _evaluate_f1(ref_quarter: str | None, ctx: Mapping[str, Any]) -> dict[str, Any]:
    if not ref_quarter:
        return {
            "condicao_id": "F1",
            "estado": "INCOMPLETO",
            "cobertura_ok": 0,
            "trimestres_consecutivos": 0,
            "detalhes": {"motivo": "Sem trimestre de referência disponível no recorte PiT."},
        }

    issuers = ctx["p4"]["issuers"]

    def _eval_q(q: str) -> dict[str, Any]:
        prev_q = shift_quarter(q, -1)
        affected: list[str] = []
        not_affected: list[str] = []
        missing: list[str] = []
        per_issuer: dict[str, Any] = {}

        for ticker in F1_CLOUD_TICKERS:
            cur = issuers.get(ticker, {}).get(q)
            prv = issuers.get(ticker, {}).get(prev_q)
            e4_cur = cur.get("p4_2_e4") if cur else None
            e4_prv = prv.get("p4_2_e4") if prv else None
            capex_yoy = cur.get("capex_ttm_yoy") if cur else None

            if e4_cur is None or e4_prv is None or capex_yoy is None:
                missing.append(ticker)
                per_issuer[ticker] = {
                    "disponivel": False,
                    "e4_atual": e4_cur,
                    "e4_anterior": e4_prv,
                    "capex_ttm_yoy": capex_yoy,
                    "motivo": "Rec_nuvem ou CAPEX_TTM(t-4) ausente",
                }
                continue

            caiu = e4_cur < e4_prv
            capex_pos = capex_yoy > 0
            hit = caiu and capex_pos
            if hit:
                affected.append(ticker)
            else:
                not_affected.append(ticker)
            per_issuer[ticker] = {
                "disponivel": True,
                "e4_atual": e4_cur,
                "e4_anterior": e4_prv,
                "e4_caiu": caiu,
                "capex_ttm_yoy": capex_yoy,
                "capex_yoy_positivo": capex_pos,
                "condicao_atendida": hit,
                "is_proxy": ticker in ("MSFT", "GOOGL"),
            }

        if len(affected) >= 2:
            veredito: bool | None = True
            motivo = f"E_4 caiu com CAPEX YoY > 0 em {len(affected)}/3 ({', '.join(affected)})."
        elif len(not_affected) >= 2:
            veredito = False
            motivo = f"Apenas {len(affected)}/3 em deterioração ({len(not_affected)}/3 fora da condição)."
        else:
            veredito = None
            motivo = (
                f"Falta receita_nuvem_trimestral (P4.2 E_4) em manual_inputs.yaml para "
                f"{', '.join(missing)} em {q}."
            )

        return {
            "veredito": veredito,
            "afetados": affected,
            "nao_afetados": not_affected,
            "ausentes": missing,
            "por_emissor": per_issuer,
            "motivo": motivo,
        }

    res = _evaluate_trailing_streak(ref_quarter, _eval_q, required_for_active=3, required_for_alert=2)
    return {
        "condicao_id": "F1",
        "estado": res["estado"],
        "cobertura_ok": res["cobertura_ok"],
        "trimestres_consecutivos": res["trimestres_consecutivos"],
        "detalhes": {
            "regra": "P4.2 (E_4) cai em >= 2/3 (AMZN, MSFT, GOOGL; META = N/A) com CAPEX_TTM YoY > 0 por 3 tri",
            "meta_na_contrato": True,
            "estado": res["estado"],
            "trimestres_consecutivos": res["trimestres_consecutivos"],
            "motivo": res["motivo_bloqueio"] or res["trimestres_avaliados"][0]["motivo"],
            "trimestres_avaliados": res["trimestres_avaliados"],
            "inputs_faltantes": ["receita_nuvem_trimestral"] if res["cobertura_ok"] == 0 else [],
        },
    }


def _evaluate_f2(ref_quarter: str | None, ctx: Mapping[str, Any]) -> dict[str, Any]:
    if not ref_quarter:
        return {
            "condicao_id": "F2",
            "estado": "INCOMPLETO",
            "cobertura_ok": 0,
            "trimestres_consecutivos": 0,
            "detalhes": {"motivo": "Sem trimestre de referência disponível no recorte PiT."},
        }

    p3_1 = ctx["p3_1"]
    big4 = ctx["p4"]["big4"]

    def _eval_q(q: str) -> dict[str, Any]:
        prev_q = shift_quarter(q, -1)
        decel: list[str] = []
        accel_or_flat: list[str] = []
        missing: list[str] = []
        per_issuer: dict[str, Any] = {}

        for ticker in F2_RPO_TICKERS:
            rec = p3_1.get(ticker, {}).get(q)
            if rec is None or rec.get("desacelerou") is None:
                missing.append(ticker)
                per_issuer[ticker] = {"disponivel": False, "motivo": "RPO YoY (t ou t-1) ausente"}
                continue
            if rec["desacelerou"]:
                decel.append(ticker)
            else:
                accel_or_flat.append(ticker)
            per_issuer[ticker] = {
                "disponivel": True,
                "rpo_yoy": rec["rpo_yoy"],
                "rpo_yoy_prev": rec["rpo_yoy_prev"],
                "delta_yoy": rec["delta_yoy"],
                "desacelerou": rec["desacelerou"],
                "origem": rec["origem"],
            }

        # Quórum RPO (>= 3 de 4 desacelerando)
        n_decel = len(decel)
        n_non_decel = len(accel_or_flat)
        n_missing = len(missing)
        if n_decel >= 3:
            rpo_arm: bool | None = True
            rpo_quorum_note = f"Quórum fechado (>= 3/4): {n_decel} desacelerando ({', '.join(decel)})."
        elif n_non_decel >= 2:
            rpo_arm = False
            rpo_quorum_note = (
                f"Quórum fechado (impossível atingir 3/4): {n_non_decel} acelerando/estáveis "
                f"({', '.join(accel_or_flat)}), {n_decel} desacelerando."
            )
        else:
            rpo_arm = None
            rpo_quorum_note = (
                f"Quórum inconclusivo em {q}: {n_decel}/{4 - n_missing} presentes desacelerando "
                f"({', '.join(decel)}); falta o RPO de {', '.join(missing)} para desempatar."
            )

        # Braço CAPEX_TTM agregado Big4 não cai (capex_ttm(q) >= capex_ttm(q-1))
        b4_cur = big4.get(q)
        b4_prv = big4.get(prev_q)
        cap_cur = b4_cur.get("capex_ttm") if b4_cur else None
        cap_prv = b4_prv.get("capex_ttm") if b4_prv else None
        if cap_cur is None or cap_prv is None:
            capex_arm: bool | None = None
            capex_note = f"CAPEX_TTM agregado Big4 indisponível em {q} ou {prev_q}."
        else:
            capex_arm = cap_cur >= cap_prv
            capex_note = (
                f"CAPEX_TTM Big4 {'não caiu' if capex_arm else 'caiu'} "
                f"({cap_prv:,.0f} -> {cap_cur:,.0f})."
            )

        if rpo_arm is False or capex_arm is False:
            veredito: bool | None = False
            motivo = f"{rpo_quorum_note} {capex_note}"
        elif rpo_arm is True and capex_arm is True:
            veredito = True
            motivo = f"{rpo_quorum_note} {capex_note}"
        else:
            veredito = None
            motivo = rpo_quorum_note if rpo_arm is None else capex_note

        return {
            "veredito": veredito,
            "rpo_arm": rpo_arm,
            "capex_arm": capex_arm,
            "desacelerando": decel,
            "acelerando_ou_estavel": accel_or_flat,
            "ausentes": missing,
            "por_emissor": per_issuer,
            "capex_big4_atual": cap_cur,
            "capex_big4_anterior": cap_prv,
            "motivo": motivo,
        }

    res = _evaluate_trailing_streak(ref_quarter, _eval_q, required_for_active=3, required_for_alert=2)
    missing_tickers = sorted(
        {t for qev in res["trimestres_avaliados"] for t in qev.get("ausentes", [])}
    )
    return {
        "condicao_id": "F2",
        "estado": res["estado"],
        "cobertura_ok": res["cobertura_ok"],
        "trimestres_consecutivos": res["trimestres_consecutivos"],
        "detalhes": {
            "regra": "YoY do RPO de nuvem desacelera em >= 3/4 (MSFT, AMZN, GOOGL, ORCL) e CAPEX_TTM Big4 não cai por 3 tri",
            "estado": res["estado"],
            "trimestres_consecutivos": res["trimestres_consecutivos"],
            "emissores_rpo_ausentes": missing_tickers,
            "motivo": res["motivo_bloqueio"] or res["trimestres_avaliados"][0]["motivo"],
            "trimestres_avaliados": res["trimestres_avaliados"],
            "inputs_faltantes": (
                [f"rpo_backlog_trimestral ({', '.join(missing_tickers)})"]
                if (res["cobertura_ok"] == 0 and missing_tickers)
                else []
            ),
        },
    }


def _evaluate_f3(ref_quarter: str | None, ctx: Mapping[str, Any]) -> dict[str, Any]:
    if not ref_quarter:
        return {
            "condicao_id": "F3",
            "estado": "INCOMPLETO",
            "cobertura_ok": 0,
            "trimestres_consecutivos": 0,
            "detalhes": {"motivo": "Sem trimestre de referência disponível no recorte PiT."},
        }

    issuers = ctx["p4"]["issuers"]
    big4 = ctx["p4"]["big4"]

    def _eval_q(q: str) -> dict[str, Any]:
        prev_q = shift_quarter(q, -1)
        acima_1: list[str] = []
        abaixo_ou_igual: list[str] = []
        missing_p41: list[str] = []
        p41_map: dict[str, float | None] = {}

        for ticker in BIG4_TICKERS:
            val = issuers.get(ticker, {}).get(q, {}).get("p4_1")
            p41_map[ticker] = val
            if val is None:
                missing_p41.append(ticker)
            elif val > 1.0:
                acima_1.append(ticker)
            else:
                abaixo_ou_igual.append(ticker)

        if len(acima_1) >= 2:
            p41_arm: bool | None = True
        elif len(abaixo_ou_igual) >= 3:
            p41_arm = False
        else:
            p41_arm = None

        p44_cur = big4.get(q, {}).get("p4_4")
        p44_prv = big4.get(prev_q, {}).get("p4_4")
        if p44_cur is None or p44_prv is None:
            p44_arm: bool | None = None
        else:
            p44_arm = (p44_cur > 0.0) and (p44_cur >= p44_prv)

        if p41_arm is False or p44_arm is False:
            veredito: bool | None = False
            motivo = (
                f"Em {q}: P4.1 > 1.0 em {len(acima_1)}/4 ({', '.join(acima_1) or 'nenhum'}); "
                f"P4.4 Big4 = {p44_cur} (anterior {p44_prv})."
            )
        elif p41_arm is True and p44_arm is True:
            veredito = True
            motivo = (
                f"Em {q}: P4.1 > 1.0 em {len(acima_1)}/4 ({', '.join(acima_1)}) e "
                f"P4.4 Big4 = {p44_cur:.4f} > 0 e >= {p44_prv:.4f}."
            )
        else:
            veredito = None
            motivo = f"Dados de P4.1 ou P4.4 Big4 incompletos em {q} (ausentes P4.1: {missing_p41})."

        return {
            "veredito": veredito,
            "p4_1_arm": p41_arm,
            "p4_4_arm": p44_arm,
            "p4_1_acima_1": acima_1,
            "p4_1_por_emissor": p41_map,
            "p4_4_big4_atual": p44_cur,
            "p4_4_big4_anterior": p44_prv,
            "ausentes_p4_1": missing_p41,
            "motivo": motivo,
        }

    res = _evaluate_trailing_streak(ref_quarter, _eval_q, required_for_active=3, required_for_alert=2)
    return {
        "condicao_id": "F3",
        "estado": res["estado"],
        "cobertura_ok": res["cobertura_ok"],
        "trimestres_consecutivos": res["trimestres_consecutivos"],
        "detalhes": {
            "regra": "P4.1 > 1.0 em >= 2/4 hyperscalers E P4.4 Big4 > 0 e >= t-1 por 3 tri consecutivos",
            "estado": res["estado"],
            "trimestres_consecutivos": res["trimestres_consecutivos"],
            "motivo": res["motivo_bloqueio"] or res["trimestres_avaliados"][0]["motivo"],
            "trimestres_avaliados": res["trimestres_avaliados"],
            "inputs_faltantes": [] if res["cobertura_ok"] == 1 else ["fatos_edgar Big4 (CAPEX/CFO/Divida)"],
        },
    }


def _evaluate_f4(ref_quarter: str | None, ctx: Mapping[str, Any]) -> dict[str, Any]:
    if not ref_quarter:
        return {
            "condicao_id": "F4",
            "estado": "INCOMPLETO",
            "cobertura_ok": 0,
            "trimestres_consecutivos": 0,
            "detalhes": {"motivo": "Sem trimestre de referência disponível no recorte PiT."},
        }

    p3_2_accel = ctx["p3_2"]["accel_by_q"]
    p3_4 = ctx["p3_4"]
    arr_privado_ctx = ctx["bundle"]["manual_by_categoria"].get("ARR_PRIVADO", [])

    window = previous_quarters(ref_quarter, count=4)
    hits = 0
    indet = 0
    details_window: list[dict[str, Any]] = []

    for q in window:
        p32_rec = p3_2_accel.get(q)
        if p32_rec is None or int(p32_rec.get("cobertura_ok", 0)) != 1:
            arm_p32: bool | None = None
            a_t = p32_rec.get("aceleracao_a_t") if p32_rec else None
        else:
            a_t = float(p32_rec["aceleracao_a_t"])
            arm_p32 = a_t < 0.0

        p34_states: dict[str, Any] = {}
        decel_flags: list[bool | None] = []
        for ticker in SW_INCUMBENTES_TICKERS:
            rec = p3_4.get(ticker, {}).get(q)
            if rec is None or rec.get("desacelerou") is None:
                p34_states[ticker] = {"disponivel": False}
                decel_flags.append(None)
            else:
                p34_states[ticker] = {
                    "disponivel": True,
                    "metrica": rec["metrica_usada"],
                    "yoy": rec["yoy"],
                    "delta_yoy": rec["delta_yoy"],
                    "desacelerou": rec["desacelerou"],
                }
                decel_flags.append(bool(rec["desacelerou"]))

        if any(flag is False for flag in decel_flags):
            arm_p34: bool | None = False
        elif all(flag is True for flag in decel_flags):
            arm_p34 = True
        else:
            arm_p34 = None

        if arm_p32 is False or arm_p34 is False:
            q_verdict: bool | None = False
        elif arm_p32 is True and arm_p34 is True:
            q_verdict = True
            hits += 1
        else:
            q_verdict = None
            indet += 1

        details_window.append(
            {
                "periodo": q,
                "veredito": q_verdict,
                "p3_2_a_t": a_t,
                "p3_2_negativo": arm_p32,
                "p3_4_ambos_desacelerando": arm_p34,
                "p3_4_por_emissor": p34_states,
            }
        )

    if hits >= 2:
        estado = "ATIVADA"
        cobertura_ok = 1
        motivo = f"F4 ativada: {hits}/4 trimestres na janela [{window[0]}..{window[-1]}] com P3.2 a(t) < 0 e NOW+CRM desacelerando."
    elif hits + indet < 2:
        estado = "NORMAL"
        cobertura_ok = 1
        motivo = f"F4 normal: apenas {hits}/4 trimestres na janela [{window[0]}..{window[-1]}] satisfazem ambos os braços."
    else:
        estado = "INCOMPLETO"
        cobertura_ok = 0
        motivo = f"F4 incompleta: {hits} acertos e {indet} trimestres sem cobertura completa na janela de 4 trimestres."

    return {
        "condicao_id": "F4",
        "estado": estado,
        "cobertura_ok": cobertura_ok,
        "trimestres_consecutivos": hits,
        "detalhes": {
            "regra": "P3.2 a(t) < 0 E desaceleração YoY de cRPO/RPO de NOW e CRM (ambos) em >= 2 de 4 trimestres",
            "estado": estado,
            "trimestres_ativos_na_janela": hits,
            "janela_4_trimestres": window,
            "trimestres_avaliados": details_window,
            "p3_3_nunca_trava_f4": True,
            "contexto_p3_3_arr_privado": {
                "n_declaracoes": len(arr_privado_ctx),
                "observacao": "Apenas contexto informativo (Classe C); nunca trava F4.",
            },
            "motivo": motivo,
            "inputs_faltantes": [] if cobertura_ok == 1 else ["EDGAR P3.2/P3.4"],
        },
    }


def _evaluate_f5(ref_quarter: str | None, ctx: Mapping[str, Any]) -> dict[str, Any]:
    # 1. Braço B: P2.4 (DIO_TTM) crescente em >= 3/4 (NVDA, AMD, MU, AVGO) por 2 trimestres consecutivos
    dio_yoy = ctx["p2_4"]["yoy"]
    if not ref_quarter:
        dio_sub = {
            "estado_braco": "INCOMPLETO",
            "cobertura_ok": 0,
            "ativo": False,
            "trimestres_consecutivos": 0,
            "motivo": "Sem trimestre de referência disponível.",
            "trimestres_avaliados": [],
        }
    else:
        def _eval_dio_q(q: str) -> dict[str, Any]:
            cresc: list[str] = []
            nao_cresc: list[str] = []
            ausentes: list[str] = []
            yoy_map: dict[str, float | None] = {}
            for ticker in SEMIS_DIO_TICKERS:
                y = dio_yoy.get(ticker, {}).get(q)
                yoy_map[ticker] = y
                if y is None:
                    ausentes.append(ticker)
                elif y > 0:
                    cresc.append(ticker)
                else:
                    nao_cresc.append(ticker)

            if len(cresc) >= 3:
                veredito: bool | None = True
                motivo = f"DIO_TTM YoY crescente em {len(cresc)}/4 ({', '.join(cresc)})."
            elif len(nao_cresc) >= 2:
                veredito = False
                motivo = f"DIO_TTM YoY crescente em apenas {len(cresc)}/4 ({', '.join(cresc) or 'nenhum'})."
            else:
                veredito = None
                motivo = f"DIO_TTM YoY ausente para {', '.join(ausentes)} em {q}."

            return {
                "veredito": veredito,
                "crescentes": cresc,
                "nao_crescentes": nao_cresc,
                "ausentes": ausentes,
                "yoy_por_emissor": yoy_map,
                "motivo": motivo,
            }

        dio_streak = _evaluate_trailing_streak(ref_quarter, _eval_dio_q, required_for_active=2, required_for_alert=1)
        dio_sub = {
            "estado_braco": (
                "ATIVO"
                if dio_streak["estado"] == "ATIVADA"
                else ("PARCIAL_1TRI" if dio_streak["estado"] == "ALERTA" else dio_streak["estado"])
            ),
            "cobertura_ok": dio_streak["cobertura_ok"],
            "ativo": dio_streak["estado"] == "ATIVADA",
            "trimestres_consecutivos": dio_streak["trimestres_consecutivos"],
            "motivo": dio_streak["motivo_bloqueio"] or dio_streak["trimestres_avaliados"][0]["motivo"],
            "trimestres_avaliados": dio_streak["trimestres_avaliados"],
        }

    # 2. Braço A: Receita mensal TSMC em USD (NTD / DEXTAUS) com YoY < 0 por 3 meses consecutivos
    tsmc_yoy_map = ctx["p2_2"]["yoy_by_month"]
    sorted_yoy_months = sorted(tsmc_yoy_map.keys())

    if len(sorted_yoy_months) < 3:
        tsmc_sub = {
            "estado_braco": "SEM_DADO",
            "cobertura_ok": 0,
            "ativo": False,
            "meses_consecutivos_negativos": 0,
            "motivo": (
                "Receita mensal TSMC ausente em manual_inputs.yaml."
                if len(ctx["p2_2"]["sorted_months"]) == 0
                else f"Histórico insuficiente de YoY mensal TSMC ({len(sorted_yoy_months)} meses; requer >= 3 meses consecutivos)."
            ),
            "ultimos_meses": [],
        }
    else:
        last_m = sorted_yoy_months[-1]
        expected_3 = [shift_month(last_m, -2), shift_month(last_m, -1), last_m]
        if not all(m in tsmc_yoy_map for m in expected_3):
            tsmc_sub = {
                "estado_braco": "INCOMPLETO",
                "cobertura_ok": 0,
                "ativo": False,
                "meses_consecutivos_negativos": 0,
                "motivo": f"Lacuna mensal na série TSMC USD nos últimos 3 meses ({expected_3}).",
                "ultimos_meses": [
                    {"mes": m, "yoy": tsmc_yoy_map.get(m)} for m in expected_3
                ],
            }
        else:
            neg_streak = 0
            for m in reversed(sorted_yoy_months):
                if tsmc_yoy_map[m] < 0:
                    neg_streak += 1
                    # Confere continuidade mensal
                    prev_m = shift_month(m, -1)
                    if prev_m not in tsmc_yoy_map:
                        break
                else:
                    break
            tsmc_ativo = all(tsmc_yoy_map[m] < 0 for m in expected_3)
            tsmc_sub = {
                "estado_braco": "ATIVO" if tsmc_ativo else ("PARCIAL" if neg_streak > 0 else "INATIVO"),
                "cobertura_ok": 1,
                "ativo": tsmc_ativo,
                "meses_consecutivos_negativos": neg_streak,
                "ultimos_meses": [{"mes": m, "yoy": tsmc_yoy_map[m]} for m in expected_3],
                "motivo": (
                    f"Receita mensal TSMC USD com YoY < 0 nos últimos 3 meses ({expected_3})."
                    if tsmc_ativo
                    else f"Receita mensal TSMC USD sem 3 meses consecutivos negativos ({neg_streak} mês(es) < 0)."
                ),
            }

    # 3. Combinação estrita (anti-falso-OK): falta de TSMC ou DIO => INCOMPLETO com sub-estado explícito
    inputs_faltantes: list[str] = []
    if tsmc_sub["cobertura_ok"] == 0:
        inputs_faltantes.append("tsmc_receita_mensal")
    if dio_sub["cobertura_ok"] == 0:
        inputs_faltantes.append("EDGAR P2.4 (DIO_TTM)")

    if tsmc_sub["cobertura_ok"] == 0 or dio_sub["cobertura_ok"] == 0:
        estado = "INCOMPLETO"
        cobertura_ok = 0
        motivo = (
            f"{tsmc_sub['motivo']} Sub-estado braço DIO_TTM: {dio_sub['estado_braco']} "
            f"({dio_sub['trimestres_consecutivos']} tri consecutivos; {dio_sub['motivo']})."
        )
    elif tsmc_sub["ativo"] and dio_sub["ativo"]:
        estado = "ATIVADA"
        cobertura_ok = 1
        motivo = "Ambos os braços ativos: TSMC mensal USD YoY < 0 (3 meses) e DIO_TTM crescente >= 3/4 (2 tri)."
    elif (tsmc_sub["ativo"] and dio_sub["trimestres_consecutivos"] >= 1) or (
        dio_sub["ativo"] and tsmc_sub["meses_consecutivos_negativos"] >= 1
    ):
        estado = "ALERTA"
        cobertura_ok = 1
        motivo = "Um braço de F5 ativo e o segundo em deterioração parcial."
    else:
        estado = "NORMAL"
        cobertura_ok = 1
        motivo = "F5 normal com ambos os braços cobertos."

    return {
        "condicao_id": "F5",
        "estado": estado,
        "cobertura_ok": cobertura_ok,
        "trimestres_consecutivos": int(dio_sub["trimestres_consecutivos"]),
        "detalhes": {
            "regra": "TSMC mensal USD YoY < 0 (3 meses) E P2.4 DIO_TTM YoY > 0 em >= 3/4 (2 trimestres)",
            "estado": estado,
            "braco_tsmc_mensal": tsmc_sub,
            "braco_dio_ttm": dio_sub,
            "motivo": motivo,
            "inputs_faltantes": inputs_faltantes,
        },
    }


def _evaluate_veredito_geral(condicoes: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Calcula veredito agregado: FALHOU, ATRASOU, INCOMPLETO ou DE_PE."""
    centrais = ("F1", "F2", "F3")
    todas = ("F1", "F2", "F3", "F4", "F5")

    ativadas_centrais = [f for f in centrais if condicoes[f]["estado"] == "ATIVADA"]
    incompletas_centrais = [f for f in centrais if condicoes[f]["estado"] == "INCOMPLETO"]
    incompletas_todas = [f for f in todas if condicoes[f]["estado"] == "INCOMPLETO"]
    ativadas_atraso = [f for f in ("F3", "F4", "F5") if condicoes[f]["estado"] == "ATIVADA"]
    alertas = [f for f in todas if condicoes[f]["estado"] == "ALERTA"]

    if len(ativadas_centrais) >= 2:
        estado = "FALHOU"
        cobertura_ok = 1
        motivo = f"Tese FALHOU: >= 2 condições centrais ativadas ({', '.join(ativadas_centrais)})."
    elif incompletas_centrais:
        estado = "INCOMPLETO"
        cobertura_ok = 0
        extra = f" (condições já ativadas: {', '.join(ativadas_atraso)})" if ativadas_atraso else ""
        motivo = (
            f"Veredito INCOMPLETO: regras centrais sem cobertura ({', '.join(incompletas_centrais)}) "
            f"impedem fechamento definitivo{extra}."
        )
    elif ativadas_atraso:
        estado = "ATRASOU"
        cobertura_ok = 1
        motivo = f"Tese ATRASOU: condição de atraso ativada ({', '.join(ativadas_atraso)})."
    elif incompletas_todas:
        estado = "INCOMPLETO"
        cobertura_ok = 0
        motivo = (
            f"Veredito INCOMPLETO: regras periféricas sem cobertura ({', '.join(incompletas_todas)}) "
            "impedem confirmar DE_PE."
        )
    else:
        estado = "DE_PE"
        cobertura_ok = 1
        motivo = "Tese DE_PE: nenhuma condição F1–F5 ativada com cobertura mínima integralmente atendida."

    inputs_faltantes = sorted(
        {
            inp
            for f in todas
            for inp in condicoes[f]["detalhes"].get("inputs_faltantes", [])
        }
    )

    return {
        "condicao_id": "TESE_GERAL",
        "estado": estado,
        "cobertura_ok": cobertura_ok,
        "trimestres_consecutivos": None,
        "detalhes": {
            "veredito": estado,
            "resumo_condicoes": {f: condicoes[f]["estado"] for f in todas},
            "ativadas_centrais": ativadas_centrais,
            "ativadas_atraso": ativadas_atraso,
            "alertas": alertas,
            "incompletas_centrais": incompletas_centrais,
            "incompletas_todas": incompletas_todas,
            "motivo": motivo,
            "inputs_faltantes": inputs_faltantes,
        },
    }


def _persist_falsifiability_rows(
    conn: sqlite3.Connection,
    rows: list[dict[str, Any]],
    *,
    periodo_referencia: str,
    data_ref: str,
    in_sample: int,
    run_id: int | None,
) -> tuple[int, int]:
    now = utc_now_iso()
    inserted = 0
    ignored = 0

    with transaction(conn):
        for item in rows:
            cond_id = str(item["condicao_id"])
            estado = str(item["estado"])
            cobertura_ok = int(item["cobertura_ok"])
            if cobertura_ok == 0:
                estado = "INCOMPLETO"
            trim_cons = item.get("trimestres_consecutivos")
            detalhes_json = json.dumps(item["detalhes"], sort_keys=True, ensure_ascii=False)

            existing = conn.execute(
                """
                SELECT periodo_referencia, estado, trimestres_consecutivos, cobertura_ok, in_sample, detalhes_json
                FROM falseabilidade_estado
                WHERE condicao_id = ?
                  AND COALESCE(data_ref, '') = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (cond_id, data_ref),
            ).fetchone()

            if (
                existing is not None
                and str(existing["periodo_referencia"]) == periodo_referencia
                and str(existing["estado"]) == estado
                and existing["trimestres_consecutivos"] == trim_cons
                and int(existing["cobertura_ok"]) == cobertura_ok
                and int(existing["in_sample"]) == in_sample
                and str(existing["detalhes_json"]) == detalhes_json
            ):
                ignored += 1
                continue

            conn.execute(
                """
                INSERT INTO falseabilidade_estado (
                    condicao_id, periodo_referencia, data_ref, estado, trimestres_consecutivos,
                    cobertura_ok, in_sample, evidencia_json, detalhes_json, versao_tese,
                    run_id, calculado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cond_id,
                    periodo_referencia,
                    data_ref,
                    estado,
                    trim_cons,
                    cobertura_ok,
                    in_sample,
                    detalhes_json,
                    detalhes_json,
                    THESIS_VERSION,
                    run_id,
                    now,
                ),
            )
            inserted += 1

    return inserted, ignored


def evaluate_and_persist_falsifiability(
    conn: sqlite3.Connection,
    *,
    data_ref: str | None = None,
    periodo_referencia: str | None = None,
    kpi_context: Mapping[str, Any] | None = None,
    in_sample_cutoff: str = ENGINE_IN_SAMPLE_CUTOFF,
    run_id: int | None = None,
) -> dict[str, Any]:
    """Avalia F1–F5 + veredito agregado (TESE_GERAL) e persiste em ``falseabilidade_estado``."""
    ref_iso = normalize_data_ref(data_ref)
    in_sample = is_in_sample_date(ref_iso, cutoff=in_sample_cutoff)

    if kpi_context is None:
        kpi_res = compute_and_persist_engine_kpis(
            conn,
            data_ref=ref_iso,
            periodo_referencia=periodo_referencia,
            in_sample_cutoff=in_sample_cutoff,
            run_id=run_id,
        )
        ctx = kpi_res["context"]
    else:
        ctx = kpi_context

    ref_q = periodo_referencia or ctx.get("periodo_referencia") or f"{ref_iso[:4]}Q4"

    f1 = _evaluate_f1(ref_q, ctx)
    f2 = _evaluate_f2(ref_q, ctx)
    f3 = _evaluate_f3(ref_q, ctx)
    f4 = _evaluate_f4(ref_q, ctx)
    f5 = _evaluate_f5(ref_q, ctx)
    condicoes = {"F1": f1, "F2": f2, "F3": f3, "F4": f4, "F5": f5}
    veredito = _evaluate_veredito_geral(condicoes)

    inserted, ignored = _persist_falsifiability_rows(
        conn,
        [f1, f2, f3, f4, f5, veredito],
        periodo_referencia=ref_q,
        data_ref=ref_iso,
        in_sample=in_sample,
        run_id=run_id,
    )

    return {
        "data_ref": ref_iso,
        "periodo_referencia": ref_q,
        "in_sample": in_sample,
        "registros_inseridos": inserted,
        "registros_ignorados": ignored,
        "condicoes": condicoes,
        "veredito": veredito,
    }
