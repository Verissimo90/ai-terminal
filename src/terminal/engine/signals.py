"""Motor determinístico dos 5 Sinais Compostos (S1–S5) e Semáforos por Pilar (P1–P6) — Bloco 3B.

Regras inegociáveis:
- 100% Python determinístico sobre SQLite (zero LLM, zero chamadas externas).
- ``FCF_MARGIN`` nunca entra em nenhum cálculo de sinal ou semáforo.
- Trava anti-falso-Verde (``cobertura_ok``): nenhum pilar nem sinal pode sair ``VERDE``/``NORMAL``/``DISPARADO``
  se faltar dado obrigatório — retorna ``INCOMPLETO`` com motivo explícito em ``evidencias_json``/``detalhes_json``.
- S1 exige histórico ``>= 11`` trimestres (``L + 6`` para ``L = 5``).
- S4 usa ``Share_jusante`` via ``GrossProfit_TTM`` (universo constante, excluindo hyperscalers, Estendida e VST).
- S5 (variantes ``E`` e ``S``) tem teto máximo ``ALERTA`` e grava sempre ``n`` e IC 95% em ``evidencias_json``.
- Camada A (preço) nunca alimenta o estado de nenhum pilar P1–P6 (apenas sinais compostos S1–S5 e contexto).
"""

from __future__ import annotations

import calendar
import json
import math
import sqlite3
from datetime import date
from typing import Any, Mapping, Sequence

from terminal.db import DEFAULT_CONFIG_DIR, load_yaml, transaction, utc_now_iso
from terminal.engine.common import (
    BIG4_TICKERS,
    CIBER_TICKERS,
    ENGINE_IN_SAMPLE_CUTOFF,
    F1_CLOUD_TICKERS,
    F2_RPO_TICKERS,
    SEMIS_DIO_TICKERS,
    SW_INCUMBENTES_TICKERS,
    is_in_sample_date,
    normalize_data_ref,
    safe_float,
    safe_median,
    safe_yoy,
)
from terminal.engine.falsifiability import evaluate_and_persist_falsifiability
from terminal.engine.kpis import compute_and_persist_engine_kpis
from terminal.normalize.calendar import parse_quarter_str, quarter_end_date, shift_quarter

CTRL_SP500_EW = "CTRL_SP500_EW"
CTRL_SEMIS_EX_CESTA = "CTRL_SEMIS_EX_CESTA"
METODO_CESTAS = "EW_DIARIO_V1"


def _subtract_months(iso_date: str, months: int) -> str:
    d = date.fromisoformat(iso_date[:10])
    total = (d.year * 12 + (d.month - 1)) - months
    yr = total // 12
    mo = (total % 12) + 1
    last_day = calendar.monthrange(yr, mo)[1]
    return date(yr, mo, min(d.day, last_day)).isoformat()


def _load_baskets_daily_pit(
    conn: sqlite3.Connection,
    data_ref: str,
    *,
    metodo: str = METODO_CESTAS,
) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, float]]]:
    """Carrega ``indice_base100`` e ``retorno_diario`` de ``cestas_indice_diario`` com ``data_pregao <= data_ref``."""
    rows = conn.execute(
        """
        SELECT cesta_codigo, data_pregao, indice_base100, retorno_diario
        FROM cestas_indice_diario
        WHERE metodo = ?
          AND data_pregao <= ?
        ORDER BY cesta_codigo ASC, data_pregao ASC
        """,
        (metodo, data_ref),
    ).fetchall()
    idx_map: dict[str, dict[str, float]] = {}
    ret_map: dict[str, dict[str, float]] = {}
    for r in rows:
        code = str(r["cesta_codigo"]).upper()
        dt = str(r["data_pregao"])[:10]
        iv = safe_float(r["indice_base100"])
        rv = safe_float(r["retorno_diario"])
        if iv is not None and iv > 0:
            idx_map.setdefault(code, {})[dt] = iv
        if rv is not None:
            ret_map.setdefault(code, {})[dt] = rv
    return idx_map, ret_map


def _pair_window_rs(
    idx_map: Mapping[str, Mapping[str, float]],
    num_code: str,
    den_code: str,
    as_of_iso: str,
    months: int,
) -> dict[str, Any] | None:
    """Calcula força relativa alinhada entre duas cestas na janela de ``months`` meses terminando ``<= as_of_iso``."""
    nmap = idx_map.get(num_code, {})
    dmap = idx_map.get(den_code, {})
    common_end = [dt for dt in nmap if dt <= as_of_iso and dt in dmap]
    if not common_end:
        return None
    end_dt = max(common_end)
    cutoff = _subtract_months(end_dt, months)
    common_start = [dt for dt in nmap if dt <= cutoff and dt in dmap]
    if not common_start:
        return None
    t0 = max(common_start)
    v_n0, v_n1 = nmap[t0], nmap[end_dt]
    v_d0, v_d1 = dmap[t0], dmap[end_dt]
    if v_n0 <= 0 or v_d0 <= 0:
        return None
    ret_num = (v_n1 / v_n0) - 1.0
    ret_den = (v_d1 / v_d0) - 1.0
    rs_ratio = (1.0 + ret_num) / (1.0 + ret_den)
    return {
        "data_inicio": t0,
        "data_fim": end_dt,
        "ret_num": round(ret_num, 6),
        "ret_den": round(ret_den, 6),
        "spread": round(ret_num - ret_den, 6),
        "rs_ratio": round(rs_ratio, 6),
    }


def _ppi_yoy_for_quarter(ppi_ctx: Mapping[str, Any], q: str, data_ref: str) -> tuple[str | None, float | None]:
    """Obtém o ``PPI_TRANSFORMADORES_YoY`` mais recente até o fim do trimestre ``q`` (limitado a ``data_ref``)."""
    yoy_map = ppi_ctx.get("yoy_by_month") or {}
    if not yoy_map:
        return None, None
    ano, tri = parse_quarter_str(q)
    q_end_ym = min(quarter_end_date(ano, tri).isoformat(), data_ref)[:7]
    cands = [ym for ym in yoy_map if ym <= q_end_ym]
    if not cands:
        return None, None
    chosen = max(cands)
    return chosen, yoy_map[chosen]


