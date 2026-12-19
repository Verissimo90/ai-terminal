"""Geração determinística dos 4 payloads pré-computados em ``quant_viz_payload`` (§2.4 SPEC_QUANT.md).

Payloads (cada um ``<= 262.144`` bytes):
- ``V1_REGIME_TETO``: cartão de regime, ``regime_since``, candidato pendente, teto final + 4 componentes,
  justificativa, sinais ``S1–S5`` informativos do MVP 2, condição de invalidação, kill-switch,
  ``reliability_status``, aviso fixo "custos não modelados" e série dos últimos 252 pregões.
- ``V2_MATRIZ_CESTAS``: matriz das 12 cestas (M1–M4) + cards de dispersão e correlação central (Pearson/Spearman).
- ``V3_ATRIBUICAO``: barras empilhadas de ``R²`` incremental (``F1..F4 + RESID``, 126d) + tabela VIF antes/depois e ``cond``.
- ``V4_VALIDACAO``: contadores ``in_sample = 0``, tabela ``E1–E5`` (Wilson 95%), ``n_eff`` e checklist ``PRE_VALIDACAO``.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any, Mapping

from terminal.quant.contracts import (
    CI_METHOD,
    EVENT_TYPES,
    FACTOR_CODES,
    MAX_VIZ_PAYLOAD_BYTES,
    NEFF_SERIES_CODES,
    PRELIM_MIN_EVENTS_PER_TYPE,
    PRELIM_MIN_NONOVERLAP_TOTAL,
    PRELIM_MIN_OOS_DAYS,
    PRELIM_MIN_OOS_QUARTERS,
    PRELIM_MIN_TYPES_WITH_EVENTS,
    REGIME_VERSION,
    VALIDADO_MIN_EVENTS_PER_TYPE,
    VALIDADO_MIN_OOS_QUARTERS,
    VALIDADO_MIN_PASSING_TYPES,
    QuantDbSchemaError,
    canonical_json,
    utc_now_iso,
)
from terminal.quant.io.adapters_ro import (
    UniverseSpec,
    load_active_ks_triggers,
    load_ks_state,
    load_layer_b_snapshot,
    load_regime_row,
)

COSTS_NOT_MODELED_NOTICE = (
    "Custos não modelados (costs_modeled = 0): slippage, corretagem e impacto de execução "
    "estão fora de escopo. Esta camada emite exclusivamente faixas qualitativas de teto operacional "
    "(sem sizing, sem pesos e sem ordens)."
)

V2_METRIC_CODES: tuple[str, ...] = (
    "RET_21",
    "RET_63",
    "VOL_21",
    "VOL_63",
    "DD_CUR_126",
    "BR_MA63",
    "BR_MA200",
    "IR_63_SPX",
    "IR_63_RSP",
)

_GROUP_RANK = {"CENTRAL": 0, "SATELITE": 1, "ESTENDIDA": 2}


def _round_opt(val: Any, digits: int = 6) -> float | None:
    if val is None:
        return None
    f = float(val)
    return round(f, digits)


def _basket_meta_list(universe: UniverseSpec) -> list[dict[str, str]]:
    items = [
        {
            "basket_id": str(b["codigo"]),
            "nome": str(b.get("nome") or b["codigo"]),
            "grupo": str(b.get("grupo") or "").upper(),
            "pilar": str(b.get("pilar") or ""),
        }
        for b in universe.baskets
    ]
    items.sort(key=lambda x: (_GROUP_RANK.get(x["grupo"], 99), x["basket_id"]))
    return items


def _build_v1_regime_teto(
    conn: sqlite3.Connection,
    *,
    asof_date: str,
    regime_version: str,
    frozen_params: Mapping[str, float],
    preregistration_sha256: str | None,
) -> dict[str, Any]:
    reg_row = load_regime_row(
        conn, asof_date=asof_date, regime_version=regime_version, history_scope="VALIDATED"
    )
    reg_scope = "VALIDATED"
    if reg_row is None:
        reg_row = load_regime_row(
            conn, asof_date=asof_date, regime_version=regime_version, history_scope="DESCRIPTIVE"
        )
        reg_scope = "DESCRIPTIVE"

    dec_row_raw = conn.execute(
        """
        SELECT *
        FROM quant_decision_daily
        WHERE asof_date = ? AND regime_version = ?
        """,
        (asof_date, regime_version),
    ).fetchone()
    dec_row = dict(dec_row_raw) if dec_row_raw is not None else None

    val_rel_row = conn.execute(
        """
        SELECT reliability_status, n_pregoes_oos, n_trimestres_oos
        FROM quant_validation_summary
        WHERE asof_date <= ? AND regime_version = ?
        ORDER BY asof_date DESC
        LIMIT 1
        """,
        (asof_date, regime_version),
    ).fetchone()
    reliability_status = (
        str(val_rel_row["reliability_status"])
        if val_rel_row is not None
        else (str(reg_row["reliability_status"]) if reg_row is not None else "PRE_VALIDACAO")
    )

    ks_state = load_ks_state(conn)
    active_ks = load_active_ks_triggers(conn)

    if dec_row is not None:
        just = json.loads(str(dec_row["justification_json"]))
        signals_mvp2 = just.get("signals_mvp2") or {}
        ceiling_card = {
            "available": True,
            "mode": str(dec_row["mode"]),
            "ceiling_final": str(dec_row["ceiling_final"]),
            "ceiling_regime": str(dec_row["ceiling_regime"]),
            "ceiling_b": str(dec_row["ceiling_b"]),
            "ceiling_data": str(dec_row["ceiling_data"]),
            "ceiling_killswitch": str(dec_row["ceiling_killswitch"]),
            "ks_active": int(dec_row["ks_active"]),
            "tese_geral": dec_row["tese_geral"],
            "n_pilares_sem_cob": int(dec_row["n_pilares_sem_cob"]),
            "n_regras_sem_cob": int(dec_row["n_regras_sem_cob"]),
            "b_data_ref": dec_row["b_data_ref"],
            "b_stale": int(dec_row["b_stale"]),
            "b_rule": just.get("b_rule"),
            "active_restrictions": list(just.get("active_restrictions") or []),
            "binding_components": list(just.get("binding_components") or []),
            "invalidation_condition": str(dec_row["invalidation_condition"]),
            "costs_modeled": int(dec_row["costs_modeled"]),
            "in_sample": int(dec_row["in_sample"]),
        }
    else:
        layer_b = load_layer_b_snapshot(conn, asof_date)
        signals_mvp2 = {
            k: {
                "estado": v["estado"],
                "cobertura_ok": int(v["cobertura_ok"]),
                "data_ref": v["data_ref"],
                "periodo_referencia": v["periodo_referencia"],
                "variante": v.get("variante"),
            }
            for k, v in sorted(layer_b.signals_mvp2.items())
        }
        ceiling_card = {
            "available": False,
            "mode": "SOMENTE_DIAGNOSTICO" if active_ks else "DIAGNOSTICO_COM_TETO",
            "ceiling_final": "SUSPENSA" if active_ks else None,
            "ceiling_regime": None,
            "ceiling_b": None,
            "ceiling_data": None,
            "ceiling_killswitch": "SUSPENSA" if active_ks else "PLENA",
            "ks_active": 1 if active_ks else 0,
            "tese_geral": layer_b.tese_geral,
            "n_pilares_sem_cob": int(layer_b.n_pilares_sem_cob),
            "n_regras_sem_cob": int(layer_b.n_regras_sem_cob),
            "b_data_ref": layer_b.b_data_ref,
            "b_stale": int(layer_b.b_stale),
            "b_rule": None,
            "active_restrictions": [],
            "binding_components": [],
            "invalidation_condition": "Decisão de Camada 3 ainda não calculada para esta data.",
            "costs_modeled": 0,
            "in_sample": 1,
        }

    # Série dos últimos 252 pregões (VALIDATED prioritário; fallback DESCRIPTIVE se < 252 linhas)
    hist_val = conn.execute(
        """
        SELECT asof_date, regime, regime_status, state_json, in_sample
        FROM quant_regime_daily
        WHERE regime_version = ? AND history_scope = 'VALIDATED' AND asof_date <= ?
        ORDER BY asof_date DESC
        LIMIT 252
        """,
        (regime_version, asof_date),
    ).fetchall()
    if len(hist_val) >= 252:
        hist_rows = list(reversed(hist_val))
        series_scope = "VALIDATED"
    else:
        hist_desc = conn.execute(
            """
            SELECT asof_date, regime, regime_status, state_json, in_sample
            FROM quant_regime_daily
            WHERE regime_version = ? AND history_scope = 'DESCRIPTIVE' AND asof_date <= ?
            ORDER BY asof_date DESC
            LIMIT 252
            """,
            (regime_version, asof_date),
        ).fetchall()
        if len(hist_desc) > len(hist_val):
            # Combina descritivo anterior com validado onde disponível
            by_d: dict[str, dict[str, Any]] = {str(r["asof_date"]): dict(r) for r in hist_desc}
            for r in hist_val:
                by_d[str(r["asof_date"])] = dict(r)
            ordered_dates = sorted(by_d.keys())[-252:]
            hist_rows = [by_d[d] for d in ordered_dates]
            series_scope = "MIXED_DESC_VAL"
        else:
            hist_rows = list(reversed(hist_val))
            series_scope = "VALIDATED"

    series_252: list[dict[str, Any]] = []
    for r in hist_rows:
        st = json.loads(str(r["state_json"])) if r["state_json"] else {}
        series_252.append(
            {
                "d": str(r["asof_date"]),
                "regime": r["regime"],
                "status": str(r["regime_status"]),
                "vol_c": _round_opt(st.get("VOL_C"), 5),
                "corr_c": _round_opt(st.get("CORR_C"), 5),
                "br63_c": _round_opt(st.get("BR63_C"), 4),
                "in_sample": int(r["in_sample"]),
            }
        )

    state_cur = json.loads(str(reg_row["state_json"])) if reg_row and reg_row.get("state_json") else {}
    regime_card = {
        "available": reg_row is not None,
        "history_scope": reg_scope,
        "regime": reg_row["regime"] if reg_row else None,
        "regime_status": str(reg_row["regime_status"]) if reg_row else "SEM_DADOS",
        "regime_since": reg_row["regime_since"] if reg_row else None,
        "candidate_regime": reg_row["candidate_regime"] if reg_row else None,
        "pending_candidate": reg_row["pending_candidate"] if reg_row else None,
        "pending_count": int(reg_row["pending_count"]) if reg_row else 0,
        "positive_confirmation": int(reg_row["positive_confirmation"]) if reg_row else 0,
        "reliability_status": reliability_status,
        "in_sample": int(reg_row["in_sample"]) if reg_row else 1,
        "state": {k: _round_opt(v, 6) for k, v in sorted(state_cur.items())},
    }

    thresholds = {
        k: _round_opt(frozen_params.get(k), 6)
        for k in ("VOL_C.q70", "VOL_C.q90", "VOL_C.max", "CORR_C.q50", "CORR_C.q80", "CORR_C.max")
    }

    return {
        "viz_id": "V1_REGIME_TETO",
        "asof_date": asof_date,
        "regime_version": regime_version,
        "preregistration_sha256": preregistration_sha256,
        "costs_modeled": 0,
        "costs_notice": COSTS_NOT_MODELED_NOTICE,
        "regime_card": regime_card,
        "ceiling_card": ceiling_card,
        "signals_mvp2": signals_mvp2,
        "killswitch": {
            "active_triggers": active_ks,
            "ks_active": len(active_ks) > 0,
            "states": ks_state,
        },
        "thresholds": thresholds,
        "series_scope": series_scope,
        "series_252": series_252,
    }


def _build_v2_matriz_cestas(
    conn: sqlite3.Connection,
    *,
    asof_date: str,
    regime_version: str,
    universe: UniverseSpec,
) -> dict[str, Any]:
    # Prefere VALIDATED na data asof; fallback DESCRIPTIVE
    scope_used = "VALIDATED"
    bm_rows = conn.execute(
        """
        SELECT basket_id, metric_code, value, n_valid, n_expected, status, seam_flag
        FROM quant_basket_metrics
        WHERE asof_date = ? AND history_scope = 'VALIDATED'
        """,
        (asof_date,),
    ).fetchall()
    if not bm_rows:
        scope_used = "DESCRIPTIVE"
        bm_rows = conn.execute(
            """
            SELECT basket_id, metric_code, value, n_valid, n_expected, status, seam_flag
            FROM quant_basket_metrics
            WHERE asof_date = ? AND history_scope = 'DESCRIPTIVE'
            """,
            (asof_date,),
        ).fetchall()

    by_bm: dict[tuple[str, str], dict[str, Any]] = {}
    for r in bm_rows:
        by_bm[(str(r["basket_id"]), str(r["metric_code"]))] = {
            "value": _round_opt(r["value"], 6),
            "status": str(r["status"]),
            "n_valid": int(r["n_valid"]),
            "n_expected": int(r["n_expected"]),
            "seam_flag": int(r["seam_flag"]),
        }

    baskets_out: list[dict[str, Any]] = []
    for meta in _basket_meta_list(universe):
        bid = meta["basket_id"]
        m_map: dict[str, Any] = {}
        for mcode in V2_METRIC_CODES:
            rec = by_bm.get((bid, mcode))
            m_map[mcode] = rec if rec is not None else {
                "value": None,
                "status": "INSUFICIENTE",
                "n_valid": 0,
                "n_expected": 0,
                "seam_flag": 0,
            }
        baskets_out.append({**meta, "metrics": m_map})

    cm_rows = conn.execute(
        """
        SELECT metric_code, horizon, scope_key, value, n_baskets, status
        FROM quant_cross_metrics
        WHERE asof_date = ? AND history_scope = ?
        ORDER BY metric_code ASC, horizon ASC
        """,
        (asof_date, scope_used),
    ).fetchall()
    cross_cards: dict[str, dict[str, Any]] = {}
    for r in cm_rows:
        key = f"{r['metric_code']}_{int(r['horizon'])}"
        cross_cards[key] = {
            "metric_code": str(r["metric_code"]),
            "horizon": int(r["horizon"]),
            "scope_key": str(r["scope_key"]),
            "value": _round_opt(r["value"], 6),
            "n_baskets": int(r["n_baskets"]),
            "status": str(r["status"]),
        }

    return {
        "viz_id": "V2_MATRIZ_CESTAS",
        "asof_date": asof_date,
        "regime_version": regime_version,
        "history_scope": scope_used,
        "metrics_order": list(V2_METRIC_CODES),
        "baskets": baskets_out,
        "cross_cards": cross_cards,
    }


def _build_v3_atribuicao(
    conn: sqlite3.Connection,
    *,
    asof_date: str,
    regime_version: str,
    universe: UniverseSpec,
) -> dict[str, Any]:
    # Prefere VALIDATED (126d); fallback DESCRIPTIVE (252d)
    scope_used = "VALIDATED"
    ortho_rows = conn.execute(
        """
        SELECT window_len, factor_code, order_idx, n_obs, vif_before, vif_after,
               cond_before, cond_after, max_abs_offdiag_after
        FROM quant_factor_ortho
        WHERE asof_date = ? AND history_scope = 'VALIDATED'
        ORDER BY order_idx ASC
        """,
        (asof_date,),
    ).fetchall()
    if not ortho_rows:
        scope_used = "DESCRIPTIVE"
        ortho_rows = conn.execute(
            """
            SELECT window_len, factor_code, order_idx, n_obs, vif_before, vif_after,
                   cond_before, cond_after, max_abs_offdiag_after
            FROM quant_factor_ortho
            WHERE asof_date = ? AND history_scope = 'DESCRIPTIVE'
            ORDER BY order_idx ASC
            """,
            (asof_date,),
        ).fetchall()

    window_len = int(ortho_rows[0]["window_len"]) if ortho_rows else (126 if scope_used == "VALIDATED" else 252)
    ortho_vif = [
        {
            "factor_code": str(r["factor_code"]),
            "order_idx": int(r["order_idx"]),
            "n_obs": int(r["n_obs"]),
            "vif_before": _round_opt(r["vif_before"], 6),
            "vif_after": _round_opt(r["vif_after"], 8),
            "cond_before": _round_opt(r["cond_before"], 6),
            "cond_after": _round_opt(r["cond_after"], 6),
            "max_abs_offdiag_after": float(r["max_abs_offdiag_after"]),
        }
        for r in ortho_rows
    ]

    attr_rows = conn.execute(
        """
        SELECT basket_id, factor_code, coef, se_hac, t_hac, r2_incr, n_obs, status
        FROM quant_basket_attribution
        WHERE asof_date = ? AND history_scope = ?
        """,
        (asof_date, scope_used),
    ).fetchall()
    by_b: dict[str, dict[str, dict[str, Any]]] = {}
    for r in attr_rows:
        by_b.setdefault(str(r["basket_id"]), {})[str(r["factor_code"])] = dict(r)

    baskets_out: list[dict[str, Any]] = []
    for meta in _basket_meta_list(universe):
        bid = meta["basket_id"]
        fmap = by_b.get(bid, {})
        f1 = fmap.get("F1")
        f2 = fmap.get("F2")
        f3 = fmap.get("F3")
        f4 = fmap.get("F4")
        resid = fmap.get("RESID")
        alpha = fmap.get("ALPHA")
        ref_row = f1 or resid or alpha
        status_b = str(ref_row["status"]) if ref_row else "INSUFICIENTE"
        n_obs_b = int(ref_row["n_obs"]) if ref_row else 0

        r2_vals = {
            fc: _round_opt(fmap[fc]["r2_incr"], 6) if fc in fmap else None
            for fc in ("F1", "F2", "F3", "F4", "RESID")
        }
        r2_factors_sum = (
            round(sum(v for k, v in r2_vals.items() if k != "RESID" and v is not None), 6)
            if any(r2_vals[k] is not None for k in FACTOR_CODES)
            else None
        )
        betas = {
            fc: {
                "coef": _round_opt(fmap[fc]["coef"], 6),
                "se_hac": _round_opt(fmap[fc]["se_hac"], 6),
                "t_hac": _round_opt(fmap[fc]["t_hac"], 4),
            }
            for fc in FACTOR_CODES
            if fc in fmap
        }
        baskets_out.append(
            {
                **meta,
                "n_obs": n_obs_b,
                "status": status_b,
                "r2_F1": r2_vals["F1"],
                "r2_F2": r2_vals["F2"],
                "r2_F3": r2_vals["F3"],
                "r2_F4": r2_vals["F4"],
                "r2_RESID": r2_vals["RESID"],
                "r2_total_factors": r2_factors_sum,
                "alpha": _round_opt(alpha["coef"], 6) if alpha else None,
                "betas": betas,
            }
        )

    return {
        "viz_id": "V3_ATRIBUICAO",
        "asof_date": asof_date,
        "regime_version": regime_version,
        "history_scope": scope_used,
        "window_len": window_len,
        "t_hac_notice": "t_hac (Newey-West/Bartlett) é exclusivamente descritivo; nenhuma regra ou seleção depende de p-valor.",
        "ortho_vif": ortho_vif,
        "baskets": baskets_out,
    }


def _build_v4_validacao(
    conn: sqlite3.Connection,
    *,
    asof_date: str,
    regime_version: str,
    preregistration_sha256: str | None,
) -> dict[str, Any]:
    val_rows = conn.execute(
        """
        SELECT event_type, horizon_h, n_total, n_closed, n_nonoverlap, n_confirmed,
               hit_rate, ci_method, ci_low, ci_high, base_rate, status,
               reliability_status, n_pregoes_oos, n_trimestres_oos
        FROM quant_validation_summary
        WHERE asof_date = ? AND regime_version = ?
        ORDER BY event_type ASC
        """,
        (asof_date, regime_version),
    ).fetchall()

    by_et = {str(r["event_type"]): dict(r) for r in val_rows}
    if val_rows:
        reliability_status = str(val_rows[0]["reliability_status"])
        n_pregoes_oos = int(val_rows[0]["n_pregoes_oos"])
        n_trimestres_oos = int(val_rows[0]["n_trimestres_oos"])
    else:
        reliability_status = "PRE_VALIDACAO"
        n_pregoes_oos = 0
        n_trimestres_oos = 0

    dep_row = conn.execute(
        """
        SELECT deploy_date, tag
        FROM preregistration_log
        WHERE entry_type = 'DEPLOY' AND regime_version = ?
        ORDER BY prereg_id DESC
        LIMIT 1
        """,
        (regime_version,),
    ).fetchone()
    deploy_date = str(dep_row["deploy_date"]) if dep_row is not None else None
    deploy_tag = str(dep_row["tag"]) if dep_row is not None else None

    ks4_row = conn.execute(
        "SELECT last_action FROM v_quant_ks_state WHERE trigger_code = 'KS4_FALSOS_ALARMES'"
    ).fetchone()
    ks4_active = ks4_row is not None and str(ks4_row["last_action"]) == "TRIP"

    inv_row = conn.execute(
        """
        SELECT COUNT(*) AS n
        FROM quant_event e
        JOIN quant_event_outcome o ON o.event_id = e.event_id
        WHERE e.regime_version = ? AND o.outcome = 'INVALIDADO_POR_VERSAO' AND o.close_date <= ?
        """,
        (regime_version, asof_date),
    ).fetchone()
    n_inv_ver = int(inv_row["n"] or 0) if inv_row is not None else 0

    prom_row = conn.execute(
        """
        SELECT 1 FROM preregistration_log
        WHERE entry_type = 'PROMOTE' AND regime_version = ?
        LIMIT 1
        """,
        (regime_version,),
    ).fetchone()
    has_promote = prom_row is not None

    events_table: list[dict[str, Any]] = []
    total_nonoverlap = 0
    types_ge3 = 0
    passing_ge8 = 0
    for et in EVENT_TYPES:
        r = by_et.get(et)
        if r is not None:
            n_no = int(r["n_nonoverlap"])
            total_nonoverlap += n_no
            if n_no >= PRELIM_MIN_EVENTS_PER_TYPE:
                types_ge3 += 1
            if n_no >= VALIDADO_MIN_EVENTS_PER_TYPE and r["ci_low"] is not None and float(r["ci_low"]) > float(r["base_rate"]):
                passing_ge8 += 1
            events_table.append(
                {
                    "event_type": et,
                    "horizon_h": int(r["horizon_h"]),
                    "n_total": int(r["n_total"]),
                    "n_closed": int(r["n_closed"]),
                    "n_nonoverlap": n_no,
                    "n_confirmed": int(r["n_confirmed"]),
                    "hit_rate": _round_opt(r["hit_rate"], 6),
                    "ci_method": str(r["ci_method"]),
                    "ci_low": _round_opt(r["ci_low"], 6),
                    "ci_high": _round_opt(r["ci_high"], 6),
                    "base_rate": _round_opt(r["base_rate"], 6),
                    "status": str(r["status"]),
                }
            )
        else:
            events_table.append(
                {
                    "event_type": et,
                    "horizon_h": 63 if et == "E3_ROTACAO" else 21,
                    "n_total": 0,
                    "n_closed": 0,
                    "n_nonoverlap": 0,
                    "n_confirmed": 0,
                    "hit_rate": None,
                    "ci_method": CI_METHOD,
                    "ci_low": None,
                    "ci_high": None,
                    "base_rate": None,
                    "status": "AMOSTRA_INSUFICIENTE",
                }
            )

    checklist = [
        {
            "id": "i",
            "label": f">= {PRELIM_MIN_OOS_QUARTERS} trimestres civis completos e >= {PRELIM_MIN_OOS_DAYS} pregões (in_sample = 0)",
            "current": f"{n_trimestres_oos}/{PRELIM_MIN_OOS_QUARTERS} tri · {n_pregoes_oos}/{PRELIM_MIN_OOS_DAYS} pregões",
            "passed": (n_trimestres_oos >= PRELIM_MIN_OOS_QUARTERS) and (n_pregoes_oos >= PRELIM_MIN_OOS_DAYS),
        },
        {
            "id": "ii",
            "label": f">= {PRELIM_MIN_NONOVERLAP_TOTAL} eventos fechados não-sobrepostos (E1–E5 agregados, in_sample = 0)",
            "current": f"{total_nonoverlap}/{PRELIM_MIN_NONOVERLAP_TOTAL}",
            "passed": total_nonoverlap >= PRELIM_MIN_NONOVERLAP_TOTAL,
        },
        {
            "id": "iii",
            "label": f">= {PRELIM_MIN_TYPES_WITH_EVENTS} tipos distintos com >= {PRELIM_MIN_EVENTS_PER_TYPE} eventos não-sobrepostos cada",
            "current": f"{types_ge3}/{PRELIM_MIN_TYPES_WITH_EVENTS} tipos",
            "passed": types_ge3 >= PRELIM_MIN_TYPES_WITH_EVENTS,
        },
        {
            "id": "iv",
            "label": "Nenhum kill-switch KS4_FALSOS_ALARMES ativo",
            "current": "KS4 ATIVO" if ks4_active else "OK (inativo)",
            "passed": not ks4_active,
        },
        {
            "id": "v",
            "label": "Zero eventos INVALIDADO_POR_VERSAO na versão corrente",
            "current": f"{n_inv_ver} invalidado(s)",
            "passed": n_inv_ver == 0,
        },
    ]

    neff_rows = conn.execute(
        """
        SELECT series_code, n, k_lags, n_eff
        FROM quant_neff_daily
        WHERE asof_date = ? AND regime_version = ?
        ORDER BY series_code ASC
        """,
        (asof_date, regime_version),
    ).fetchall()
    neff_map = {
        str(r["series_code"]): {
            "n": int(r["n"]),
            "k_lags": int(r["k_lags"]),
            "n_eff": _round_opt(r["n_eff"], 4),
        }
        for r in neff_rows
    }
    neff_list = [
        {
            "series_code": sc,
            **(neff_map.get(sc) or {"n": 0, "k_lags": 0, "n_eff": None}),
        }
        for sc in NEFF_SERIES_CODES
    ]

    # Auditoria descritiva estritamente separada (in_sample = 1, zero alegação de acerto)
    in_ev_row = conn.execute(
        """
        SELECT COUNT(*) AS n_total,
               SUM(CASE WHEN o.event_id IS NOT NULL THEN 1 ELSE 0 END) AS n_closed
        FROM quant_event e
        LEFT JOIN quant_event_outcome o ON o.event_id = e.event_id AND o.close_date <= ?
        WHERE e.regime_version = ? AND e.in_sample = 1 AND e.open_date <= ?
        """,
        (asof_date, regime_version, asof_date),
    ).fetchone()
    insample_audit = {
        "in_sample_only": True,
        "n_events_recorded": int(in_ev_row["n_total"] or 0) if in_ev_row else 0,
        "n_events_closed": int(in_ev_row["n_closed"] or 0) if in_ev_row else 0,
        "notice": "Eventos in_sample = 1 são mantidos apenas para trilha de auditoria e nunca contam para validação prospectiva ou promoção.",
    }

    return {
        "viz_id": "V4_VALIDACAO",
        "asof_date": asof_date,
        "regime_version": regime_version,
        "preregistration_sha256": preregistration_sha256,
        "ci_method": CI_METHOD,
        "reliability_status": reliability_status,
        "oos_counters": {
            "n_pregoes_oos": n_pregoes_oos,
            "n_trimestres_oos": n_trimestres_oos,
            "deploy_date": deploy_date,
            "deploy_tag": deploy_tag,
            "pre_deploy": deploy_date is None or asof_date < deploy_date,
        },
        "events_table": events_table,
        "criteria_checklist": checklist,
        "validado_gate": {
            "manual_promote_present": has_promote,
            "passing_types_ge_8": passing_ge8,
            "required_quarters": VALIDADO_MIN_OOS_QUARTERS,
            "required_passing_types": VALIDADO_MIN_PASSING_TYPES,
            "required_events_per_type": VALIDADO_MIN_EVENTS_PER_TYPE,
            "notice": "VALIDADO nunca é automático; exige >= 8 trimestres OOS, >= 2 tipos PASSOU (n_nonoverlap >= 8) e registro manual PROMOTE.",
        },
        "neff_daily": neff_list,
        "insample_audit": insample_audit,
    }


def build_all_viz_payload_rows(
    conn: sqlite3.Connection,
    *,
    asof_date: str,
    universe: UniverseSpec,
    frozen_params: Mapping[str, float],
    preregistration_sha256: str | None,
    regime_version: str = REGIME_VERSION,
    computed_at_utc: str | None = None,
) -> list[dict[str, Any]]:
    """Constrói as 4 linhas prontas para UPSERT em ``quant_viz_payload`` (<= 262.144 bytes cada)."""
    ts_utc = computed_at_utc or utc_now_iso()
    payloads = [
        _build_v1_regime_teto(
            conn,
            asof_date=asof_date,
            regime_version=regime_version,
            frozen_params=frozen_params,
            preregistration_sha256=preregistration_sha256,
        ),
        _build_v2_matriz_cestas(
            conn,
            asof_date=asof_date,
            regime_version=regime_version,
            universe=universe,
        ),
        _build_v3_atribuicao(
            conn,
            asof_date=asof_date,
            regime_version=regime_version,
            universe=universe,
        ),
        _build_v4_validacao(
            conn,
            asof_date=asof_date,
            regime_version=regime_version,
            preregistration_sha256=preregistration_sha256,
        ),
    ]

    rows: list[dict[str, Any]] = []
    for p in payloads:
        viz_id = str(p["viz_id"])
        p_json = canonical_json(p)
        p_bytes = p_json.encode("utf-8")
        size_b = len(p_bytes)
        if size_b > MAX_VIZ_PAYLOAD_BYTES:
            raise QuantDbSchemaError(
                f"Payload {viz_id} excedeu o teto de {MAX_VIZ_PAYLOAD_BYTES} bytes ({size_b} bytes)."
            )
        src_sha = hashlib.sha256(p_bytes).hexdigest()
        rows.append(
            {
                "viz_id": viz_id,
                "asof_date": asof_date,
                "regime_version": regime_version,
                "payload_json": p_json,
                "size_bytes": size_b,
                "source_sha256": src_sha,
                "computed_at_utc": ts_utc,
            }
        )
    return rows
