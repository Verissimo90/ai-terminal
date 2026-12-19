"""Camada 3 — Cálculo determinístico do teto operacional qualitativo (§3.5 SPEC_QUANT.md).

Emite exclusivamente faixas qualitativas (PLENA / REDUZIDA / DEFENSIVA / SUSPENSA),
justificativa auditável (com snapshot informativo dos sinais S1–S5 do MVP 2) e condição
de invalidação determinística. Custos de execução não são modelados (``costs_modeled = 0``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from terminal.quant.contracts import (
    B_STALE_DAYS,
    CALC_VERSION,
    CEILING_RANK,
    KS_REARM_CLEAN_DAYS,
    REGIME_VERSION,
    SIGNAL_VERSION,
    VALID_TESE_GERAL_DOMAIN,
    canonical_json,
    compute_row_sha256,
    utc_now_iso,
)
from terminal.quant.io.adapters_ro import LayerBSnapshot
from terminal.quant.regime.hysteresis import determine_in_sample_flag

_RANK_TO_CEILING: dict[int, str] = {v: k for k, v in CEILING_RANK.items()}


def min_ceiling(*levels: str) -> str:
    """Retorna o teto mais restritivo segundo ``SUSPENSA < DEFENSIVA < REDUZIDA < PLENA``."""
    ranks = [CEILING_RANK[lv] for lv in levels]
    return _RANK_TO_CEILING[min(ranks)]


def compute_ceiling_regime(
    *,
    regime: str | None,
    positive_confirmation: int,
) -> tuple[str, list[str]]:
    """Mapeia regime da Camada 2 + ``positive_confirmation`` para ``ceiling_regime``."""
    if regime is None:
        return "SUSPENSA", ["REGIME_SEM_DADOS"]
    if regime == "ESTRESSE":
        return "DEFENSIVA", ["REGIME_ESTRESSE"]
    if regime == "DETERIORACAO":
        return "DEFENSIVA", ["REGIME_DETERIORACAO"]
    if regime == "ROTACAO_DISPERSAO":
        return "REDUZIDA", ["REGIME_ROTACAO_DISPERSAO"]
    if regime == "CONCENTRACAO":
        return "REDUZIDA", ["REGIME_CONCENTRACAO"]
    if regime == "EXPANSAO":
        if int(positive_confirmation) == 1:
            return "PLENA", []
        return "REDUZIDA", ["REGIME_EXPANSAO_SEM_CONFIRMACAO"]
    return "REDUZIDA", [f"REGIME_DESCONHECIDO:{regime}"]


def compute_ceiling_data(regime_status: str) -> tuple[str, list[str]]:
    """Mapeia ``regime_status`` para ``ceiling_data`` (§3.5 SPEC_QUANT.md)."""
    if regime_status in ("OK", "INICIAL"):
        return "PLENA", []
    if regime_status == "INCOMPLETO":
        return "REDUZIDA", ["DATA_INCOMPLETO"]
    return "SUSPENSA", ["DATA_SEM_DADOS"]


@dataclass(frozen=True)
class CeilingBEvaluation:
    """Resultado determinístico da matriz de propagação B1–B5 (§3.5 SPEC_QUANT.md)."""

    ceiling_b: str
    rule_id: str
    codes: tuple[str, ...]


def evaluate_ceiling_b(
    *,
    tese_geral: str | None,
    n_pilares_sem_cob: int,
    n_regras_sem_cob: int,
    b_stale: int,
    b_data_ref: str | None = "PRESENT",
) -> CeilingBEvaluation:
    """Avalia a matriz de propagação da Camada B em ordem fixa B1 -> B2 -> B3 -> B4 -> B5.

    - B1: ``TESE_GERAL == 'FALHOU'`` -> ``SUSPENSA``
    - B2: ``n_pilares_sem_cob >= 2`` ou ``n_regras_sem_cob >= 2`` -> ``SUSPENSA``
      (inclui snapshot ausente onde ``b_data_ref IS NULL`` => 3 pilares e 3 regras sem cobertura)
    - B3: ``TESE_GERAL IN ('INCOMPLETO', 'ATRASOU')`` ou ``n_pilares_sem_cob >= 1`` ou
      ``n_regras_sem_cob == 1`` ou ``b_stale == 1`` -> ``REDUZIDA``
    - B4: ``TESE_GERAL`` fora de ``{DE_PE, ATRASOU, FALHOU, INCOMPLETO}`` -> ``REDUZIDA`` + ``UNKNOWN_TESE_VALUE``
    - B5: caso contrário (``DE_PE``, cobertura plena em P2–P4 e F1–F3, não obsoleto) -> ``PLENA``
    """
    # B1
    if tese_geral == "FALHOU":
        return CeilingBEvaluation(
            ceiling_b="SUSPENSA",
            rule_id="B1",
            codes=("B1_TESE_FALHOU",),
        )

    # B2
    if int(n_pilares_sem_cob) >= 2 or int(n_regras_sem_cob) >= 2:
        codes: list[str] = []
        if b_data_ref is None:
            codes.append("B_SNAPSHOT_MISSING")
        if int(n_pilares_sem_cob) >= 2:
            codes.append(f"B2_PILARES_SEM_COB:{int(n_pilares_sem_cob)}")
        if int(n_regras_sem_cob) >= 2:
            codes.append(f"B2_REGRAS_SEM_COB:{int(n_regras_sem_cob)}")
        return CeilingBEvaluation(
            ceiling_b="SUSPENSA",
            rule_id="B2",
            codes=tuple(sorted(codes)),
        )

    # B3
    b3_codes: list[str] = []
    if tese_geral == "INCOMPLETO":
        b3_codes.append("B3_TESE_INCOMPLETO")
    elif tese_geral == "ATRASOU":
        b3_codes.append("B3_TESE_ATRASOU")
    if int(n_pilares_sem_cob) >= 1:
        b3_codes.append(f"B3_PILAR_SEM_COB:{int(n_pilares_sem_cob)}")
    if int(n_regras_sem_cob) == 1:
        b3_codes.append("B3_REGRA_SEM_COB:1")
    if int(b_stale) == 1:
        b3_codes.append("B3_B_STALE")
    if b3_codes:
        return CeilingBEvaluation(
            ceiling_b="REDUZIDA",
            rule_id="B3",
            codes=tuple(sorted(b3_codes)),
        )

    # B4
    if tese_geral not in VALID_TESE_GERAL_DOMAIN:
        return CeilingBEvaluation(
            ceiling_b="REDUZIDA",
            rule_id="B4",
            codes=("B4_UNKNOWN_TESE_VALUE", "UNKNOWN_TESE_VALUE"),
        )

    # B5
    return CeilingBEvaluation(
        ceiling_b="PLENA",
        rule_id="B5",
        codes=(),
    )


def build_invalidation_condition(
    *,
    ceiling_final: str,
    ceiling_regime: str,
    ceiling_b: str,
    ceiling_data: str,
    ceiling_killswitch: str,
    regime: str | None,
    b_rule: str,
    active_ks_triggers: Sequence[str],
    b_data_ref: str | None,
) -> str:
    """Gera texto determinístico e não vazio descrevendo a condição objetiva de invalidação do teto."""
    clauses: list[str] = []

    if ceiling_killswitch == "SUSPENSA":
        trig_str = ",".join(sorted(active_ks_triggers))
        ks4_note = (
            " (KS4 exige nova regime_version ou registro PROMOTE)"
            if "KS4_FALSOS_ALARMES" in active_ks_triggers
            else ""
        )
        clauses.append(
            f"Kill-switch ativo [{trig_str}]: invalida somente apos rearme manual com "
            f">= {KS_REARM_CLEAN_DAYS} pregoes limpos consecutivos{ks4_note}."
        )

    if ceiling_b != "PLENA":
        if b_data_ref is None:
            clauses.append(
                f"Camada B ({b_rule}): invalida quando existir snapshot PIT (data_ref <= asof, "
                f"idade <= {B_STALE_DAYS}d) com TESE_GERAL=DE_PE e cobertura plena em P2-P4 e F1-F3."
            )
        else:
            clauses.append(
                f"Camada B ({b_rule}): invalida com TESE_GERAL=DE_PE, cobertura plena em P2-P4 e F1-F3 "
                f"e snapshot com idade <= {B_STALE_DAYS} dias corridos."
            )

    if ceiling_data != "PLENA":
        clauses.append(
            "Cobertura de dados: invalida ao restaurar calculo completo das variaveis S1-S7 (regime_status=OK)."
        )

    if ceiling_regime != "PLENA":
        if regime == "ESTRESSE":
            clauses.append(
                "Regime ESTRESSE: invalida apos 5 pregoes consecutivos com candidato != ESTRESSE "
                "(e confirmacao positiva para atingir PLENA)."
            )
        elif regime == "EXPANSAO":
            clauses.append(
                "Regime EXPANSAO sem confirmacao positiva: invalida para PLENA quando "
                "BR63_C >= q50, VOL_C <= q70 e DEPTH_C <= q50."
            )
        elif regime is None:
            clauses.append(
                "Regime SEM_DADOS: invalida apos disponibilidade de serie completa para inicializacao."
            )
        else:
            clauses.append(
                f"Regime {regime}: invalida apos 5 pregoes consecutivos de EXPANSAO com "
                f"positive_confirmation=1 (ou piora para ESTRESSE em 2 pregoes)."
            )

    if not clauses:
        clauses.append(
            f"Teto {ceiling_final}: rebaixa imediatamente se ocorrer perda de positive_confirmation, "
            f"transicao de regime por histerese (2d ESTRESSE / 5d demais), degradacao de Camada B "
            f"(TESE_GERAL != DE_PE, lacuna P2-P4/F1-F3 ou idade > {B_STALE_DAYS}d) ou disparo KS1-KS6."
        )

    return " ".join(clauses)


def build_layer3_decision_row(
    *,
    asof_date: str,
    regime_row: Mapping[str, Any] | None,
    layer_b: LayerBSnapshot,
    active_ks_triggers: Sequence[str],
    preregistration_sha256: str,
    has_deploy: bool,
    regime_version: str = REGIME_VERSION,
    signal_version: str = SIGNAL_VERSION,
    computed_at_utc: str | None = None,
) -> dict[str, Any]:
    """Calcula a linha determinística completa de ``quant_decision_daily`` para ``asof_date``."""
    ts_utc = computed_at_utc or utc_now_iso()

    if regime_row is None:
        regime_code: str | None = None
        regime_status = "SEM_DADOS"
        positive_confirmation = 0
    else:
        regime_code = str(regime_row["regime"]) if regime_row.get("regime") is not None else None
        regime_status = str(regime_row["regime_status"])
        positive_confirmation = int(regime_row.get("positive_confirmation") or 0)

    ceiling_regime, regime_codes = compute_ceiling_regime(
        regime=regime_code,
        positive_confirmation=positive_confirmation,
    )
    ceiling_data, data_codes = compute_ceiling_data(regime_status)
    b_eval = evaluate_ceiling_b(
        tese_geral=layer_b.tese_geral,
        n_pilares_sem_cob=layer_b.n_pilares_sem_cob,
        n_regras_sem_cob=layer_b.n_regras_sem_cob,
        b_stale=layer_b.b_stale,
        b_data_ref=layer_b.b_data_ref,
    )
    ceiling_b = b_eval.ceiling_b

    ks_sorted = sorted(str(t) for t in active_ks_triggers)
    ks_active = 1 if ks_sorted else 0
    ceiling_killswitch = "SUSPENSA" if ks_active == 1 else "PLENA"
    mode = "SOMENTE_DIAGNOSTICO" if ks_active == 1 else "DIAGNOSTICO_COM_TETO"
    ks_codes = [f"KS_ACTIVE:{t}" for t in ks_sorted]

    ceiling_final = min_ceiling(ceiling_regime, ceiling_b, ceiling_data, ceiling_killswitch)

    active_restrictions = sorted(
        set(regime_codes) | set(data_codes) | set(b_eval.codes) | set(ks_codes)
    )
    components_map = {
        "ceiling_regime": ceiling_regime,
        "ceiling_b": ceiling_b,
        "ceiling_data": ceiling_data,
        "ceiling_killswitch": ceiling_killswitch,
    }
    binding_components = sorted(
        k for k, v in components_map.items() if v == ceiling_final
    )

    signals_mvp2_clean = {
        k: {
            "estado": v["estado"],
            "cobertura_ok": int(v["cobertura_ok"]),
            "data_ref": v["data_ref"],
            "periodo_referencia": v["periodo_referencia"],
            "variante": v.get("variante"),
        }
        for k, v in sorted(layer_b.signals_mvp2.items())
    }

    justification_payload = {
        "active_restrictions": active_restrictions,
        "b_age_days": layer_b.age_days,
        "b_data_ref": layer_b.b_data_ref,
        "b_rule": b_eval.rule_id,
        "binding_components": binding_components,
        "components": components_map,
        "costs_modeled": False,
        "ks_triggers": ks_sorted,
        "positive_confirmation": positive_confirmation,
        "regime": regime_code,
        "regime_status": regime_status,
        "signals_mvp2": signals_mvp2_clean,
        "signals_mvp2_informative_only": True,
    }
    justification_json = canonical_json(justification_payload)

    invalidation_condition = build_invalidation_condition(
        ceiling_final=ceiling_final,
        ceiling_regime=ceiling_regime,
        ceiling_b=ceiling_b,
        ceiling_data=ceiling_data,
        ceiling_killswitch=ceiling_killswitch,
        regime=regime_code,
        b_rule=b_eval.rule_id,
        active_ks_triggers=ks_sorted,
        b_data_ref=layer_b.b_data_ref,
    )

    in_sample = determine_in_sample_flag(
        asof_date=asof_date,
        history_scope="VALIDATED",
        has_deploy=has_deploy,
        computed_at_utc=ts_utc,
    )

    semantic = {
        "asof_date": asof_date,
        "regime_version": regime_version,
        "mode": mode,
        "ceiling_final": ceiling_final,
        "ceiling_regime": ceiling_regime,
        "ceiling_b": ceiling_b,
        "ceiling_data": ceiling_data,
        "ceiling_killswitch": ceiling_killswitch,
        "ks_active": int(ks_active),
        "tese_geral": layer_b.tese_geral,
        "n_pilares_sem_cob": int(layer_b.n_pilares_sem_cob),
        "n_regras_sem_cob": int(layer_b.n_regras_sem_cob),
        "b_data_ref": layer_b.b_data_ref,
        "b_stale": int(layer_b.b_stale),
        "justification_json": justification_json,
        "invalidation_condition": invalidation_condition,
        "costs_modeled": 0,
        "in_sample": int(in_sample),
        "signal_version": signal_version,
        "preregistration_sha256": preregistration_sha256,
        "calc_version": CALC_VERSION,
    }
    return {
        **semantic,
        "computed_at_utc": ts_utc,
        "row_sha256": compute_row_sha256(semantic),
    }
