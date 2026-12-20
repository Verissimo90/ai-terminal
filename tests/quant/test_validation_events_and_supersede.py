"""Testes offline de eventos E1–E5, não-sobreposição, feriados, SUPERSEDE, triggers in_sample e KS4 (AC-4C-2/4/5)."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from terminal.db import apply_migrations, get_connection, sync_config_to_db
from terminal.quant.ceiling.killswitch import _eval_ks4_on_date
from terminal.quant.cli_quant import run_quant_command
from terminal.quant.contracts import (
    CALC_VERSION,
    REGIME_VERSION,
    SIGNAL_VERSION,
    ExitCode,
    canonical_json,
    compute_row_sha256,
)
from terminal.quant.io.adapters_ro import load_universe_config
from terminal.quant.io.writer import QuantWriter
from terminal.quant.validation.events import (
    build_event_id,
    close_due_events,
    estimate_due_date,
    open_events_for_transitions,
    select_nonoverlap_greedy,
)
from terminal.quant.versioning import (
    build_prereg_spec_payload,
    compute_preregistration_sha256,
    default_regime_definitions_spec,
    register_deploy,
    register_preregistration,
)
from tests.quant.conftest import make_trading_dates

pytestmark = getattr(pytest.mark, "4C")


def _make_prereg_doc(
    *,
    regime_version: str = REGIME_VERSION,
    frozen_asof: str = "2026-12-18",
    vol_q90: float = 0.55,
) -> dict[str, Any]:
    params = [
        {"param_key": "BASE.E1", "param_value": 0.25, "source_scope": "CONSTANT", "n_obs": None, "frozen_asof": frozen_asof},
        {"param_key": "BASE.E2", "param_value": 0.25, "source_scope": "CONSTANT", "n_obs": None, "frozen_asof": frozen_asof},
        {"param_key": "BASE.E3", "param_value": 0.60, "source_scope": "DESCRIPTIVE", "n_obs": 500, "frozen_asof": frozen_asof},
        {"param_key": "BASE.E4", "param_value": 0.50, "source_scope": "DESCRIPTIVE", "n_obs": 500, "frozen_asof": frozen_asof},
        {"param_key": "BASE.E5", "param_value": 0.50, "source_scope": "CONSTANT", "n_obs": None, "frozen_asof": frozen_asof},
        {"param_key": "BR200_C.q30", "param_value": 0.50, "source_scope": "DESCRIPTIVE", "n_obs": 500, "frozen_asof": frozen_asof},
        {"param_key": "BR63_C.q30", "param_value": 0.40, "source_scope": "DESCRIPTIVE", "n_obs": 500, "frozen_asof": frozen_asof},
        {"param_key": "BR63_C.q50", "param_value": 0.60, "source_scope": "DESCRIPTIVE", "n_obs": 500, "frozen_asof": frozen_asof},
        {"param_key": "B_STALE_DAYS", "param_value": 7.0, "source_scope": "CONSTANT", "n_obs": None, "frozen_asof": frozen_asof},
        {"param_key": "CORR_C.max", "param_value": 0.90, "source_scope": "DESCRIPTIVE", "n_obs": 500, "frozen_asof": frozen_asof},
        {"param_key": "CORR_C.q50", "param_value": 0.50, "source_scope": "DESCRIPTIVE", "n_obs": 500, "frozen_asof": frozen_asof},
        {"param_key": "CORR_C.q80", "param_value": 0.70, "source_scope": "DESCRIPTIVE", "n_obs": 500, "frozen_asof": frozen_asof},
        {"param_key": "C_MIN_ASSETS_CAP", "param_value": 2.0, "source_scope": "CONSTANT", "n_obs": None, "frozen_asof": frozen_asof},
        {"param_key": "C_MIN_ASSET_RATIO", "param_value": 0.6, "source_scope": "CONSTANT", "n_obs": None, "frozen_asof": frozen_asof},
        {"param_key": "C_MIN_BASKETS", "param_value": 9.0, "source_scope": "CONSTANT", "n_obs": None, "frozen_asof": frozen_asof},
        {"param_key": "C_MIN_CENTRAL", "param_value": 4.0, "source_scope": "CONSTANT", "n_obs": None, "frozen_asof": frozen_asof},
        {"param_key": "C_MIN_WINDOW_COV", "param_value": 0.9, "source_scope": "CONSTANT", "n_obs": None, "frozen_asof": frozen_asof},
        {"param_key": "DEPTH_C.q50", "param_value": 0.10, "source_scope": "DESCRIPTIVE", "n_obs": 500, "frozen_asof": frozen_asof},
        {"param_key": "DEPTH_C.q80", "param_value": 0.20, "source_scope": "DESCRIPTIVE", "n_obs": 500, "frozen_asof": frozen_asof},
        {"param_key": "DISP63.max", "param_value": 0.45, "source_scope": "DESCRIPTIVE", "n_obs": 500, "frozen_asof": frozen_asof},
        {"param_key": "DISP63.q80", "param_value": 0.22, "source_scope": "DESCRIPTIVE", "n_obs": 500, "frozen_asof": frozen_asof},
        {"param_key": "FWDMDD21_CEW.q25", "param_value": -0.08, "source_scope": "DESCRIPTIVE", "n_obs": 500, "frozen_asof": frozen_asof},
        {"param_key": "FWDMDD21_CEW.q50", "param_value": -0.03, "source_scope": "DESCRIPTIVE", "n_obs": 500, "frozen_asof": frozen_asof},
        {"param_key": "FWDVOL21_CEW.q50", "param_value": 0.20, "source_scope": "DESCRIPTIVE", "n_obs": 500, "frozen_asof": frozen_asof},
        {"param_key": "FWDVOL21_CEW.q75", "param_value": 0.30, "source_scope": "DESCRIPTIVE", "n_obs": 500, "frozen_asof": frozen_asof},
        {"param_key": "KS_REARM_CLEAN_DAYS", "param_value": 10.0, "source_scope": "CONSTANT", "n_obs": None, "frozen_asof": frozen_asof},
        {"param_key": "LATE_COMPUTE_MAX_DAYS", "param_value": 5.0, "source_scope": "CONSTANT", "n_obs": None, "frozen_asof": frozen_asof},
        {"param_key": "MIN_ELIGIBLE_N", "param_value": 252.0, "source_scope": "CONSTANT", "n_obs": None, "frozen_asof": frozen_asof},
        {"param_key": "SPREAD63.q80", "param_value": 0.08, "source_scope": "DESCRIPTIVE", "n_obs": 500, "frozen_asof": frozen_asof},
        {"param_key": "VOL_C.max", "param_value": 0.85, "source_scope": "DESCRIPTIVE", "n_obs": 500, "frozen_asof": frozen_asof},
        {"param_key": "VOL_C.q70", "param_value": 0.40, "source_scope": "DESCRIPTIVE", "n_obs": 500, "frozen_asof": frozen_asof},
        {"param_key": "VOL_C.q90", "param_value": vol_q90, "source_scope": "DESCRIPTIVE", "n_obs": 500, "frozen_asof": frozen_asof},
        {"param_key": "WILSON_Z_95", "param_value": 1.959964, "source_scope": "CONSTANT", "n_obs": None, "frozen_asof": frozen_asof},
    ]
    spec = build_prereg_spec_payload(
        regime_version=regime_version,
        signal_version=SIGNAL_VERSION,
        frozen_asof=frozen_asof,
        regime_definitions=default_regime_definitions_spec(),
        quant_param_frozen=params,
    )
    return {
        "preregistration_sha256": compute_preregistration_sha256(spec),
        "spec": spec,
    }


def _create_empty_quant_db(tmp_path: Path, name: str = "events_test.db") -> tuple[Path, dict[str, Any]]:
    db_path = tmp_path / name
    conn = get_connection(db_path)
    apply_migrations(conn)
    sync_config_to_db(conn)
    conn.close()

    doc = _make_prereg_doc()
    with QuantWriter.open(db_path, verify_schema=True) as writer:
        register_preregistration(writer, doc, tag="prereg-v1")
    return db_path, doc


def test_nonoverlap_greedy_h_minus_1_vs_h() -> None:
    """AC-4C-2: eventos a h-1 pregões são rejeitados e a h pregões são aceitos na seleção greedy."""
    cal = make_trading_dates("2027-01-04", "2027-06-30")
    spx_pos = {d: i for i, d in enumerate(cal)}

    events = [
        {"event_id": "e1_0", "event_type": "E1_ESTRESSE", "regime_version": "regime-v1", "open_date": cal[0], "horizon_h": 21, "in_sample": 0},
        {"event_id": "e1_20", "event_type": "E1_ESTRESSE", "regime_version": "regime-v1", "open_date": cal[20], "horizon_h": 21, "in_sample": 0},
        {"event_id": "e1_21", "event_type": "E1_ESTRESSE", "regime_version": "regime-v1", "open_date": cal[21], "horizon_h": 21, "in_sample": 0},
        {"event_id": "e3_0", "event_type": "E3_ROTACAO", "regime_version": "regime-v1", "open_date": cal[0], "horizon_h": 63, "in_sample": 0},
        {"event_id": "e3_62", "event_type": "E3_ROTACAO", "regime_version": "regime-v1", "open_date": cal[62], "horizon_h": 63, "in_sample": 0},
        {"event_id": "e3_63", "event_type": "E3_ROTACAO", "regime_version": "regime-v1", "open_date": cal[63], "horizon_h": 63, "in_sample": 0},
    ]

    decisions = select_nonoverlap_greedy(events, spx_pos)
    assert decisions["e1_0"] == (1, None)
    assert decisions["e1_20"] == (0, "e1_0")
    assert decisions["e1_21"] == (1, None)

    assert decisions["e3_0"] == (1, None)
    assert decisions["e3_62"] == (0, "e3_0")
    assert decisions["e3_63"] == (1, None)


def test_event_close_uses_real_spx_trading_day_with_holiday_and_grace_period(tmp_path: Path) -> None:
    """AC-4C-2: fechamento no h-ésimo pregão real do SPX com feriado deslocando due_date_est + espera de +5 pregões."""
    db_path, doc = _create_empty_quant_db(tmp_path, "holiday_events.db")
    sha = doc["preregistration_sha256"]
    params = {p["param_key"]: float(p["param_value"]) for p in doc["spec"]["quant_param_frozen"]}

    # Constrói calendário SPX removendo 2 feriados dentro dos 21 pregões após open_date
    raw_cal = make_trading_dates("2027-01-04", "2027-05-01")
    open_dt = raw_cal[0]  # 2027-01-04
    due_est = estimate_due_date(open_dt, 21)
    # Remove dois dias úteis (feriados simulados) no meio da janela
    cal_with_holidays = [d for i, d in enumerate(raw_cal) if i not in (5, 10)]
    real_21st_day = cal_with_holidays[21]
    assert real_21st_day > due_est  # feriado deslocou o h-ésimo pregão real para depois de due_date_est

    with QuantWriter.open(db_path, verify_schema=True) as writer:
        register_deploy(writer, tag="quant-v1", deploy_date="2027-01-01")
        # Evento 1: E1_ESTRESSE com alta vol (confirmado) no 21º pregão real
        ev1_id = build_event_id(REGIME_VERSION, "E1_ESTRESSE", open_dt)
        # Evento 2: E2_DETERIORACAO sem dados na janela -> espera +5 pregões -> INCONCLUSIVO
        ev2_open = cal_with_holidays[2]
        ev2_id = build_event_id(REGIME_VERSION, "E2_DETERIORACAO", ev2_open)
        writer.insert_rows_idempotent(
            "quant_event",
            [
                {
                    "event_id": ev1_id,
                    "event_type": "E1_ESTRESSE",
                    "regime_version": REGIME_VERSION,
                    "signal_version": SIGNAL_VERSION,
                    "preregistration_sha256": sha,
                    "open_date": open_dt,
                    "horizon_h": 21,
                    "due_date_est": due_est,
                    "in_sample": 0,
                    "context_json": "{}",
                    "computed_at_utc": f"{open_dt}T22:00:00Z",
                },
                {
                    "event_id": ev2_id,
                    "event_type": "E2_DETERIORACAO",
                    "regime_version": REGIME_VERSION,
                    "signal_version": SIGNAL_VERSION,
                    "preregistration_sha256": sha,
                    "open_date": ev2_open,
                    "horizon_h": 21,
                    "due_date_est": estimate_due_date(ev2_open, 21),
                    "in_sample": 0,
                    "context_json": "{}",
                    "computed_at_utc": f"{ev2_open}T22:00:00Z",
                },
            ],
            pk_cols=["event_id"],
            check_sha256=False,
        )

        # Série CEW com alta volatilidade nos dias 1..21 (~45% a.a. >= q75=0.30) e NaN em dias 18..28 para falhar ev2
        cew_vals = np.array([0.03 if i % 2 == 0 else -0.025 for i in range(len(cal_with_holidays))], dtype=float)
        cew_s = pd.Series(cew_vals, index=cal_with_holidays)
        rsp_s = pd.Series(np.zeros(len(cal_with_holidays)), index=cal_with_holidays)
        empty_r63 = pd.DataFrame(index=cal_with_holidays)

        # Em due_est (que é antes do 21º pregão real): ev1 NÃO fecha ainda!
        asof_before = cal_with_holidays[20]
        out_before = close_due_events(
            writer,
            asof_date=asof_before,
            calendar=cal_with_holidays,
            cew_returns=cew_s,
            rsp_returns=rsp_s,
            ret63_df=empty_r63,
            frozen_params=params,
        )
        assert out_before["closed_candidates"] == 0

        # No 21º pregão real (real_21st_day > due_est): ev1 fecha com close_date == real_21st_day e CONFIRMADO!
        out_due = close_due_events(
            writer,
            asof_date=real_21st_day,
            calendar=cal_with_holidays,
            cew_returns=cew_s,
            rsp_returns=rsp_s,
            ret63_df=empty_r63,
            frozen_params=params,
        )
        assert out_due["closed_candidates"] == 1
        assert out_due["outcomes"][0]["event_id"] == ev1_id
        assert out_due["outcomes"][0]["close_date"] == real_21st_day
        assert out_due["outcomes"][0]["outcome"] == "CONFIRMADO"
        assert out_due["outcomes"][0]["counted_nonoverlap"] == 1

        # Agora simula dados faltantes na janela de ev2 (dias 2..23 -> coloca NaN em 5 dias)
        cew_missing = cew_s.copy()
        cew_missing.iloc[15:21] = np.nan
        # Em pos_due + 4 (4 pregões de atraso): ainda aguarda (não fecha!)
        out_wait = close_due_events(
            writer,
            asof_date=cal_with_holidays[2 + 21 + 4],
            calendar=cal_with_holidays,
            cew_returns=cew_missing,
            rsp_returns=rsp_s,
            ret63_df=empty_r63,
            frozen_params=params,
        )
        assert out_wait["closed_candidates"] == 0
        assert ev2_id in out_wait["waiting_missing_data"]

        # Em pos_due + 5 (5 pregões após vencimento): fecha como INCONCLUSIVO com metric_value NULL!
        out_timeout = close_due_events(
            writer,
            asof_date=cal_with_holidays[2 + 21 + 5],
            calendar=cal_with_holidays,
            cew_returns=cew_missing,
            rsp_returns=rsp_s,
            ret63_df=empty_r63,
            frozen_params=params,
        )
        assert out_timeout["closed_candidates"] == 1
        assert out_timeout["outcomes"][0]["event_id"] == ev2_id
        assert out_timeout["outcomes"][0]["outcome"] == "INCONCLUSIVO"
        assert out_timeout["outcomes"][0]["metric_value"] is None
        assert out_timeout["outcomes"][0]["close_date"] == cal_with_holidays[2 + 21 + 5]


def test_supersede_invalidates_pending_and_preserves_closed_immutable(tmp_path: Path) -> None:
    """AC-4C-4: SUPERSEDE fecha pendentes como INVALIDADO_POR_VERSAO e mantém fechados bit-a-bit imutáveis."""
    db_path, doc_v1 = _create_empty_quant_db(tmp_path, "supersede.db")
    sha_v1 = doc_v1["preregistration_sha256"]

    with QuantWriter.open(db_path, verify_schema=True) as writer:
        # Insere 1 evento fechado e 1 pendente na v1
        ev_closed = build_event_id("regime-v1", "E1_ESTRESSE", "2026-10-01")
        ev_pending = build_event_id("regime-v1", "E2_DETERIORACAO", "2026-12-10")
        writer.insert_rows_idempotent(
            "quant_event",
            [
                {
                    "event_id": ev_closed,
                    "event_type": "E1_ESTRESSE",
                    "regime_version": "regime-v1",
                    "signal_version": SIGNAL_VERSION,
                    "preregistration_sha256": sha_v1,
                    "open_date": "2026-10-01",
                    "horizon_h": 21,
                    "due_date_est": "2026-10-30",
                    "in_sample": 1,
                    "context_json": "{}",
                    "computed_at_utc": "2026-10-01T22:00:00Z",
                },
                {
                    "event_id": ev_pending,
                    "event_type": "E2_DETERIORACAO",
                    "regime_version": "regime-v1",
                    "signal_version": SIGNAL_VERSION,
                    "preregistration_sha256": sha_v1,
                    "open_date": "2026-12-10",
                    "horizon_h": 21,
                    "due_date_est": "2027-01-08",
                    "in_sample": 1,
                    "context_json": "{}",
                    "computed_at_utc": "2026-12-10T22:00:00Z",
                },
            ],
            pk_cols=["event_id"],
            check_sha256=False,
        )
        writer.insert_rows_idempotent(
            "quant_event_outcome",
            [
                {
                    "event_id": ev_closed,
                    "close_date": "2026-10-30",
                    "outcome": "CONFIRMADO",
                    "metric_name": "FWD_VOL21",
                    "metric_value": 0.42,
                    "counted_nonoverlap": 1,
                    "overlap_with_event_id": None,
                    "superseded_by_sha256": None,
                    "computed_at_utc": "2026-10-30T22:00:00Z",
                }
            ],
            pk_cols=["event_id"],
            check_sha256=False,
        )

        # Captura hash bit-a-bit do evento fechado ANTES do SUPERSEDE
        closed_before = dict(
            writer.conn.execute("SELECT * FROM quant_event_outcome WHERE event_id = ?", (ev_closed,)).fetchone()
        )
        hash_before = hashlib.sha256(canonical_json(closed_before).encode("utf-8")).hexdigest()

        # Registra nova versão regime-v2 com SUPERSEDE
        doc_v2 = _make_prereg_doc(regime_version="regime-v2", frozen_asof="2026-12-18", vol_q90=0.58)
        sha_v2 = doc_v2["preregistration_sha256"]
        assert sha_v2 != sha_v1

        sup_res = register_preregistration(
            writer,
            doc_v2,
            tag="prereg-v2",
            supersedes_sha256=sha_v1,
        )
        assert ev_pending in sup_res["invalidated_pending_events"]

        # Verifica linha SUPERSEDE em preregistration_log
        sup_log = writer.conn.execute(
            "SELECT * FROM preregistration_log WHERE entry_type = 'SUPERSEDE' AND regime_version = 'regime-v2'"
        ).fetchone()
        assert sup_log is not None
        assert str(sup_log["supersedes_sha256"]) == sha_v1

        # Verifica evento pendente marcado como INVALIDADO_POR_VERSAO
        pending_out = dict(
            writer.conn.execute("SELECT * FROM quant_event_outcome WHERE event_id = ?", (ev_pending,)).fetchone()
        )
        assert pending_out["outcome"] == "INVALIDADO_POR_VERSAO"
        assert int(pending_out["counted_nonoverlap"]) == 0
        assert str(pending_out["superseded_by_sha256"]) == sha_v2

        # Verifica evento já fechado bit-a-bit idêntico
        closed_after = dict(
            writer.conn.execute("SELECT * FROM quant_event_outcome WHERE event_id = ?", (ev_closed,)).fetchone()
        )
        hash_after = hashlib.sha256(canonical_json(closed_after).encode("utf-8")).hexdigest()
        assert hash_before == hash_after


def test_insample_triggers_before_deploy_and_late_compute_after_deploy(tmp_path: Path) -> None:
    """AC-4C-5: triggers rejeitam in_sample=0 antes de DEPLOY e com computed_at_utc > asof + 5 dias após DEPLOY."""
    db_path, doc = _create_empty_quant_db(tmp_path, "triggers_insample.db")
    sha = doc["preregistration_sha256"]

    with QuantWriter.open(db_path, verify_schema=True) as writer:
        # 1. Antes de DEPLOY: in_sample=0 em quant_regime_daily, quant_decision_daily e quant_event deve ser rejeitado
        reg_row = {
            "asof_date": "2027-01-05",
            "regime_version": REGIME_VERSION,
            "history_scope": "VALIDATED",
            "candidate_regime": "EXPANSAO",
            "regime": "EXPANSAO",
            "regime_status": "OK",
            "pending_candidate": None,
            "pending_count": 0,
            "regime_since": "2027-01-05",
            "positive_confirmation": 1,
            "state_json": "{}",
            "reliability_status": "PRE_VALIDACAO",
            "in_sample": 0,
            "signal_version": SIGNAL_VERSION,
            "preregistration_sha256": sha,
            "calc_version": CALC_VERSION,
            "computed_at_utc": "2027-01-06T12:00:00Z",
            "row_sha256": compute_row_sha256({"k": "reg1"}),
        }
        with pytest.raises(sqlite3.IntegrityError, match="DEPLOY"):
            writer.insert_rows_idempotent("quant_regime_daily", [reg_row], pk_cols=["asof_date", "regime_version", "history_scope"])

        dec_row = {
            "asof_date": "2027-01-05",
            "regime_version": REGIME_VERSION,
            "mode": "DIAGNOSTICO_COM_TETO",
            "ceiling_final": "REDUZIDA",
            "ceiling_regime": "PLENA",
            "ceiling_b": "REDUZIDA",
            "ceiling_data": "PLENA",
            "ceiling_killswitch": "PLENA",
            "ks_active": 0,
            "tese_geral": "INCOMPLETO",
            "n_pilares_sem_cob": 1,
            "n_regras_sem_cob": 1,
            "b_data_ref": "2027-01-05",
            "b_stale": 0,
            "justification_json": "{}",
            "invalidation_condition": "teste",
            "costs_modeled": 0,
            "in_sample": 0,
            "signal_version": SIGNAL_VERSION,
            "preregistration_sha256": sha,
            "calc_version": CALC_VERSION,
            "computed_at_utc": "2027-01-06T12:00:00Z",
            "row_sha256": compute_row_sha256({"k": "dec1"}),
        }
        with pytest.raises(sqlite3.IntegrityError, match="DEPLOY"):
            writer.insert_rows_idempotent("quant_decision_daily", [dec_row], pk_cols=["asof_date", "regime_version"])

        ev_row = {
            "event_id": build_event_id(REGIME_VERSION, "E1_ESTRESSE", "2027-01-05"),
            "event_type": "E1_ESTRESSE",
            "regime_version": REGIME_VERSION,
            "signal_version": SIGNAL_VERSION,
            "preregistration_sha256": sha,
            "open_date": "2027-01-05",
            "horizon_h": 21,
            "due_date_est": "2027-02-03",
            "in_sample": 0,
            "context_json": "{}",
            "computed_at_utc": "2027-01-06T12:00:00Z",
        }
        with pytest.raises(sqlite3.IntegrityError, match="DEPLOY"):
            writer.insert_rows_idempotent("quant_event", [ev_row], pk_cols=["event_id"], check_sha256=False)

    # 2. Executa quant deploy via CLI offline na fixture (NÃO no DB real!)
    code_dep, env_dep = run_quant_command(
        argparse.Namespace(
            quant_command="deploy",
            db=db_path,
            tag="quant-v1",
            date="2027-01-04",
            dry_run=False,
            run_id=None,
            git_commit="deadbeef",
            notes="offline fixture deploy",
        )
    )
    assert code_dep == int(ExitCode.OK)
    assert env_dep["result"]["entry_type"] == "DEPLOY"
    assert env_dep["result"]["deploy_date"] == "2027-01-04"

    with QuantWriter.open(db_path, verify_schema=True) as writer:
        # 3. Após DEPLOY, dentro de +5 dias corridos (2027-01-10 = 2027-01-05 + 5d) => aceito como in_sample = 0
        reg_ok = {**reg_row, "computed_at_utc": "2027-01-10T23:59:59Z"}
        w_ok, _ = writer.insert_rows_idempotent("quant_regime_daily", [reg_ok], pk_cols=["asof_date", "regime_version", "history_scope"])
        assert w_ok == 1

        ev_ok = {**ev_row, "computed_at_utc": "2027-01-10T23:59:59Z"}
        w_ev, _ = writer.insert_rows_idempotent("quant_event", [ev_ok], pk_cols=["event_id"], check_sha256=False)
        assert w_ev == 1

        # 4. Após DEPLOY, atraso > +5 dias corridos (2027-01-12 = 2027-01-06 + 6d) => rejeitado como in_sample = 0!
        reg_late = {
            **reg_row,
            "asof_date": "2027-01-06",
            "regime_since": "2027-01-06",
            "computed_at_utc": "2027-01-12T00:00:01Z",
            "row_sha256": compute_row_sha256({"k": "reg_late"}),
        }
        with pytest.raises(sqlite3.IntegrityError, match="calculo tardio"):
            writer.insert_rows_idempotent("quant_regime_daily", [reg_late], pk_cols=["asof_date", "regime_version", "history_scope"])

        ev_late = {
            **ev_row,
            "event_id": build_event_id(REGIME_VERSION, "E2_DETERIORACAO", "2027-01-06"),
            "event_type": "E2_DETERIORACAO",
            "open_date": "2027-01-06",
            "computed_at_utc": "2027-01-12T00:00:01Z",
        }
        with pytest.raises(sqlite3.IntegrityError, match="calculo tardio"):
            writer.insert_rows_idempotent("quant_event", [ev_late], pk_cols=["event_id"], check_sha256=False)


def test_ks4_integration_with_real_events_and_e5_positive_confirmation(tmp_path: Path) -> None:
    """Valida abertura de E5 somente com positive_confirmation=1 e KS4 com 3 últimos alarmes E1/E2 INVALIDADO."""
    db_path, doc = _create_empty_quant_db(tmp_path, "ks4_and_e5.db")
    sha = doc["preregistration_sha256"]

    with QuantWriter.open(db_path, verify_schema=True) as writer:
        # Insere transições de regime: INICIAL, EXPANSAO sem conf (pos=0), EXPANSAO com conf (pos=1)
        reg_rows = [
            ("2026-09-01", "ROTACAO_DISPERSAO", "INICIAL", "2026-09-01", 0),
            ("2026-09-10", "EXPANSAO", "OK", "2026-09-10", 0),
            ("2026-09-20", "EXPANSAO", "OK", "2026-09-20", 1),
        ]
        for dt, reg, rstat, rsince, pconf in reg_rows:
            sem = {
                "asof_date": dt,
                "regime_version": REGIME_VERSION,
                "history_scope": "VALIDATED",
                "candidate_regime": reg,
                "regime": reg,
                "regime_status": rstat,
                "pending_candidate": None,
                "pending_count": 0,
                "regime_since": rsince,
                "positive_confirmation": pconf,
                "state_json": "{}",
                "reliability_status": "PRE_VALIDACAO",
                "in_sample": 1,
                "signal_version": SIGNAL_VERSION,
                "preregistration_sha256": sha,
                "calc_version": CALC_VERSION,
            }
            writer.insert_rows_idempotent(
                "quant_regime_daily",
                [{**sem, "computed_at_utc": f"{dt}T22:00:00Z", "row_sha256": compute_row_sha256(sem)}],
                pk_cols=["asof_date", "regime_version", "history_scope"],
            )

        opened = open_events_for_transitions(
            writer,
            asof_date="2026-09-20",
            regime_version=REGIME_VERSION,
            signal_version=SIGNAL_VERSION,
            preregistration_sha256=sha,
            backfill_from="2026-09-01",
            history_scope="VALIDATED",
        )
        # Apenas 2026-09-20 (E5 com positive_confirmation=1) deve abrir; INICIAL e pos=0 ficam fora
        assert opened["opened_candidates"] == 1
        assert opened["events"][0]["event_type"] == "E5_EXPANSAO"
        assert opened["events"][0]["open_date"] == "2026-09-20"
        assert "2026-09-10" in opened["skipped_unconfirmed_e5_dates"]

        # Registra DEPLOY antes dos 4 alarmes fechados OOS (in_sample=0, counted_nonoverlap=1)
        writer.insert_rows_idempotent(
            "preregistration_log",
            [
                {
                    "entry_type": "DEPLOY",
                    "tag": "deploy-ks4-v1",
                    "regime_version": REGIME_VERSION,
                    "signal_version": SIGNAL_VERSION,
                    "preregistration_sha256": sha,
                    "supersedes_sha256": None,
                    "deploy_date": "2026-08-01",
                    "frozen_asof": "2026-12-18",
                    "git_commit": None,
                    "created_at_utc": "2026-08-01T00:00:00Z",
                    "notes": "Deploy OOS para teste KS4",
                }
            ],
            pk_cols=["entry_type", "tag", "preregistration_sha256"],
            check_sha256=False,
        )

        # Popula 4 alarmes fechados OOS E1/E2: 1 INCONCLUSIVO recente + 3 INVALIDADO -> KS4 deve disparar!
        alarms = [
            ("E1_ESTRESSE", "2026-08-03", "2026-09-01", "INVALIDADO", 0.15),
            ("E2_DETERIORACAO", "2026-09-02", "2026-10-01", "INVALIDADO", -0.01),
            ("E1_ESTRESSE", "2026-10-02", "2026-11-02", "INVALIDADO", 0.14),
            ("E2_DETERIORACAO", "2026-11-03", "2026-12-03", "INCONCLUSIVO", -0.05),
        ]
        for et, od, cd, outc, mval in alarms:
            eid = build_event_id(REGIME_VERSION, et, od)
            writer.insert_rows_idempotent(
                "quant_event",
                [
                    {
                        "event_id": eid,
                        "event_type": et,
                        "regime_version": REGIME_VERSION,
                        "signal_version": SIGNAL_VERSION,
                        "preregistration_sha256": sha,
                        "open_date": od,
                        "horizon_h": 21,
                        "due_date_est": cd,
                        "in_sample": 0,
                        "context_json": "{}",
                        "computed_at_utc": f"{od}T22:00:00Z",
                    }
                ],
                pk_cols=["event_id"],
                check_sha256=False,
            )
            writer.insert_rows_idempotent(
                "quant_event_outcome",
                [
                    {
                        "event_id": eid,
                        "close_date": cd,
                        "outcome": outc,
                        "metric_name": "FWD_VOL21" if et == "E1_ESTRESSE" else "FWD_MDD21",
                        "metric_value": mval,
                        "counted_nonoverlap": 1,
                        "overlap_with_event_id": None,
                        "superseded_by_sha256": None,
                        "computed_at_utc": f"{cd}T22:00:00Z",
                    }
                ],
                pk_cols=["event_id"],
                check_sha256=False,
            )

        ks4_ev = _eval_ks4_on_date(writer.conn, target_date="2026-12-18", regime_version=REGIME_VERSION)
        assert ks4_ev.condition_true is True
        assert ks4_ev.detail["n_closed_alarms_checked"] == 3