def _pearson_corr(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    n = len(xs)
    if n < 4 or n != len(ys):
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx <= 0 or dy <= 0:
        return None
    return max(-0.999999, min(0.999999, num / (dx * dy)))


def _fisher_ci95(r: float, n: int) -> tuple[float, float]:
    """Intervalo de confiança 95% para correlação de Pearson via transformação z de Fisher."""
    clamped = max(-0.999999, min(0.999999, r))
    z = math.atanh(clamped)
    se = 1.0 / math.sqrt(max(1, n - 3))
    lo = math.tanh(z - 1.96 * se)
    hi = math.tanh(z + 1.96 * se)
    return round(lo, 6), round(hi, 6)


# =============================================================================
# Sinais Compostos S1–S5
# =============================================================================


def _evaluate_s1(
    ref_q: str | None,
    data_ref: str,
    ctx: Mapping[str, Any],
    idx_map: Mapping[str, Mapping[str, float]],
) -> dict[str, Any]:
    """S1 (Exaustão de CAPEX): histórico >= 11 tri (L+6 para L=5), >= 2 famílias convergentes + persistência 2 obs."""
    big4 = ctx["p4"]["big4"]
    issuers = ctx["p4"]["issuers"]
    p3_1 = ctx["p3_1"]

    valid_big4_q = [p for p, rec in big4.items() if rec.get("p4_1") is not None]
    n_hist = len(valid_big4_q)

    if not ref_q or n_hist < 11:
        return {
            "sinal_id": "S1",
            "variante": "",
            "estado": "INCOMPLETO",
            "familias_convergentes": 0,
            "persistencia_obs": 0,
            "cobertura_ok": 0,
            "n_amostra": n_hist,
            "ic_inferior": None,
            "ic_superior": None,
            "evidencias": {
                "nome": "Exaustão de CAPEX",
                "historico_trimestres": n_hist,
                "historico_minimo": 11,
                "motivo": f"Histórico insuficiente para S1: {n_hist} < 11 trimestres (L+6 para L=5).",
                "inputs_faltantes": ["EDGAR Big4 >= 11 trimestres", "receita_nuvem_trimestral"],
            },
        }

    def _eval_obs(q: str, price_as_of: str) -> dict[str, Any]:
        prev_q = shift_quarter(q, -1)

        # Família 1: pressão de caixa/dívida (P4.1 > 1.0 em >= 2/4 OU P4.4 Big4 > 0 e não menor que t-1)
        p41_gt1 = [
            t for t in BIG4_TICKERS if (issuers.get(t, {}).get(q, {}).get("p4_1") or 0.0) > 1.0
        ]
        p41_avail = [t for t in BIG4_TICKERS if issuers.get(t, {}).get(q, {}).get("p4_1") is not None]
        p44_cur = big4.get(q, {}).get("p4_4")
        p44_prv = big4.get(prev_q, {}).get("p4_4")
        fam1_cov = len(p41_avail) == 4 and p44_cur is not None and p44_prv is not None
        fam1_active = bool(
            fam1_cov and (len(p41_gt1) >= 2 or (p44_cur > 0.0 and p44_cur >= p44_prv))
        )

        # Família 2: P4.2 (E_4) caindo em >= 2/3 OU RPO de nuvem desacelerando em >= 3/4
        p42_falling: list[str] = []
        p42_avail: list[str] = []
        for t in F1_CLOUD_TICKERS:
            e_cur = issuers.get(t, {}).get(q, {}).get("p4_2_e4")
            e_prv = issuers.get(t, {}).get(prev_q, {}).get("p4_2_e4")
            if e_cur is not None and e_prv is not None:
                p42_avail.append(t)
                if e_cur < e_prv:
                    p42_falling.append(t)

        rpo_decel = [
            t for t in F2_RPO_TICKERS if p3_1.get(t, {}).get(q, {}).get("desacelerou") is True
        ]
        rpo_avail = [
            t for t in F2_RPO_TICKERS if p3_1.get(t, {}).get(q, {}).get("desacelerou") is not None
        ]
        # Trava anti-falso-OK: P4.2 (Rec_nuvem) é obrigatório para S1 (motivo do requisito L+6=11)
        fam2_p42_cov = len(p42_avail) >= 2
        fam2_rpo_closed = len(rpo_decel) >= 3 or (len(rpo_avail) - len(rpo_decel) >= 2)
        fam2_cov = fam2_p42_cov and fam2_rpo_closed
        fam2_active = bool(fam2_cov and (len(p42_falling) >= 2 or len(rpo_decel) >= 3))

        # Família 3: Camada A em HYPERSCALERS / ESTENDIDA_CREDITO vs CTRL_SP500_EW (3M)
        rs_hyp = _pair_window_rs(idx_map, "HYPERSCALERS", CTRL_SP500_EW, price_as_of, 3)
        rs_ext = _pair_window_rs(idx_map, "ESTENDIDA_CREDITO", CTRL_SP500_EW, price_as_of, 3)
        fam3_cov = rs_hyp is not None and rs_ext is not None
        fam3_active = bool(fam3_cov and (rs_hyp["rs_ratio"] < 1.0 or rs_ext["rs_ratio"] < 1.0))

        n_conv = int(fam1_active) + int(fam2_active) + int(fam3_active)
        cov_ok = 1 if (fam1_cov and fam2_cov and fam3_cov) else 0
        missing_reasons: list[str] = []
        if not fam1_cov:
            missing_reasons.append("P4.1/P4.4 Big4 incompleto")
        if not fam2_p42_cov:
            missing_reasons.append("P4.2 (receita_nuvem_trimestral) ausente em manual_inputs.yaml")
        if not fam2_rpo_closed:
            missing_reasons.append("P3.1 RPO de nuvem com quórum inconclusivo (falta AMZN)")
        if not fam3_cov:
            missing_reasons.append("Camada A 3M de HYPERSCALERS/ESTENDIDA_CREDITO indisponível")

        return {
            "periodo": q,
            "price_as_of": price_as_of,
            "cobertura_ok": cov_ok,
            "familias_convergentes": n_conv,
            "faltantes": missing_reasons,
            "familia_1_caixa_divida": {
                "cobertura_ok": int(fam1_cov),
                "ativa": fam1_active,
                "p4_1_acima_1": p41_gt1,
                "p4_4_big4": p44_cur,
                "p4_4_big4_prev": p44_prv,
            },
            "familia_2_eficiencia_rpo": {
                "cobertura_ok": int(fam2_cov),
                "ativa": fam2_active,
                "p4_2_disponiveis": p42_avail,
                "p4_2_caindo": p42_falling,
                "rpo_disponiveis": rpo_avail,
                "rpo_desacelerando": rpo_decel,
            },
            "familia_3_camada_a": {
                "cobertura_ok": int(fam3_cov),
                "ativa": fam3_active,
                "hyperscalers_vs_rsp_3m": rs_hyp,
                "estendida_vs_rsp_3m": rs_ext,
            },
        }

    obs_t = _eval_obs(ref_q, data_ref)
    obs_t1 = _eval_obs(shift_quarter(ref_q, -1), _subtract_months(data_ref, 3))

    inputs_faltantes: list[str] = []
    if obs_t["familia_2_eficiencia_rpo"]["cobertura_ok"] == 0:
        if len(obs_t["familia_2_eficiencia_rpo"]["p4_2_disponiveis"]) < 2:
            inputs_faltantes.append("receita_nuvem_trimestral")
        if not (
            len(obs_t["familia_2_eficiencia_rpo"]["rpo_desacelerando"]) >= 3
            or (
                len(obs_t["familia_2_eficiencia_rpo"]["rpo_disponiveis"])
                - len(obs_t["familia_2_eficiencia_rpo"]["rpo_desacelerando"])
                >= 2
            )
        ):
            inputs_faltantes.append("rpo_backlog_trimestral (AMZN)")

    if obs_t["cobertura_ok"] == 0:
        return {
            "sinal_id": "S1",
            "variante": "",
            "estado": "INCOMPLETO",
            "familias_convergentes": obs_t["familias_convergentes"],
            "persistencia_obs": 0,
            "cobertura_ok": 0,
            "n_amostra": n_hist,
            "ic_inferior": None,
            "ic_superior": None,
            "evidencias": {
                "nome": "Exaustão de CAPEX",
                "historico_trimestres": n_hist,
                "historico_minimo": 11,
                "motivo": "; ".join(obs_t["faltantes"]),
                "observacao_atual": obs_t,
                "observacao_anterior": obs_t1,
                "inputs_faltantes": inputs_faltantes,
            },
        }

    hit_t = obs_t["familias_convergentes"] >= 2
    hit_t1 = obs_t1["cobertura_ok"] == 1 and obs_t1["familias_convergentes"] >= 2
    persist = (2 if hit_t1 else 1) if hit_t else 0

    if hit_t and obs_t1["cobertura_ok"] == 0:
        estado = "INCOMPLETO"
        cobertura_ok = 0
        motivo = f"Observação atual ativa, mas observação anterior ({obs_t1['periodo']}) incompleta para confirmar persistência."
    elif persist >= 2:
        estado = "DISPARADO"
        cobertura_ok = 1
        motivo = f"S1 DISPARADO: >= 2 famílias convergentes por 2 observações consecutivas ({obs_t1['periodo']}, {ref_q})."
    elif persist == 1:
        estado = "ALERTA"
        cobertura_ok = 1
        motivo = f"S1 ALERTA: {obs_t['familias_convergentes']} famílias convergentes em {ref_q} (1 observação; aguarda persistência)."
    else:
        estado = "NORMAL"
        cobertura_ok = 1
        motivo = f"S1 NORMAL: {obs_t['familias_convergentes']} família(s) ativa(s) em {ref_q} (< 2)."

    return {
        "sinal_id": "S1",
        "variante": "",
        "estado": estado,
        "familias_convergentes": obs_t["familias_convergentes"],
        "persistencia_obs": persist,
        "cobertura_ok": cobertura_ok,
        "n_amostra": n_hist,
        "ic_inferior": None,
        "ic_superior": None,
        "evidencias": {
            "nome": "Exaustão de CAPEX",
            "historico_trimestres": n_hist,
            "historico_minimo": 11,
            "motivo": motivo,
            "observacao_atual": obs_t,
            "observacao_anterior": obs_t1,
            "inputs_faltantes": inputs_faltantes if cobertura_ok == 0 else [],
        },
    }


def _evaluate_s2(
    ref_q: str | None,
    data_ref: str,
    ctx: Mapping[str, Any],
    idx_map: Mapping[str, Mapping[str, float]],
) -> dict[str, Any]:
    """S2 (Monetização emergente): P3.2 aceleração + RPO/receita SW_INCUMBENTES/CIBERSEGURANCA + SW_USAGE_BASED vs RSP."""
    if not ref_q:
        return {
            "sinal_id": "S2",
            "variante": "",
            "estado": "INCOMPLETO",
            "familias_convergentes": 0,
            "persistencia_obs": 0,
            "cobertura_ok": 0,
            "n_amostra": 0,
            "ic_inferior": None,
            "ic_superior": None,
            "evidencias": {"nome": "Monetização emergente", "motivo": "Sem trimestre de referência disponível."},
        }

    p3_2 = ctx["p3_2"]["accel_by_q"]
    p3_4 = ctx["p3_4"]
    p5 = ctx["p5"]

    def _eval_obs(q: str, price_as_of: str) -> dict[str, Any]:
        # Família 1: P3.2 aceleração positiva
        p32_rec = p3_2.get(q)
        fam1_cov = p32_rec is not None and int(p32_rec.get("cobertura_ok", 0)) == 1
        fam1_active = bool(fam1_cov and float(p32_rec["aceleracao_a_t"]) > 0.0)

        # Família 2: RPO/receita em SW_INCUMBENTES (NOW, CRM) e CIBERSEGURANCA (CRWD, PANW)
        inc_deltas: dict[str, float | None] = {}
        inc_yoys: dict[str, float | None] = {}
        for t in SW_INCUMBENTES_TICKERS:
            rec = p3_4.get(t, {}).get(q)
            inc_deltas[t] = rec.get("delta_yoy") if rec else None
            inc_yoys[t] = rec.get("yoy") if rec else None

        cib_deltas: dict[str, float | None] = {}
        cib_yoys: dict[str, float | None] = {}
        for t in CIBER_TICKERS:
            rec = p5.get(t, {}).get(q)
            cib_deltas[t] = rec.get("rpo_delta_yoy") if rec else None
            cib_yoys[t] = rec.get("rpo_yoy") if rec else None

        all_deltas = {**inc_deltas, **cib_deltas}
        all_yoys = {**inc_yoys, **cib_yoys}
        valid_deltas = [v for v in all_deltas.values() if v is not None]
        valid_yoys = [v for v in all_yoys.values() if v is not None]
        fam2_cov = len(valid_deltas) == 4 and len(valid_yoys) == 4
        n_accel = sum(1 for v in valid_deltas if v > 0.0)
        med_yoy = safe_median(valid_yoys)
        fam2_active = bool(fam2_cov and n_accel >= 2 and med_yoy is not None and med_yoy > 0.0)

        # Família 3: Camada A SW_USAGE_BASED vs CTRL_SP500_EW (RSP) em 3M
        rs_usage = _pair_window_rs(idx_map, "SW_USAGE_BASED", CTRL_SP500_EW, price_as_of, 3)
        fam3_cov = rs_usage is not None
        fam3_active = bool(fam3_cov and rs_usage["rs_ratio"] > 1.0)

        n_conv = int(fam1_active) + int(fam2_active) + int(fam3_active)
        cov_ok = 1 if (fam1_cov and fam2_cov and fam3_cov) else 0
        faltantes: list[str] = []
        if not fam1_cov:
            faltantes.append(f"P3.2 incompleto em {q}")
        if not fam2_cov:
            faltantes.append(f"RPO/receita SW_INCUMBENTES/CIBERSEGURANCA incompleto em {q}")
        if not fam3_cov:
            faltantes.append(f"Camada A 3M SW_USAGE_BASED vs RSP indisponível em {price_as_of}")

        return {
            "periodo": q,
            "price_as_of": price_as_of,
            "cobertura_ok": cov_ok,
            "familias_convergentes": n_conv,
            "faltantes": faltantes,
            "familia_1_p3_2": {
                "cobertura_ok": int(fam1_cov),
                "ativa": fam1_active,
                "a_t": p32_rec.get("aceleracao_a_t") if p32_rec else None,
            },
            "familia_2_rpo_receita_sw_ciber": {
                "cobertura_ok": int(fam2_cov),
                "ativa": fam2_active,
                "delta_yoy_por_emissor": all_deltas,
                "yoy_por_emissor": all_yoys,
                "n_acelerando": n_accel,
                "mediana_rpo_yoy": med_yoy,
            },
            "familia_3_camada_a_usage_vs_rsp": {
                "cobertura_ok": int(fam3_cov),
                "ativa": fam3_active,
                "sw_usage_vs_rsp_3m": rs_usage,
            },
        }

    obs_t = _eval_obs(ref_q, data_ref)
    obs_t1 = _eval_obs(shift_quarter(ref_q, -1), _subtract_months(data_ref, 3))

    if obs_t["cobertura_ok"] == 0:
        return {
            "sinal_id": "S2",
            "variante": "",
            "estado": "INCOMPLETO",
            "familias_convergentes": obs_t["familias_convergentes"],
            "persistencia_obs": 0,
            "cobertura_ok": 0,
            "n_amostra": None,
            "ic_inferior": None,
            "ic_superior": None,
            "evidencias": {
                "nome": "Monetização emergente",
                "motivo": "; ".join(obs_t["faltantes"]),
                "observacao_atual": obs_t,
                "observacao_anterior": obs_t1,
                "inputs_faltantes": obs_t["faltantes"],
            },
        }

    hit_t = obs_t["familias_convergentes"] >= 2
    hit_t1 = obs_t1["cobertura_ok"] == 1 and obs_t1["familias_convergentes"] >= 2
    persist = (2 if hit_t1 else 1) if hit_t else 0

    if hit_t and obs_t1["cobertura_ok"] == 0:
        estado = "INCOMPLETO"
        cobertura_ok = 0
        motivo = f"Observação atual ativa, mas {obs_t1['periodo']} sem cobertura para confirmar persistência."
    elif persist >= 2:
        estado = "DISPARADO"
        cobertura_ok = 1
        motivo = f"S2 DISPARADO: >= 2 famílias convergentes por 2 observações consecutivas ({obs_t1['periodo']}, {ref_q})."
    elif persist == 1:
        estado = "ALERTA"
        cobertura_ok = 1
        motivo = f"S2 ALERTA: {obs_t['familias_convergentes']} famílias convergentes em {ref_q} (1 observação)."
    else:
        estado = "NORMAL"
        cobertura_ok = 1
        motivo = f"S2 NORMAL: {obs_t['familias_convergentes']} família(s) ativa(s) em {ref_q} (< 2)."

    return {
        "sinal_id": "S2",
        "variante": "",
        "estado": estado,
        "familias_convergentes": obs_t["familias_convergentes"],
        "persistencia_obs": persist,
        "cobertura_ok": cobertura_ok,
        "n_amostra": None,
        "ic_inferior": None,
        "ic_superior": None,
        "evidencias": {
            "nome": "Monetização emergente",
            "motivo": motivo,
            "observacao_atual": obs_t,
            "observacao_anterior": obs_t1,
            "inputs_faltantes": [] if cobertura_ok == 1 else obs_t1["faltantes"],
        },
    }


def _evaluate_s3(
    ref_q: str | None,
    data_ref: str,
    ctx: Mapping[str, Any],
    idx_map: Mapping[str, Mapping[str, float]],
) -> dict[str, Any]:
    """S3 (Gargalo físico persistente): RS ENERGIA/MEMORIA/REDES vs RSP + DIO_TTM apertado + PPI_TRANSFORMADORES_YoY."""
    if not ref_q:
        return {
            "sinal_id": "S3",
            "variante": "",
            "estado": "INCOMPLETO",
            "familias_convergentes": 0,
            "persistencia_obs": 0,
            "cobertura_ok": 0,
            "n_amostra": 0,
            "ic_inferior": None,
            "ic_superior": None,
            "evidencias": {"nome": "Gargalo físico persistente", "motivo": "Sem trimestre de referência disponível."},
        }

    dio_counts = ctx["p2_4"]["count_by_quarter"]
    ppi_ctx = ctx["ppi"]
    pjm_manual = ctx["bundle"]["manual_by_categoria"].get("PJM_LEILAO", [])
    bottleneck_baskets = ("ENERGIA_ELETRICA", "MEMORIA_PACKAGING", "REDES_OPTICA")

    def _eval_obs(q: str, price_as_of: str) -> dict[str, Any]:
        # Família 1: >= 2/3 cestas físicas superando RSP em 3M
        rs_map: dict[str, Any] = {}
        for b in bottleneck_baskets:
            rs_map[b] = _pair_window_rs(idx_map, b, CTRL_SP500_EW, price_as_of, 3)
        fam1_cov = all(v is not None for v in rs_map.values())
        n_out = sum(1 for v in rs_map.values() if v is not None and v["rs_ratio"] > 1.0)
        fam1_active = bool(fam1_cov and n_out >= 2)

        # Família 2: DIO_TTM apertado (não acumulando: <= 2/4 com DIO YoY crescente, ou >= 2/4 com YoY <= 0)
        dio_rec = dio_counts.get(q)
        fam2_cov = dio_rec is not None and int(dio_rec.get("cobertura_ok", 0)) == 1
        fam2_active = bool(fam2_cov and int(dio_rec["n_crescentes"]) <= 2)

        # Família 3: PPI_TRANSFORMADORES_YoY > 0
        ppi_ym, ppi_yoy = _ppi_yoy_for_quarter(ppi_ctx, q, data_ref)
        fam3_cov = ppi_yoy is not None
        fam3_active = bool(fam3_cov and ppi_yoy > 0.0)

        n_conv = int(fam1_active) + int(fam2_active) + int(fam3_active)
        cov_ok = 1 if (fam1_cov and fam2_cov and fam3_cov) else 0
        faltantes: list[str] = []
        if not fam1_cov:
            faltantes.append(f"Camada A 3M de cestas físicas indisponível em {price_as_of}")
        if not fam2_cov:
            faltantes.append(f"P2.4 DIO_TTM incompleto em {q}")
        if not fam3_cov:
            faltantes.append(f"PPI_TRANSFORMADORES_YoY indisponível em {q}")

        return {
            "periodo": q,
            "price_as_of": price_as_of,
            "cobertura_ok": cov_ok,
            "familias_convergentes": n_conv,
            "faltantes": faltantes,
            "familia_1_camada_a_fisica": {
                "cobertura_ok": int(fam1_cov),
                "ativa": fam1_active,
                "n_superando_rsp_3m": n_out,
                "cestas_3m": rs_map,
            },
            "familia_2_dio_ttm": {
                "cobertura_ok": int(fam2_cov),
                "ativa": fam2_active,
                "n_crescentes": dio_rec.get("n_crescentes") if dio_rec else None,
                "yoy_por_emissor": dio_rec.get("yoy_por_emissor") if dio_rec else None,
            },
            "familia_3_ppi_transformadores": {
                "cobertura_ok": int(fam3_cov),
                "ativa": fam3_active,
                "serie_id": ppi_ctx.get("serie_id"),
                "mes_referencia": ppi_ym,
                "yoy": ppi_yoy,
            },
        }

    obs_t = _eval_obs(ref_q, data_ref)
    obs_t1 = _eval_obs(shift_quarter(ref_q, -1), _subtract_months(data_ref, 3))

    if obs_t["cobertura_ok"] == 0:
        return {
            "sinal_id": "S3",
            "variante": "",
            "estado": "INCOMPLETO",
            "familias_convergentes": obs_t["familias_convergentes"],
            "persistencia_obs": 0,
            "cobertura_ok": 0,
            "n_amostra": None,
            "ic_inferior": None,
            "ic_superior": None,
            "evidencias": {
                "nome": "Gargalo físico persistente",
                "motivo": "; ".join(obs_t["faltantes"]),
                "observacao_atual": obs_t,
                "observacao_anterior": obs_t1,
                "pjm_leiloes_disponiveis": len(pjm_manual),
                "inputs_faltantes": obs_t["faltantes"],
            },
        }

    hit_t = obs_t["familias_convergentes"] >= 2
    hit_t1 = obs_t1["cobertura_ok"] == 1 and obs_t1["familias_convergentes"] >= 2
    persist = (2 if hit_t1 else 1) if hit_t else 0

    if hit_t and obs_t1["cobertura_ok"] == 0:
        estado = "INCOMPLETO"
        cobertura_ok = 0
        motivo = f"Observação atual ativa, mas {obs_t1['periodo']} sem cobertura para confirmar persistência."
    elif persist >= 2:
        estado = "DISPARADO"
        cobertura_ok = 1
        motivo = f"S3 DISPARADO: >= 2 famílias convergentes de gargalo físico por 2 observações ({obs_t1['periodo']}, {ref_q})."
    elif persist == 1:
        estado = "ALERTA"
        cobertura_ok = 1
        motivo = f"S3 ALERTA: {obs_t['familias_convergentes']} famílias convergentes em {ref_q} (1 observação)."
    else:
        estado = "NORMAL"
        cobertura_ok = 1
        motivo = f"S3 NORMAL: {obs_t['familias_convergentes']} família(s) ativa(s) em {ref_q} (< 2)."

    return {
        "sinal_id": "S3",
        "variante": "",
        "estado": estado,
        "familias_convergentes": obs_t["familias_convergentes"],
        "persistencia_obs": persist,
        "cobertura_ok": cobertura_ok,
        "n_amostra": None,
        "ic_inferior": None,
        "ic_superior": None,
        "evidencias": {
            "nome": "Gargalo físico persistente",
            "motivo": motivo,
            "observacao_atual": obs_t,
            "observacao_anterior": obs_t1,
            "pjm_leiloes_disponiveis": len(pjm_manual),
            "inputs_faltantes": [] if cobertura_ok == 1 else obs_t1["faltantes"],
        },
    }


def _evaluate_s4(
    ref_q: str | None,
    data_ref: str,
    ctx: Mapping[str, Any],
    idx_map: Mapping[str, Mapping[str, float]],
) -> dict[str, Any]:
    """S4 (Rotação de captura de valor): CANDIDATO_* via Camada A + Share_jusante (GrossProfit_TTM) + P3.2."""
    if not ref_q:
        return {
            "sinal_id": "S4",
            "variante": "",
            "estado": "INCOMPLETO",
            "familias_convergentes": 0,
            "persistencia_obs": 0,
            "cobertura_ok": 0,
            "n_amostra": 0,
            "ic_inferior": None,
            "ic_superior": None,
            "evidencias": {"nome": "Rotação de captura de valor", "motivo": "Sem trimestre de referência disponível."},
        }

    share_ctx = ctx["share_jusante"]
    p3_2 = ctx["p3_2"]["accel_by_q"]

    def _eval_obs(q: str, price_as_of: str) -> dict[str, Any]:
        # Gatilho Camada A: SW_USAGE_BASED superando COMPUTE_FOUNDRY em 3M e/ou 12M
        rs_3m = _pair_window_rs(idx_map, "SW_USAGE_BASED", "COMPUTE_FOUNDRY", price_as_of, 3)
        rs_12m = _pair_window_rs(idx_map, "SW_USAGE_BASED", "COMPUTE_FOUNDRY", price_as_of, 12)
        cam_a_cov = rs_3m is not None or rs_12m is not None
        out_3m = bool(rs_3m is not None and rs_3m["spread"] > 0.0)
        out_12m = bool(rs_12m is not None and rs_12m["spread"] > 0.0)

        if out_3m and out_12m:
            cand_label: str | None = "CANDIDATO_3M_12M"
        elif out_3m:
            cand_label = "CANDIDATO_3M"
        elif out_12m:
            cand_label = "CANDIDATO_12M"
        else:
            cand_label = None

        # Família fundamental 1: Share_jusante via GrossProfit_TTM subindo (universo constante t vs t-1)
        sh_rec = share_ctx.get(q)
        fam_share_cov = sh_rec is not None and sh_rec.get("delta_share_qoq") is not None
        fam_share_active = bool(fam_share_cov and float(sh_rec["delta_share_qoq"]) > 0.0)

        # Família fundamental 2: aceleração positiva de P3.2
        p32_rec = p3_2.get(q)
        fam_p32_cov = p32_rec is not None and int(p32_rec.get("cobertura_ok", 0)) == 1
        fam_p32_active = bool(fam_p32_cov and float(p32_rec["aceleracao_a_t"]) > 0.0)

        n_fund = int(fam_share_active) + int(fam_p32_active)
        cov_ok = 1 if (cam_a_cov and fam_share_cov and fam_p32_cov) else 0
        faltantes: list[str] = []
        if not cam_a_cov:
            faltantes.append(f"Camada A 3M/12M SW_USAGE_BASED vs COMPUTE_FOUNDRY indisponível em {price_as_of}")
        if not fam_share_cov:
            faltantes.append(f"Share_jusante (GrossProfit_TTM) indisponível em {q}")
        if not fam_p32_cov:
            faltantes.append(f"P3.2 aceleração indisponível em {q}")

        return {
            "periodo": q,
            "price_as_of": price_as_of,
            "cobertura_ok": cov_ok,
            "candidato_label": cand_label,
            "n_familias_fundamentais": n_fund,
            "faltantes": faltantes,
            "camada_a_rotacao": {
                "cobertura_ok": int(cam_a_cov),
                "candidato": cand_label,
                "spread_3m": rs_3m,
                "spread_12m": rs_12m,
            },
            "familia_fundamental_1_share_jusante": {
                "cobertura_ok": int(fam_share_cov),
                "ativa": fam_share_active,
                "metrica_base": "GrossProfit_TTM",
                "share_t_constante": sh_rec.get("share_jusante_constante_t") if sh_rec else None,
                "share_t1_constante": sh_rec.get("share_jusante_constante_t1") if sh_rec else None,
                "delta_share_qoq": sh_rec.get("delta_share_qoq") if sh_rec else None,
                "estrangeiros_ausentes": sh_rec.get("estrangeiros_ausentes") if sh_rec else [],
                "excluidos_fixos": sh_rec.get("excluidos_fixos") if sh_rec else ["VST"],
            },
            "familia_fundamental_2_p3_2": {
                "cobertura_ok": int(fam_p32_cov),
                "ativa": fam_p32_active,
                "a_t": p32_rec.get("aceleracao_a_t") if p32_rec else None,
            },
        }

    obs_t = _eval_obs(ref_q, data_ref)
    obs_t1 = _eval_obs(shift_quarter(ref_q, -1), _subtract_months(data_ref, 3))

    if obs_t["cobertura_ok"] == 0:
        return {
            "sinal_id": "S4",
            "variante": "",
            "estado": "INCOMPLETO",
            "familias_convergentes": obs_t["n_familias_fundamentais"],
            "persistencia_obs": 0,
            "cobertura_ok": 0,
            "n_amostra": None,
            "ic_inferior": None,
            "ic_superior": None,
            "evidencias": {
                "nome": "Rotação de captura de valor",
                "motivo": "; ".join(obs_t["faltantes"]),
                "observacao_atual": obs_t,
                "observacao_anterior": obs_t1,
                "inputs_faltantes": obs_t["faltantes"],
            },
        }

    cand_t = obs_t["candidato_label"]
    n_fund_t = obs_t["n_familias_fundamentais"]
    cand_t1 = obs_t1["candidato_label"] if obs_t1["cobertura_ok"] == 1 else None
    n_fund_t1 = obs_t1["n_familias_fundamentais"] if obs_t1["cobertura_ok"] == 1 else 0

    if cand_t is None:
        estado = "NORMAL"
        familias_conv = n_fund_t
        persist = 0
        motivo = f"S4 NORMAL: Camada A sem superação de SW_USAGE_BASED sobre COMPUTE_FOUNDRY em {data_ref}."
    elif n_fund_t == 0:
        estado = cand_t
        familias_conv = 1
        persist = 2 if cand_t1 is not None else 1
        motivo = f"S4 {cand_t}: preço sinaliza rotação, sem confirmação fundamental (0/2 famílias)."
    elif n_fund_t == 1:
        estado = "ALERTA"
        familias_conv = 2
        persist = 2 if (cand_t1 is not None and n_fund_t1 >= 1) else 1
        motivo = f"S4 ALERTA: {cand_t} + 1/2 família fundamental ativa em {ref_q}."
    else:
        # n_fund_t == 2
        familias_conv = 3
        persist = 2 if (cand_t1 is not None and n_fund_t1 == 2) else 1
        if persist >= 2:
            estado = "DISPARADO"
            motivo = f"S4 DISPARADO: {cand_t} + 2/2 famílias fundamentais (Share_jusante GrossProfit_TTM e P3.2) persistindo por 2 observações."
        else:
            estado = "ALERTA"
            motivo = f"S4 ALERTA: {cand_t} + 2/2 famílias fundamentais em {ref_q} (1 observação; aguarda 2ª para DISPARADO)."

    estrangeiros_aus = obs_t["familia_fundamental_1_share_jusante"].get("estrangeiros_ausentes") or []
    return {
        "sinal_id": "S4",
        "variante": "",
        "estado": estado,
        "familias_convergentes": familias_conv,
        "persistencia_obs": persist,
        "cobertura_ok": 1,
        "n_amostra": obs_t["familia_fundamental_1_share_jusante"].get("share_t_constante") is not None
        and len(share_ctx[ref_q].get("universo_constante_t_t1", []))
        or None,
        "ic_inferior": None,
        "ic_superior": None,
        "evidencias": {
            "nome": "Rotação de captura de valor",
            "motivo": motivo,
            "nota_estrangeiros_share_jusante": (
                f"Emissores estrangeiros ausentes em manual_inputs.yaml (GrossProfit): {', '.join(estrangeiros_aus)}"
                if estrangeiros_aus
                else "Todos os estrangeiros (TSM, ASML, ASX) incluídos."
            ),
            "observacao_atual": obs_t,
            "observacao_anterior": obs_t1,
            "inputs_faltantes": [],
        },
    }


def _evaluate_s5_variant(
    variante: str,
    pair: tuple[str, str],
    descricao: str,
    ret_map: Mapping[str, Mapping[str, float]],
    data_ref: str,
) -> dict[str, Any]:
    """S5 (Desacoplamento tecnológico) — Variante E ou S, janela 1T vs 4T, teto máximo ALERTA, n + IC 95%."""
    c_a, c_b = pair
    ra = ret_map.get(c_a, {})
    rb = ret_map.get(c_b, {})
    common_dates = sorted(dt for dt in ra if dt <= data_ref and dt in rb)

    w_1q = 63
    w_4q = 252
    min_1q = 40
    min_4q = 180

    if len(common_dates) < (min_1q + min_4q):
        return {
            "sinal_id": "S5",
            "variante": variante,
            "estado": "INCOMPLETO",
            "familias_convergentes": 0,
            "persistencia_obs": 0,
            "cobertura_ok": 0,
            "n_amostra": len(common_dates),
            "ic_inferior": None,
            "ic_superior": None,
            "evidencias": {
                "nome": f"Desacoplamento tecnológico (Variante {variante})",
                "descricao": descricao,
                "par_cestas": list(pair),
                "n": len(common_dates),
                "ic_95": [None, None],
                "teto_estado": "ALERTA",
                "motivo": (
                    f"Histórico diário insuficiente para S5-{variante}: {len(common_dates)} pregões comuns "
                    f"(mínimo {min_1q + min_4q} para comparar 1T vs 4T)."
                ),
                "inputs_faltantes": [f"precos_diarios/cestas_indice_diario >= {min_1q + min_4q} pregões"],
            },
        }

    def _window_stats(end_idx: int) -> dict[str, Any] | None:
        if end_idx < (min_1q + min_4q):
            return None
        cur_len = min(w_1q, end_idx - min_4q)
        if cur_len < min_1q:
            return None
        ref_start = max(0, end_idx - cur_len - w_4q)
        ref_dates = common_dates[ref_start : end_idx - cur_len]
        cur_dates = common_dates[end_idx - cur_len : end_idx]
        if len(ref_dates) < min_4q or len(cur_dates) < min_1q:
            return None

        cur_a = [ra[d] for d in cur_dates]
        cur_b = [rb[d] for d in cur_dates]
        ref_a = [ra[d] for d in ref_dates]
        ref_b = [rb[d] for d in ref_dates]

        r_1q = _pearson_corr(cur_a, cur_b)
        r_4q = _pearson_corr(ref_a, ref_b)
        if r_1q is None or r_4q is None:
            return None
        ic_inf, ic_sup = _fisher_ci95(r_1q, len(cur_dates))

        cur_sp = [a - b for a, b in zip(cur_a, cur_b)]
        ref_sp = [a - b for a, b in zip(ref_a, ref_b)]
        mean_1q = sum(cur_sp) / len(cur_sp)
        mean_4q = sum(ref_sp) / len(ref_sp)
        var_4q = sum((v - mean_4q) ** 2 for v in ref_sp) / max(1, len(ref_sp) - 1)
        std_4q = math.sqrt(var_4q) if var_4q > 0 else 0.0
        z_spread = (
            round((mean_1q - mean_4q) / (std_4q / math.sqrt(len(cur_sp))), 6)
            if std_4q > 0
            else 0.0
        )

        fam1_corr_drop = ic_sup < r_4q
        fam2_spread_div = abs(z_spread) >= 1.96
        n_conv = int(fam1_corr_drop) + int(fam2_spread_div)

        return {
            "data_fim": cur_dates[-1],
            "janela_1t": [cur_dates[0], cur_dates[-1]],
            "janela_4t_ref": [ref_dates[0], ref_dates[-1]],
            "n": len(cur_dates),
            "n_referencia": len(ref_dates),
            "corr_1t": round(r_1q, 6),
            "corr_4t_ref": round(r_4q, 6),
            "delta_corr": round(r_1q - r_4q, 6),
            "ic_inferior": ic_inf,
            "ic_superior": ic_sup,
            "ic_95": [ic_inf, ic_sup],
            "mean_spread_1t": round(mean_1q, 6),
            "mean_spread_4t_ref": round(mean_4q, 6),
            "z_spread": z_spread,
            "familia_1_quebra_correlacao": fam1_corr_drop,
            "familia_2_divergencia_spread": fam2_spread_div,
            "familias_convergentes": n_conv,
        }

    st_t = _window_stats(len(common_dates))
    if st_t is None:
        return {
            "sinal_id": "S5",
            "variante": variante,
            "estado": "INCOMPLETO",
            "familias_convergentes": 0,
            "persistencia_obs": 0,
            "cobertura_ok": 0,
            "n_amostra": len(common_dates),
            "ic_inferior": None,
            "ic_superior": None,
            "evidencias": {
                "nome": f"Desacoplamento tecnológico (Variante {variante})",
                "descricao": descricao,
                "par_cestas": list(pair),
                "n": len(common_dates),
                "ic_95": [None, None],
                "teto_estado": "ALERTA",
                "motivo": f"Variância nula ou janela insuficiente para calcular correlação S5-{variante}.",
            },
        }

    # Checkpoint anterior (21 pregões antes ~1 mês) para persistência de 2 observações
    st_t1 = _window_stats(len(common_dates) - 21)
    hit_t = st_t["familias_convergentes"] >= 2
    hit_t1 = st_t1 is not None and st_t1["familias_convergentes"] >= 2
    persist = (2 if hit_t1 else 1) if hit_t else 0

    # Teto máximo absoluto = ALERTA (nunca DISPARADO!)
    if persist >= 2:
        estado = "ALERTA"
        motivo = (
            f"S5-{variante} ALERTA (teto máximo aplicado): quebra estatística de correlação e spread "
            f"(1T vs 4T) persistindo por 2 observações (r_1T={st_t['corr_1t']:.3f}, IC95%={st_t['ic_95']}, "
            f"r_4T={st_t['corr_4t_ref']:.3f}, n={st_t['n']})."
        )
    elif persist == 1:
        estado = "CANDIDATO"
        motivo = (
            f"S5-{variante} CANDIDATO: 2 famílias convergentes na janela atual (1 observação; "
            f"r_1T={st_t['corr_1t']:.3f}, IC95%={st_t['ic_95']}, n={st_t['n']})."
        )
    else:
        estado = "NORMAL"
        motivo = (
            f"S5-{variante} NORMAL: sem desacoplamento convergente "
            f"(r_1T={st_t['corr_1t']:.3f}, IC95%={st_t['ic_95']}, r_4T={st_t['corr_4t_ref']:.3f}, n={st_t['n']})."
        )

    assert estado != "DISPARADO", "Contrato v1.1 proíbe S5 em estado DISPARADO."

    return {
        "sinal_id": "S5",
        "variante": variante,
        "estado": estado,
        "familias_convergentes": st_t["familias_convergentes"],
        "persistencia_obs": persist,
        "cobertura_ok": 1,
        "n_amostra": st_t["n"],
        "ic_inferior": st_t["ic_inferior"],
        "ic_superior": st_t["ic_superior"],
        "evidencias": {
            "nome": f"Desacoplamento tecnológico (Variante {variante})",
            "descricao": descricao,
            "par_cestas": list(pair),
            "teto_estado": "ALERTA",
            "teto_estado_aplicado": persist >= 2,
            "n": st_t["n"],
            "n_referencia": st_t["n_referencia"],
            "ic_95": st_t["ic_95"],
            "ic_inferior": st_t["ic_inferior"],
            "ic_superior": st_t["ic_superior"],
            "observacao_atual": st_t,
            "observacao_anterior": st_t1,
            "motivo": motivo,
            "inputs_faltantes": [],
        },
    }


# =============================================================================
# Semáforos por Pilar (P1 a P6) — Camada A NUNCA alimenta pilar; cobertura_ok estrita
# =============================================================================


DEFAULT_P1_1_MAX_STALENESS_DIAS = 365
DEFAULT_P1_2_MAX_STALENESS_DIAS = 365


def _load_p1_governance_config(conn: sqlite3.Connection | None) -> dict[str, Any]:
    """Lê parâmetros de governança de P1 (staleness e S_ref) de ``cfg_limiares`` com fallback em ``limiares.yaml``."""
    p1_1_spec: dict[str, Any] = {}
    p1_2_spec: dict[str, Any] = {}

    if conn is not None:
        try:
            rows = conn.execute(
                "SELECT chave, valor_json FROM cfg_limiares WHERE chave IN ('kpi.P1.1', 'kpi.P1.2')"
            ).fetchall()
            for r in rows:
                try:
                    parsed = json.loads(str(r["valor_json"]))
                except (TypeError, ValueError, json.JSONDecodeError):
                    parsed = {}
                if isinstance(parsed, dict):
                    if str(r["chave"]) == "kpi.P1.1":
                        p1_1_spec = parsed
                    elif str(r["chave"]) == "kpi.P1.2":
                        p1_2_spec = parsed
        except sqlite3.Error:
            pass

    limiares_path = DEFAULT_CONFIG_DIR / "limiares.yaml"
    if (not p1_1_spec or not p1_2_spec) and limiares_path.exists():
        try:
            yaml_kpis = (load_yaml(limiares_path) or {}).get("kpis", {})
            if not p1_1_spec and isinstance(yaml_kpis.get("P1.1"), dict):
                p1_1_spec = dict(yaml_kpis["P1.1"])
            if not p1_2_spec and isinstance(yaml_kpis.get("P1.2"), dict):
                p1_2_spec = dict(yaml_kpis["P1.2"])
        except Exception:
            pass

    def _int_or_default(val: Any, default: int) -> int:
        try:
            return int(val) if val is not None else default
        except (TypeError, ValueError):
            return default

    return {
        "p1_1_max_staleness_dias": _int_or_default(
            p1_1_spec.get("p1_1_max_staleness_dias"), DEFAULT_P1_1_MAX_STALENESS_DIAS
        ),
        "p1_2_max_staleness_dias": _int_or_default(
            p1_2_spec.get("p1_2_max_staleness_dias"), DEFAULT_P1_2_MAX_STALENESS_DIAS
        ),
        "s_ref_fixado_thesis_log": p1_2_spec.get("s_ref_fixado_thesis_log"),
    }


def _evaluate_pilares(
    ref_q: str | None,
    data_ref: str,
    ctx: Mapping[str, Any],
    fals_condicoes: Mapping[str, Mapping[str, Any]],
    p1_governance: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    manual_by_cat = ctx["bundle"]["manual_by_categoria"]
    pilares: dict[str, dict[str, Any]] = {}

    # --- P1: Fronteira Tecnológica (P1.1, P1.2, P1.3 via p1_benchmarks) ---
    p1_entries = manual_by_cat.get("P1_BENCHMARK", [])
    p1_metrics = {str(e["metrica"]).upper() for e in p1_entries}
    p1_kpis_encontrados = sorted(p1_metrics)
    p1_n_registros = len(p1_entries)
    gov = dict(p1_governance) if p1_governance is not None else _load_p1_governance_config(None)
    p1_1_max_stale = int(gov.get("p1_1_max_staleness_dias", DEFAULT_P1_1_MAX_STALENESS_DIAS))
    p1_2_max_stale = int(gov.get("p1_2_max_staleness_dias", DEFAULT_P1_2_MAX_STALENESS_DIAS))
    s_ref_fixado = gov.get("s_ref_fixado_thesis_log")
    s_ref_ok = bool(s_ref_fixado is not None and str(s_ref_fixado).strip())

    if p1_n_registros < 2 or not ({"P1.1", "P1.2"} <= p1_metrics or len(p1_metrics) >= 2):
        pilares["P1"] = {
            "pilar_id": "P1",
            "estado": "INCOMPLETO",
            "cobertura_ok": 0,
            "detalhes": {
                "nome": "Fronteira Tecnológica (Capacidade & Custo de Inferência)",
                "kpis_obrigatorios": ["P1.1", "P1.2"],
                "kpis_encontrados": p1_kpis_encontrados,
                "n_registros": p1_n_registros,
                "s_ref_fixado_thesis_log": s_ref_fixado,
                "motivo": "Benchmarks P1 (P1.1 METR/Epoch, P1.2 preço de inferência, P1.3 custo agêntico) ausentes em manual_inputs.yaml.",
                "inputs_faltantes": ["p1_benchmarks (P1.1, P1.2, P1.3)"],
            },
        }
    else:
        # Avalia tendência simples quando houver série manual
        by_m: dict[str, list[dict[str, Any]]] = {}
        for e in p1_entries:
            by_m.setdefault(str(e["metrica"]).upper(), []).append(e)
        p11_rows = sorted(by_m.get("P1.1", []), key=lambda r: str(r["periodo"]))
        p12_rows = sorted(by_m.get("P1.2", []), key=lambda r: str(r["periodo"]))
        p11_vals = [float(x["valor"]) for x in p11_rows]
        p12_vals = [float(x["valor"]) for x in p12_rows]
        if len(p11_vals) < 2 or len(p12_vals) < 2:
            pilares["P1"] = {
                "pilar_id": "P1",
                "estado": "INCOMPLETO",
                "cobertura_ok": 0,
                "detalhes": {
                    "nome": "Fronteira Tecnológica (Capacidade & Custo de Inferência)",
                    "kpis_obrigatorios": ["P1.1", "P1.2"],
                    "kpis_encontrados": p1_kpis_encontrados,
                    "n_registros": p1_n_registros,
                    "s_ref_fixado_thesis_log": s_ref_fixado,
                    "motivo": "Menos de 2 observações em P1.1 ou P1.2 para avaliar direção.",
                    "inputs_faltantes": ["p1_benchmarks (>= 2 observações em P1.1 e P1.2)"],
                },
            }
        else:
            h_up = p11_vals[-1] > p11_vals[-2]
            price_down = p12_vals[-1] < p12_vals[-2]
            ref_dt = date.fromisoformat(str(data_ref)[:10])
            p11_pubs = [str(x["data_publicacao"])[:10] for x in p11_rows if x.get("data_publicacao")]
            p12_pubs = [str(x["data_publicacao"])[:10] for x in p12_rows if x.get("data_publicacao")]
            p11_last_pub = max(p11_pubs) if p11_pubs else None
            p12_last_pub = max(p12_pubs) if p12_pubs else None
            p11_age = (ref_dt - date.fromisoformat(p11_last_pub)).days if p11_last_pub else None
            p12_age = (ref_dt - date.fromisoformat(p12_last_pub)).days if p12_last_pub else None

            gov_reasons: list[str] = []
            gov_missing: list[str] = []
            if p11_age is None or p11_age > p1_1_max_stale:
                age_txt = f"{p11_age} dias" if p11_age is not None else "data_publicacao ausente"
                gov_reasons.append(
                    f"P1.1 obsoleto (defasagem {age_txt} > limite {p1_1_max_stale} dias; última publicação {p11_last_pub or 'N/A'})"
                )
                gov_missing.append(f"p1_benchmarks (atualizar P1.1: defasagem {age_txt} > {p1_1_max_stale}d)")
            if p12_age is None or p12_age > p1_2_max_stale:
                age_txt = f"{p12_age} dias" if p12_age is not None else "data_publicacao ausente"
                gov_reasons.append(
                    f"P1.2 obsoleto (defasagem {age_txt} > limite {p1_2_max_stale} dias; última publicação {p12_last_pub or 'N/A'})"
                )
                gov_missing.append(f"p1_benchmarks (atualizar P1.2: defasagem {age_txt} > {p1_2_max_stale}d)")
            if not s_ref_ok:
                gov_reasons.append(
                    "S_ref de P1.2 não fixado (s_ref_fixado_thesis_log=null em config/limiares.yaml / thesis_log.md)"
                )
                gov_missing.append("config/limiares.yaml + thesis_log.md (fixar s_ref_fixado_thesis_log de P1.2)")

            common_p1_det = {
                "nome": "Fronteira Tecnológica (Capacidade & Custo de Inferência)",
                "kpis_obrigatorios": ["P1.1", "P1.2"],
                "kpis_encontrados": p1_kpis_encontrados,
                "n_registros": p1_n_registros,
                "p1_1_subindo": h_up,
                "p1_2_caindo": price_down,
                "p1_1_ultima_publicacao": p11_last_pub,
                "p1_1_defasagem_dias": p11_age,
                "p1_1_max_staleness_dias": p1_1_max_stale,
                "p1_2_ultima_publicacao": p12_last_pub,
                "p1_2_defasagem_dias": p12_age,
                "p1_2_max_staleness_dias": p1_2_max_stale,
                "s_ref_fixado_thesis_log": s_ref_fixado,
            }

            if gov_reasons:
                pilares["P1"] = {
                    "pilar_id": "P1",
                    "estado": "INCOMPLETO",
                    "cobertura_ok": 0,
                    "detalhes": {
                        **common_p1_det,
                        "motivo": f"P1 INCOMPLETO: {'; '.join(gov_reasons)}.",
                        "inputs_faltantes": gov_missing,
                    },
                }
            else:
                estado_p1 = "VERDE" if (h_up and price_down) else ("AMARELO" if (h_up or price_down) else "VERMELHO")
                pilares["P1"] = {
                    "pilar_id": "P1",
                    "estado": estado_p1,
                    "cobertura_ok": 1,
                    "detalhes": {
                        **common_p1_det,
                        "motivo": f"P1 {estado_p1}: horizonte {'em alta' if h_up else 'estagnado'} e preço inferência {'em queda' if price_down else 'sem queda'}.",
                        "inputs_faltantes": [],
                    },
                }

    # --- P2: Infraestrutura & Gargalos (P2.1 Big4, P2.2 TSMC mensal, P2.3 PPI, P2.4 DIO_TTM) ---
    big4_ref = ctx["p4"]["big4"].get(ref_q) if ref_q else None
    dio_ref = ctx["p2_4"]["count_by_quarter"].get(ref_q) if ref_q else None
    ppi_yoy = ctx["ppi"].get("latest_yoy")
    tsmc_yoy_months = sorted(ctx["p2_2"]["yoy_by_month"].keys())

    p2_missing: list[str] = []
    if big4_ref is None or big4_ref.get("p2_1") is None:
        p2_missing.append("EDGAR P2.1 (Big4 CAPEX/Receita)")
    if not tsmc_yoy_months:
        p2_missing.append("tsmc_receita_mensal (P2.2)")
    if ppi_yoy is None:
        p2_missing.append("FRED PPI_TRANSFORMADORES_YoY (P2.3)")
    if dio_ref is None or int(dio_ref.get("cobertura_ok", 0)) != 1:
        p2_missing.append("EDGAR P2.4 (DIO_TTM)")

    if p2_missing:
        pilares["P2"] = {
            "pilar_id": "P2",
            "estado": "INCOMPLETO",
            "cobertura_ok": 0,
            "detalhes": {
                "nome": "Infraestrutura & Gargalos Físicos",
                "p2_1_big4_capex_rev": big4_ref.get("p2_1") if big4_ref else None,
                "p2_1_big4_capex_yoy": big4_ref.get("capex_ttm_yoy") if big4_ref else None,
                "p2_2_tsmc_yoy_ultimo": None,
                "p2_3_ppi_yoy_ultimo": ppi_yoy,
                "p2_3_ppi_mes": ctx["ppi"].get("latest_month"),
                "p2_4_dio_crescentes": dio_ref.get("n_crescentes") if dio_ref else None,
                "f5_estado": fals_condicoes["F5"]["estado"],
                "motivo": f"P2 INCOMPLETO: faltam {', '.join(p2_missing)}.",
                "inputs_faltantes": p2_missing,
            },
        }
    else:
        tsmc_last_yoy = ctx["p2_2"]["yoy_by_month"][tsmc_yoy_months[-1]]
        f5_state = fals_condicoes["F5"]["estado"]
        if f5_state == "ATIVADA":
            estado_p2 = "VERMELHO"
        elif f5_state == "ALERTA" or int(dio_ref["n_crescentes"]) >= 3 or tsmc_last_yoy < 0:
            estado_p2 = "AMARELO"
        else:
            estado_p2 = "VERDE"
        pilares["P2"] = {
            "pilar_id": "P2",
            "estado": estado_p2,
            "cobertura_ok": 1,
            "detalhes": {
                "nome": "Infraestrutura & Gargalos Físicos",
                "p2_1_big4_capex_rev": big4_ref["p2_1"],
                "p2_1_big4_capex_yoy": big4_ref.get("capex_ttm_yoy"),
                "p2_2_tsmc_yoy_ultimo": tsmc_last_yoy,
                "p2_3_ppi_yoy_ultimo": ppi_yoy,
                "p2_4_dio_crescentes": dio_ref["n_crescentes"],
                "f5_estado": f5_state,
                "motivo": f"P2 {estado_p2}: TSMC YoY={tsmc_last_yoy:.2%}, DIO crescentes={dio_ref['n_crescentes']}/4, PPI YoY={ppi_yoy:.2%}.",
                "inputs_faltantes": [],
            },
        }

    # --- P3: Adoção Corporativa (P3.1 RPO nuvem, P3.2 usage-based, P3.4 NOW+CRM; P3.3 não trava) ---
    p31_missing = [
        t for t in F2_RPO_TICKERS if (not ref_q or ctx["p3_1"].get(t, {}).get(ref_q) is None)
    ]
    p32_ref = ctx["p3_2"]["accel_by_q"].get(ref_q) if ref_q else None
    p34_missing = [
        t for t in SW_INCUMBENTES_TICKERS if (not ref_q or ctx["p3_4"].get(t, {}).get(ref_q) is None)
    ]

    p3_missing: list[str] = []
    if p31_missing:
        p3_missing.append(f"rpo_backlog_trimestral ({', '.join(p31_missing)})")
    if p32_ref is None or int(p32_ref.get("cobertura_ok", 0)) != 1:
        p3_missing.append("EDGAR P3.2 (SW_USAGE_BASED)")
    if p34_missing:
        p3_missing.append(f"EDGAR/manual P3.4 ({', '.join(p34_missing)})")

    if p3_missing:
        pilares["P3"] = {
            "pilar_id": "P3",
            "estado": "INCOMPLETO",
            "cobertura_ok": 0,
            "detalhes": {
                "nome": "Adoção Corporativa & Demanda Contratada",
                "p3_1_ausentes": p31_missing,
                "p3_2_a_t": p32_ref.get("aceleracao_a_t") if p32_ref else None,
                "p3_2_g_yoy": p32_ref.get("g_yoy_atual") if p32_ref else None,
                "p3_4_now": ctx["p3_4"].get("NOW", {}).get(ref_q) if ref_q else None,
                "p3_4_crm": ctx["p3_4"].get("CRM", {}).get(ref_q) if ref_q else None,
                "f2_estado": fals_condicoes["F2"]["estado"],
                "f4_estado": fals_condicoes["F4"]["estado"],
                "p3_3_nunca_trava": True,
                "motivo": f"P3 INCOMPLETO: faltam {', '.join(p3_missing)}.",
                "inputs_faltantes": p3_missing,
            },
        }
    else:
        f2_state = fals_condicoes["F2"]["estado"]
        f4_state = fals_condicoes["F4"]["estado"]
        a_t = float(p32_ref["aceleracao_a_t"])
        both_p34_decel = all(
            ctx["p3_4"][t][ref_q].get("desacelerou") is True for t in SW_INCUMBENTES_TICKERS
        )
        if f4_state == "ATIVADA" or f2_state == "ATIVADA":
            estado_p3 = "VERMELHO"
        elif f2_state == "ALERTA" or a_t < 0.0 or both_p34_decel:
            estado_p3 = "AMARELO"
        else:
            estado_p3 = "VERDE"
        pilares["P3"] = {
            "pilar_id": "P3",
            "estado": estado_p3,
            "cobertura_ok": 1,
            "detalhes": {
                "nome": "Adoção Corporativa & Demanda Contratada",
                "p3_2_a_t": a_t,
                "p3_2_g_yoy": p32_ref["g_yoy_atual"],
                "f2_estado": f2_state,
                "f4_estado": f4_state,
                "p3_3_nunca_trava": True,
                "motivo": f"P3 {estado_p3}: P3.2 a(t)={a_t:+.4f}, F2={f2_state}, F4={f4_state}.",
                "inputs_faltantes": [],
            },
        }

    # --- P4: Monetização / Retorno (P4.1, P4.2, P4.4; NUNCA FCF_MARGIN) ---
    p4_missing: list[str] = []
    p41_missing = [
        t for t in BIG4_TICKERS if (not ref_q or ctx["p4"]["issuers"].get(t, {}).get(ref_q, {}).get("p4_1") is None)
    ]
    p42_missing = [
        t for t in F1_CLOUD_TICKERS if (not ref_q or ctx["p4"]["issuers"].get(t, {}).get(ref_q, {}).get("p4_2_e4") is None)
    ]
    p44_big4 = big4_ref.get("p4_4") if big4_ref else None
    if p41_missing:
        p4_missing.append(f"EDGAR P4.1 ({', '.join(p41_missing)})")
    if p42_missing:
        p4_missing.append(f"receita_nuvem_trimestral (P4.2: {', '.join(p42_missing)})")
    if p44_big4 is None:
        p4_missing.append("EDGAR P4.4 Big4")

    if p4_missing:
        pilares["P4"] = {
            "pilar_id": "P4",
            "estado": "INCOMPLETO",
            "cobertura_ok": 0,
            "detalhes": {
                "nome": "Monetização & Retorno sobre Capital",
                "p4_1_big4": big4_ref.get("p4_1") if big4_ref else None,
                "p4_4_big4": p44_big4,
                "p4_2_ausentes": p42_missing,
                "f1_estado": fals_condicoes["F1"]["estado"],
                "f3_estado": fals_condicoes["F3"]["estado"],
                "fcf_margin_usado": False,
                "motivo": f"P4 INCOMPLETO: faltam {', '.join(p4_missing)}.",
                "inputs_faltantes": p4_missing,
            },
        }
    else:
        f1_state = fals_condicoes["F1"]["estado"]
        f3_state = fals_condicoes["F3"]["estado"]
        p41_gt1_cnt = sum(
            1 for t in BIG4_TICKERS if float(ctx["p4"]["issuers"][t][ref_q]["p4_1"]) > 1.0
        )
        if f1_state == "ATIVADA" or f3_state == "ATIVADA":
            estado_p4 = "VERMELHO"
        elif f1_state == "ALERTA" or f3_state == "ALERTA" or p41_gt1_cnt >= 2:
            estado_p4 = "AMARELO"
        else:
            estado_p4 = "VERDE"
        pilares["P4"] = {
            "pilar_id": "P4",
            "estado": estado_p4,
            "cobertura_ok": 1,
            "detalhes": {
                "nome": "Monetização & Retorno sobre Capital",
                "p4_1_big4": big4_ref["p4_1"],
                "p4_1_acima_1_count": p41_gt1_cnt,
                "p4_4_big4": p44_big4,
                "f1_estado": f1_state,
                "f3_estado": f3_state,
                "fcf_margin_usado": False,
                "motivo": f"P4 {estado_p4}: P4.1 Big4={big4_ref['p4_1']:.2f}x, P4.4 Big4={p44_big4:+.2%}, F1={f1_state}, F3={f3_state}.",
                "inputs_faltantes": [],
            },
        }

    # --- P5: Cibersegurança (P5.1 EDGAR RPO/Rev + P5.2 ARR manual; P5.3 não entra em semáforo) ---
    p5_missing: list[str] = []
    p51_snapshot: dict[str, Any] = {}
    for t in CIBER_TICKERS:
        rec = ctx["p5"].get(t, {}).get(ref_q) if ref_q else None
        p51_snapshot[t] = rec
        if rec is None or rec.get("rpo_yoy") is None or rec.get("rev_yoy") is None:
            p5_missing.append(f"EDGAR P5.1 ({t})")
        if rec is None or rec.get("arr_yoy") is None:
            p5_missing.append(f"arr_ciberseguranca (P5.2: {t})")

    if p5_missing:
        pilares["P5"] = {
            "pilar_id": "P5",
            "estado": "INCOMPLETO",
            "cobertura_ok": 0,
            "detalhes": {
                "nome": "Cibersegurança de Plataforma",
                "p5_1_edgar": p51_snapshot,
                "motivo": f"P5 INCOMPLETO: faltam {', '.join(p5_missing)}.",
                "inputs_faltantes": p5_missing,
            },
        }
    else:
        rpo_yoys = [float(p51_snapshot[t]["rpo_yoy"]) for t in CIBER_TICKERS]
        arr_yoys = [float(p51_snapshot[t]["arr_yoy"]) for t in CIBER_TICKERS]
        rpo_deltas = [p51_snapshot[t].get("rpo_delta_yoy") for t in CIBER_TICKERS]
        if any(v < 0 for v in rpo_yoys) or any(v < 0 for v in arr_yoys):
            estado_p5 = "VERMELHO"
        elif all(d is not None and d < 0 for d in rpo_deltas):
            estado_p5 = "AMARELO"
        else:
            estado_p5 = "VERDE"
        pilares["P5"] = {
            "pilar_id": "P5",
            "estado": estado_p5,
            "cobertura_ok": 1,
            "detalhes": {
                "nome": "Cibersegurança de Plataforma",
                "p5_1_edgar": p51_snapshot,
                "motivo": f"P5 {estado_p5}: RPO YoY={rpo_yoys}, ARR YoY={arr_yoys}.",
                "inputs_faltantes": [],
            },
        }

    # --- P6: Robótica (P6.1 IFR anual; P6.2 preço é apenas descritivo; P6.3 Biotech adiada) ---
    ifr_entries = sorted(manual_by_cat.get("IFR_ROBOTICA", []), key=lambda r: str(r["periodo"]))
    if len(ifr_entries) < 2:
        pilares["P6"] = {
            "pilar_id": "P6",
            "estado": "INCOMPLETO",
            "cobertura_ok": 0,
            "detalhes": {
                "nome": "Robótica Industrial (Satélite; Biotech P6.3 adiada)",
                "n_registros_ifr": len(ifr_entries),
                "camada_a_alimenta_pilar": False,
                "motivo": "P6 INCOMPLETO: instalações anuais IFR (p6_ifr_robotica, >= 2 anos) ausentes em manual_inputs.yaml.",
                "inputs_faltantes": ["p6_ifr_robotica (P6.1, >= 2 anos)"],
            },
        }
    else:
        yoy_ifr = safe_yoy(safe_float(ifr_entries[-1]["valor"]), safe_float(ifr_entries[-2]["valor"]))
        if yoy_ifr is None:
            pilares["P6"] = {
                "pilar_id": "P6",
                "estado": "INCOMPLETO",
                "cobertura_ok": 0,
                "detalhes": {
                    "nome": "Robótica Industrial (Satélite; Biotech P6.3 adiada)",
                    "motivo": "P6 INCOMPLETO: valor inválido na série IFR.",
                    "inputs_faltantes": ["p6_ifr_robotica (P6.1)"],
                },
            }
        else:
            estado_p6 = "VERDE" if yoy_ifr > 0.0 else ("AMARELO" if yoy_ifr >= -0.05 else "VERMELHO")
            pilares["P6"] = {
                "pilar_id": "P6",
                "estado": estado_p6,
                "cobertura_ok": 1,
                "detalhes": {
                    "nome": "Robótica Industrial (Satélite; Biotech P6.3 adiada)",
                    "periodo_ultimo": ifr_entries[-1]["periodo"],
                    "ifr_yoy": yoy_ifr,
                    "camada_a_alimenta_pilar": False,
                    "motivo": f"P6 {estado_p6}: instalações anuais IFR YoY = {yoy_ifr:+.2%}.",
                    "inputs_faltantes": [],
                },
            }

    return pilares


def _persist_signals(
    conn: sqlite3.Connection,
    signals_list: Sequence[Mapping[str, Any]],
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
        for item in signals_list:
            sinal_id = str(item["sinal_id"])
            variante = str(item.get("variante") or "")
            cobertura_ok = int(item["cobertura_ok"])
            estado = str(item["estado"]) if cobertura_ok == 1 else "INCOMPLETO"
            if sinal_id == "S5" and estado == "DISPARADO":
                estado = "ALERTA"
            fam_conv = int(item.get("familias_convergentes", 0))
            pers = int(item.get("persistencia_obs", 0))
            n_amostra = item.get("n_amostra")
            ic_inf = safe_float(item.get("ic_inferior"))
            ic_sup = safe_float(item.get("ic_superior"))
            ev_json = json.dumps(item["evidencias"], sort_keys=True, ensure_ascii=False)

            existing = conn.execute(
                """
                SELECT periodo_referencia, estado, familias_convergentes, persistencia_obs, cobertura_ok,
                       n_amostra, ic_inferior, ic_superior, in_sample, evidencias_json
                FROM sinais_compostos_estado
                WHERE sinal_id = ?
                  AND COALESCE(variante, '') = ?
                  AND COALESCE(data_ref, '') = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (sinal_id, variante, data_ref),
            ).fetchone()

            if (
                existing is not None
                and str(existing["periodo_referencia"]) == periodo_referencia
                and str(existing["estado"]) == estado
                and int(existing["familias_convergentes"]) == fam_conv
                and int(existing["persistencia_obs"]) == pers
                and int(existing["cobertura_ok"]) == cobertura_ok
                and existing["n_amostra"] == n_amostra
                and safe_float(existing["ic_inferior"]) == ic_inf
                and safe_float(existing["ic_superior"]) == ic_sup
                and int(existing["in_sample"]) == in_sample
                and str(existing["evidencias_json"]) == ev_json
            ):
                ignored += 1
                continue

            conn.execute(
                """
                INSERT INTO sinais_compostos_estado (
                    sinal_id, variante, periodo_referencia, data_ref, estado,
                    familias_convergentes, observacoes_persistentes, persistencia_obs,
                    cobertura_ok, n_amostra, ic_inferior, ic_superior, in_sample,
                    evidencia_json, evidencias_json, run_id, calculado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sinal_id,
                    variante or None,
                    periodo_referencia,
                    data_ref,
                    estado,
                    fam_conv,
                    pers,
                    pers,
                    cobertura_ok,
                    n_amostra,
                    ic_inf,
                    ic_sup,
                    in_sample,
                    ev_json,
                    ev_json,
                    run_id,
                    now,
                ),
            )
            inserted += 1

    return inserted, ignored


def _persist_pilares(
    conn: sqlite3.Connection,
    pilares: Mapping[str, Mapping[str, Any]],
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
        for pilar_id in ("P1", "P2", "P3", "P4", "P5", "P6"):
            item = pilares[pilar_id]
            cobertura_ok = int(item["cobertura_ok"])
            estado = str(item["estado"]) if cobertura_ok == 1 else "INCOMPLETO"
            det_json = json.dumps(item["detalhes"], sort_keys=True, ensure_ascii=False)

            existing = conn.execute(
                """
                SELECT periodo_referencia, estado, cobertura_ok, in_sample, detalhes_json
                FROM pilares_semaforo
                WHERE pilar_id = ? AND data_ref = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (pilar_id, data_ref),
            ).fetchone()

            if (
                existing is not None
                and str(existing["periodo_referencia"]) == periodo_referencia
                and str(existing["estado"]) == estado
                and int(existing["cobertura_ok"]) == cobertura_ok
                and int(existing["in_sample"]) == in_sample
                and str(existing["detalhes_json"]) == det_json
            ):
                ignored += 1
                continue

            conn.execute(
                """
                INSERT OR REPLACE INTO pilares_semaforo (
                    pilar_id, periodo_referencia, data_ref, estado, cobertura_ok,
                    in_sample, detalhes_json, run_id, calculado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pilar_id,
                    periodo_referencia,
                    data_ref,
                    estado,
                    cobertura_ok,
                    in_sample,
                    det_json,
                    run_id,
                    now,
                ),
            )
            inserted += 1

    return inserted, ignored


def _collect_missing_manual_inputs(
    pilares: Mapping[str, Mapping[str, Any]],
    fals_condicoes: Mapping[str, Mapping[str, Any]],
    sinais_list: Sequence[Mapping[str, Any]],
) -> dict[str, list[str]]:
    """Mapeia cada item INCOMPLETO aos inputs manuais que o destravam."""
    missing_map: dict[str, list[str]] = {}
    for pid, pdata in pilares.items():
        if pdata["estado"] == "INCOMPLETO":
            missing_map[pid] = list(pdata["detalhes"].get("inputs_faltantes", []))
    for fid, fdata in fals_condicoes.items():
        if fdata["estado"] == "INCOMPLETO":
            missing_map[fid] = list(fdata["detalhes"].get("inputs_faltantes", []))
    for sdata in sinais_list:
        if sdata["estado"] == "INCOMPLETO":
            key = f"{sdata['sinal_id']}-{sdata['variante']}" if sdata.get("variante") else str(sdata["sinal_id"])
            missing_map[key] = list(sdata["evidencias"].get("inputs_faltantes", []))
    return missing_map


def evaluate_and_persist_signals_and_pillars(
    conn: sqlite3.Connection,
    *,
    data_ref: str | None = None,
    periodo_referencia: str | None = None,
    kpi_context: Mapping[str, Any] | None = None,
    falsifiability_result: Mapping[str, Any] | None = None,
    in_sample_cutoff: str = ENGINE_IN_SAMPLE_CUTOFF,
    run_id: int | None = None,
) -> dict[str, Any]:
    """Avalia S1–S5 (incluindo S5-E e S5-S) e Semáforos P1–P6, persistindo de forma idempotente."""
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

    if falsifiability_result is None:
        fals_res = evaluate_and_persist_falsifiability(
            conn,
            data_ref=ref_iso,
            periodo_referencia=ref_q,
            kpi_context=ctx,
            in_sample_cutoff=in_sample_cutoff,
            run_id=run_id,
        )
    else:
        fals_res = falsifiability_result

    idx_map, ret_map = _load_baskets_daily_pit(conn, ref_iso)

    s1 = _evaluate_s1(ref_q, ref_iso, ctx, idx_map)
    s2 = _evaluate_s2(ref_q, ref_iso, ctx, idx_map)
    s3 = _evaluate_s3(ref_q, ref_iso, ctx, idx_map)
    s4 = _evaluate_s4(ref_q, ref_iso, ctx, idx_map)
    s5_e = _evaluate_s5_variant(
        "E",
        ("HYPERSCALERS", "SW_USAGE_BASED"),
        "Desacoplamento Econômico (HYPERSCALERS vs SW_USAGE_BASED, 1T vs 4T)",
        ret_map,
        ref_iso,
    )
    s5_s = _evaluate_s5_variant(
        "S",
        ("COMPUTE_FOUNDRY", CTRL_SEMIS_EX_CESTA),
        "Desacoplamento Setorial (COMPUTE_FOUNDRY vs CTRL_SEMIS_EX_CESTA, 1T vs 4T)",
        ret_map,
        ref_iso,
    )
    sinais_list = [s1, s2, s3, s4, s5_e, s5_s]

    p1_gov = _load_p1_governance_config(conn)
    pilares = _evaluate_pilares(ref_q, ref_iso, ctx, fals_res["condicoes"], p1_governance=p1_gov)

    s_ins, s_ign = _persist_signals(
        conn,
        sinais_list,
        periodo_referencia=ref_q,
        data_ref=ref_iso,
        in_sample=in_sample,
        run_id=run_id,
    )
    p_ins, p_ign = _persist_pilares(
        conn,
        pilares,
        periodo_referencia=ref_q,
        data_ref=ref_iso,
        in_sample=in_sample,
        run_id=run_id,
    )

    sinais_dict = {
        (f"{s['sinal_id']}-{s['variante']}" if s.get("variante") else s["sinal_id"]): s
        for s in sinais_list
    }
    missing_inputs = _collect_missing_manual_inputs(pilares, fals_res["condicoes"], sinais_list)

    return {
        "data_ref": ref_iso,
        "periodo_referencia": ref_q,
        "in_sample": in_sample,
        "sinais_inseridos": s_ins,
        "sinais_ignorados": s_ign,
        "pilares_inseridos": p_ins,
        "pilares_ignorados": p_ign,
        "sinais": sinais_dict,
        "pilares": pilares,
        "inputs_manuais_faltantes": missing_inputs,
    }
