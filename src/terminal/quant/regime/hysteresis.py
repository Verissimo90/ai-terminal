"""Máquina de estados determinística de histerese (2, 5, 5) para regimes (§3.4 SPEC_QUANT.md).

Regras fixas (travadas por CHECK em ``regime_definitions``):
- Entrada em ``ESTRESSE``: 2 pregões consecutivos com ``c_t == ESTRESSE``.
- Saída de ``ESTRESSE``: 5 pregões consecutivos com ``c_t != ESTRESSE``; novo regime = ``c_t`` do 5º dia.
- Demais trocas: 5 pregões consecutivos do mesmo candidato ``c_t``.
- Dia incompleto (qualquer S1–S7 ausente): ``regime_status = 'INCOMPLETO'`` (ou ``'SEM_DADOS'`` antes
  do 1º dia completo); mantém ``regime`` e congela contadores (o dia não conta e não zera).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Mapping, Sequence

import pandas as pd

from terminal.quant.contracts import (
    CALC_VERSION,
    HYSTERESIS_ESTRESSE_ENTRY_DAYS,
    HYSTERESIS_ESTRESSE_EXIT_DAYS,
    HYSTERESIS_NORMAL_ENTRY_DAYS,
    LATE_COMPUTE_MAX_DAYS,
    REGIME_VERSION,
    SIGNAL_VERSION,
    canonical_json,
    compute_row_sha256,
    utc_now_iso,
)
from terminal.quant.regime.classifier import CandidateClassification, evaluate_daily_candidate
from terminal.quant.regime.state import state_row_to_dict


@dataclass(frozen=True)
class HysteresisState:
    """Estado interno da máquina de histerese entre pregões consecutivos."""

    regime: str | None = None
    regime_since: str | None = None
    pending_candidate: str | None = None
    pending_count: int = 0


@dataclass(frozen=True)
class HysteresisStepOutput:
    """Resultado de um passo diário da máquina de estados de histerese."""

    asof_date: str
    candidate_regime: str | None
    regime: str | None
    regime_status: str
    pending_candidate: str | None
    pending_count: int
    regime_since: str | None
    positive_confirmation: int
    transition_occurred: bool
    next_state: HysteresisState


def state_from_db_row(row: Mapping[str, Any] | None) -> HysteresisState:
    """Reconstrói ``HysteresisState`` a partir da última linha persistida em ``quant_regime_daily``."""
    if row is None:
        return HysteresisState()
    return HysteresisState(
        regime=str(row["regime"]) if row.get("regime") is not None else None,
        regime_since=str(row["regime_since"]) if row.get("regime_since") is not None else None,
        pending_candidate=(
            str(row["pending_candidate"]) if row.get("pending_candidate") is not None else None
        ),
        pending_count=int(row.get("pending_count") or 0),
    )


def step_hysteresis(
    prev: HysteresisState,
    *,
    asof_date: str,
    classification: CandidateClassification,
    estresse_entry_days: int = HYSTERESIS_ESTRESSE_ENTRY_DAYS,
    estresse_exit_days: int = HYSTERESIS_ESTRESSE_EXIT_DAYS,
    normal_entry_days: int = HYSTERESIS_NORMAL_ENTRY_DAYS,
) -> HysteresisStepOutput:
    """Avança exatamente 1 pregão na máquina de histerese determinística."""
    # 1. Dia incompleto: congela estado/contadores (ou SEM_DADOS antes do 1º dia completo)
    if not classification.is_complete or classification.candidate_regime is None:
        if prev.regime is None:
            next_st = HysteresisState(
                regime=None,
                regime_since=None,
                pending_candidate=None,
                pending_count=0,
            )
            return HysteresisStepOutput(
                asof_date=asof_date,
                candidate_regime=None,
                regime=None,
                regime_status="SEM_DADOS",
                pending_candidate=None,
                pending_count=0,
                regime_since=None,
                positive_confirmation=0,
                transition_occurred=False,
                next_state=next_st,
            )
        return HysteresisStepOutput(
            asof_date=asof_date,
            candidate_regime=None,
            regime=prev.regime,
            regime_status="INCOMPLETO",
            pending_candidate=prev.pending_candidate,
            pending_count=prev.pending_count,
            regime_since=prev.regime_since,
            positive_confirmation=0,
            transition_occurred=False,
            next_state=prev,
        )

    cand = classification.candidate_regime
    pos_conf = int(classification.positive_confirmation)

    # 2. Inicialização: primeiro dia completo
    if prev.regime is None:
        next_st = HysteresisState(
            regime=cand,
            regime_since=asof_date,
            pending_candidate=None,
            pending_count=0,
        )
        return HysteresisStepOutput(
            asof_date=asof_date,
            candidate_regime=cand,
            regime=cand,
            regime_status="INICIAL",
            pending_candidate=None,
            pending_count=0,
            regime_since=asof_date,
            positive_confirmation=pos_conf,
            transition_occurred=False,
            next_state=next_st,
        )

    # 3. Candidato igual ao regime atual -> zera pendente
    if cand == prev.regime:
        next_st = HysteresisState(
            regime=prev.regime,
            regime_since=prev.regime_since,
            pending_candidate=None,
            pending_count=0,
        )
        return HysteresisStepOutput(
            asof_date=asof_date,
            candidate_regime=cand,
            regime=prev.regime,
            regime_status="OK",
            pending_candidate=None,
            pending_count=0,
            regime_since=prev.regime_since,
            positive_confirmation=pos_conf,
            transition_occurred=False,
            next_state=next_st,
        )

    # 4. Entrada rápida em ESTRESSE (2 pregões consecutivos)
    if prev.regime != "ESTRESSE" and cand == "ESTRESSE":
        new_count = (prev.pending_count + 1) if prev.pending_candidate == "ESTRESSE" else 1
        if new_count >= estresse_entry_days:
            next_st = HysteresisState(
                regime="ESTRESSE",
                regime_since=asof_date,
                pending_candidate=None,
                pending_count=0,
            )
            return HysteresisStepOutput(
                asof_date=asof_date,
                candidate_regime=cand,
                regime="ESTRESSE",
                regime_status="OK",
                pending_candidate=None,
                pending_count=0,
                regime_since=asof_date,
                positive_confirmation=pos_conf,
                transition_occurred=True,
                next_state=next_st,
            )
        next_st = HysteresisState(
            regime=prev.regime,
            regime_since=prev.regime_since,
            pending_candidate="ESTRESSE",
            pending_count=new_count,
        )
        return HysteresisStepOutput(
            asof_date=asof_date,
            candidate_regime=cand,
            regime=prev.regime,
            regime_status="OK",
            pending_candidate="ESTRESSE",
            pending_count=new_count,
            regime_since=prev.regime_since,
            positive_confirmation=pos_conf,
            transition_occurred=False,
            next_state=next_st,
        )

    # 5. Saída lenta de ESTRESSE (5 pregões consecutivos com c_t != ESTRESSE; novo regime = c_t do 5º dia)
    if prev.regime == "ESTRESSE" and cand != "ESTRESSE":
        new_count = prev.pending_count + 1
        if new_count >= estresse_exit_days:
            next_st = HysteresisState(
                regime=cand,
                regime_since=asof_date,
                pending_candidate=None,
                pending_count=0,
            )
            return HysteresisStepOutput(
                asof_date=asof_date,
                candidate_regime=cand,
                regime=cand,
                regime_status="OK",
                pending_candidate=None,
                pending_count=0,
                regime_since=asof_date,
                positive_confirmation=pos_conf,
                transition_occurred=True,
                next_state=next_st,
            )
        next_st = HysteresisState(
            regime="ESTRESSE",
            regime_since=prev.regime_since,
            pending_candidate=cand,
            pending_count=new_count,
        )
        return HysteresisStepOutput(
            asof_date=asof_date,
            candidate_regime=cand,
            regime="ESTRESSE",
            regime_status="OK",
            pending_candidate=cand,
            pending_count=new_count,
            regime_since=prev.regime_since,
            positive_confirmation=pos_conf,
            transition_occurred=False,
            next_state=next_st,
        )

    # 6. Demais trocas (5 pregões consecutivos do mesmo candidato)
    new_count = (prev.pending_count + 1) if prev.pending_candidate == cand else 1
    if new_count >= normal_entry_days:
        next_st = HysteresisState(
            regime=cand,
            regime_since=asof_date,
            pending_candidate=None,
            pending_count=0,
        )
        return HysteresisStepOutput(
            asof_date=asof_date,
            candidate_regime=cand,
            regime=cand,
            regime_status="OK",
            pending_candidate=None,
            pending_count=0,
            regime_since=asof_date,
            positive_confirmation=pos_conf,
            transition_occurred=True,
            next_state=next_st,
        )
    next_st = HysteresisState(
        regime=prev.regime,
        regime_since=prev.regime_since,
        pending_candidate=cand,
        pending_count=new_count,
    )
    return HysteresisStepOutput(
        asof_date=asof_date,
        candidate_regime=cand,
        regime=prev.regime,
        regime_status="OK",
        pending_candidate=cand,
        pending_count=new_count,
        regime_since=prev.regime_since,
        positive_confirmation=pos_conf,
        transition_occurred=False,
        next_state=next_st,
    )


def determine_in_sample_flag(
    *,
    asof_date: str,
    history_scope: str,
    has_deploy: bool,
    computed_at_utc: str,
) -> int:
    """Determina ``in_sample`` respeitando os triggers de schema (§4.1 & 004_quant_layer.sql)."""
    if history_scope.upper() != "VALIDATED":
        return 1
    if not has_deploy:
        return 1
    comp_date = date.fromisoformat(computed_at_utc[:10])
    asof_d = date.fromisoformat(asof_date)
    if comp_date > (asof_d + timedelta(days=LATE_COMPUTE_MAX_DAYS)):
        return 1
    return 0


def run_hysteresis_series(
    *,
    state_df: pd.DataFrame,
    params: Mapping[str, float],
    history_scope: str,
    preregistration_sha256: str,
    initial_state: HysteresisState | None = None,
    regime_version: str = REGIME_VERSION,
    signal_version: str = SIGNAL_VERSION,
    reliability_status: str = "PRE_VALIDACAO",
    deploy_dates_check: Mapping[str, bool] | None = None,
    computed_at_utc: str | None = None,
) -> list[dict[str, Any]]:
    """Executa a máquina de histerese sobre ``state_df`` e produz linhas prontas para ``quant_regime_daily``."""
    scope_u = history_scope.upper()
    if scope_u not in ("DESCRIPTIVE", "VALIDATED"):
        raise ValueError(f"history_scope inválido: {history_scope!r}")

    cur_state = initial_state if initial_state is not None else HysteresisState()
    ts_utc = computed_at_utc or utc_now_iso()
    rows: list[dict[str, Any]] = []

    for dt_raw, srow in state_df.iterrows():
        asof_dt = str(dt_raw)
        sv = state_row_to_dict(srow.to_dict())
        clf = evaluate_daily_candidate(sv, params)
        step = step_hysteresis(cur_state, asof_date=asof_dt, classification=clf)
        cur_state = step.next_state

        has_dep = bool(deploy_dates_check.get(asof_dt, False)) if deploy_dates_check else False
        in_sample = determine_in_sample_flag(
            asof_date=asof_dt,
            history_scope=scope_u,
            has_deploy=has_dep,
            computed_at_utc=ts_utc,
        )

        state_json = canonical_json(sv)
        semantic = {
            "asof_date": asof_dt,
            "regime_version": regime_version,
            "history_scope": scope_u,
            "candidate_regime": step.candidate_regime,
            "regime": step.regime,
            "regime_status": step.regime_status,
            "pending_candidate": step.pending_candidate,
            "pending_count": int(step.pending_count),
            "regime_since": step.regime_since,
            "positive_confirmation": int(step.positive_confirmation),
            "state_json": state_json,
            "reliability_status": reliability_status,
            "in_sample": int(in_sample),
            "signal_version": signal_version,
            "preregistration_sha256": preregistration_sha256,
            "calc_version": CALC_VERSION,
        }
        rows.append(
            {
                **semantic,
                "computed_at_utc": ts_utc,
                "row_sha256": compute_row_sha256(semantic),
            }
        )

    return rows
