"""Classificador determinístico de regime candidato e positive_confirmation (§3.4 SPEC_QUANT.md).

Ordem fixa de prioridade (exclusiva):
1. ESTRESSE
2. DETERIORACAO
3. ROTACAO_DISPERSAO
4. CONCENTRACAO
5. EXPANSAO (complemento)
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping

from terminal.quant.contracts import FROZEN_REGIME_PARAM_KEYS, REGIME_STATE_VARS


@dataclass(frozen=True)
class CandidateClassification:
    """Resultado da avaliação diária do candidato de regime (sem histerese)."""

    is_complete: bool
    missing_vars: tuple[str, ...]
    candidate_regime: str | None
    positive_confirmation: int
    conditions: dict[str, bool]


def _is_finite(val: Any) -> bool:
    if val is None:
        return False
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


def classify_from_conditions(
    *,
    estresse: bool,
    deterioracao: bool,
    rotacao_dispersao: bool,
    concentracao: bool,
) -> str:
    """Resolve a prioridade fixa entre os 5 regimes a partir dos predicados booleanos (§3.4)."""
    if estresse:
        return "ESTRESSE"
    if deterioracao:
        return "DETERIORACAO"
    if rotacao_dispersao:
        return "ROTACAO_DISPERSAO"
    if concentracao:
        return "CONCENTRACAO"
    return "EXPANSAO"


def evaluate_daily_candidate(
    state_vars: Mapping[str, Any],
    params: Mapping[str, float],
) -> CandidateClassification:
    """Avalia o candidato diário ``c_t`` e ``positive_confirmation`` usando limiares congelados."""
    missing_params = [k for k in FROZEN_REGIME_PARAM_KEYS if k not in params]
    if missing_params:
        raise ValueError(f"Parâmetros congelados ausentes para classificação de regime: {missing_params}")

    missing_vars = tuple(v for v in REGIME_STATE_VARS if not _is_finite(state_vars.get(v)))
    if missing_vars:
        return CandidateClassification(
            is_complete=False,
            missing_vars=missing_vars,
            candidate_regime=None,
            positive_confirmation=0,
            conditions={
                "ESTRESSE": False,
                "DETERIORACAO": False,
                "ROTACAO_DISPERSAO": False,
                "CONCENTRACAO": False,
                "EXPANSAO": False,
            },
        )

    vol_c = float(state_vars["VOL_C"])
    corr_c = float(state_vars["CORR_C"])
    br63_c = float(state_vars["BR63_C"])
    br200_c = float(state_vars["BR200_C"])
    depth_c = float(state_vars["DEPTH_C"])
    disp63 = float(state_vars["DISP63"])
    spread63 = float(state_vars["SPREAD63"])
    irspx_c = float(state_vars["IRSPX_C"])

    cond_estresse = (
        vol_c >= float(params["VOL_C.q90"])
        and corr_c >= float(params["CORR_C.q80"])
        and br63_c <= float(params["BR63_C.q30"])
    )
    cond_deterioracao = (
        depth_c >= float(params["DEPTH_C.q80"])
        and br200_c <= float(params["BR200_C.q30"])
        and irspx_c < 0.0
    )
    cond_rotacao = (
        disp63 >= float(params["DISP63.q80"])
        and corr_c <= float(params["CORR_C.q50"])
    )
    cond_concentracao = (
        spread63 >= float(params["SPREAD63.q80"])
        and br63_c <= float(params["BR63_C.q50"])
    )

    candidate = classify_from_conditions(
        estresse=cond_estresse,
        deterioracao=cond_deterioracao,
        rotacao_dispersao=cond_rotacao,
        concentracao=cond_concentracao,
    )

    pos_conf = (
        1
        if (
            br63_c >= float(params["BR63_C.q50"])
            and vol_c <= float(params["VOL_C.q70"])
            and depth_c <= float(params["DEPTH_C.q50"])
        )
        else 0
    )

    return CandidateClassification(
        is_complete=True,
        missing_vars=(),
        candidate_regime=candidate,
        positive_confirmation=pos_conf,
        conditions={
            "ESTRESSE": cond_estresse,
            "DETERIORACAO": cond_deterioracao,
            "ROTACAO_DISPERSAO": cond_rotacao,
            "CONCENTRACAO": cond_concentracao,
            "EXPANSAO": candidate == "EXPANSAO",
        },
    )
