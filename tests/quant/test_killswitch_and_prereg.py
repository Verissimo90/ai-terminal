"""Testes offline do Bloco 4B — Kill-switch KS1–KS6 (AC-4B-4), pré-registro/KS5 (AC-4B-5) e Regressão (AC-4B-8)."""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from terminal.db import DEFAULT_MIGRATIONS_DIR, PROJECT_ROOT, apply_migrations, get_connection, sync_config_to_db
from terminal.quant.cli_quant import run_quant_command
from terminal.quant.contracts import (
    FROZEN_EVENT_PARAM_KEYS,
    FROZEN_REGIME_PARAM_KEYS,
    PREREG_CONSTANT_PARAMS,
    REGIME_VERSION,
    SIGNAL_VERSION,
    ExitCode,
)
from terminal.quant.io.adapters_ro import (
    compute_anchor_layer_b_hashes,
    compute_pit_hash,
    compute_table_hash,
    load_active_ks_triggers,
    load_layer_a_calendar,
    load_universe_config,
    open_ro_connection,
)
from tests.quant.conftest import FakeYF, make_trading_dates

pytestmark = getattr(pytest.mark, "4B")

GOLDEN_DIR = PROJECT_ROOT / "tests" / "quant" / "golden"


def _ns(**kwargs: object) -> argparse.Namespace:
    defaults = {
        "db": None,
        "asof": None,
        "dry_run": False,
        "run_id": None,
        "start": "2021-12-01",
        "end": None,
        "tickers": "all",
        "max_calls": 12,
        "rebase": False,
        "scope": "validated",
        "basket": None,
        "file": None,
        "tag": "prereg-v1",
        "generate": False,
        "supersedes": None,
        "notes": None,
        "backfill_from": None,
        "rearm": None,
        "reason": None,
        "anchor": "2026-12-19",
        "golden_dir": None,
        "migrations_dir": DEFAULT_MIGRATIONS_DIR,
    }
    defaults.update(kwargs)
    return argparse.Namespace(**defaults)


@pytest.fixture(scope="module")
def _module_ready_synth_template(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """Constrói uma única vez o DB sintético pronto (collect + coverage + prereg + regime + Camada B)."""
    base_dir = tmp_path_factory.mktemp("quant_4b_template")
    db_path = base_dir / "quant_4b_base.db"
    conn = get_connection(db_path)
    apply_migrations(conn)
    sync_config_to_db(conn)

    universe = load_universe_config()
    all_dates = make_trading_dates("2021-12-01", "2026-12-18")
    validated_start = "2025-08-11"
    validated_dates = [d for d in all_dates if d >= validated_start]
    asof = validated_dates[-1]

    sym_to_can = {sym: can for can, sym in universe.yf_symbol_map.items()}
    fake_yf = FakeYF(
        all_dates=all_dates,
        symbol_to_canonical=sym_to_can,
        seed=20261219,
        short_counts={"CRWV": 251, "GEV": 252},
    )

    rows_to_insert: list[tuple[Any, ...]] = []
    for can in universe.all_tickers:
        s = fake_yf.get_canonical_series(can)
        for dt in validated_dates:
            if dt in s.index:
                px = float(s.loc[dt])
                rows_to_insert.append(
                    (can, dt, "YFINANCE", px, px, px, px, 1.0, 1_000_000.0, "USD", None, "2026-12-19T00:00:00Z")
                )

    conn.executemany(
        """
        INSERT OR IGNORE INTO precos_diarios (
            ticker, data_pregao, fonte, open_bruto, high_bruto, low_bruto,
            close_bruto, fator_ajuste, volume, moeda, run_id, coletado_em
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows_to_insert,
    )
    conn.commit()
    conn.close()

    prereg_file = base_dir / "prereg_v1.json"

    c_col, _ = run_quant_command(
        _ns(quant_command="collect", db=db_path, start="2021-12-01", end=asof, max_calls=12),
        downloader=fake_yf,
    )
    assert c_col == int(ExitCode.OK)

    c_cov, _ = run_quant_command(_ns(quant_command="coverage", db=db_path, asof=asof))
    assert c_cov == int(ExitCode.OK)

    c_pre, env_pre = run_quant_command(
        _ns(quant_command="preregister", db=db_path, file=prereg_file, tag="prereg-v1", generate=True, asof=asof)
    )
    assert c_pre == int(ExitCode.OK), f"preregister falhou: {env_pre}"

    c_reg, env_reg = run_quant_command(
        _ns(
            quant_command="regime",
            db=db_path,
            asof=asof,
            backfill_from=validated_start,
            scope="validated",
        )
    )
    assert c_reg == int(ExitCode.OK), f"regime falhou: {env_reg}"

    # Insere snapshot Camada B limpo (DE_PE, cobertura plena P2-P4 e F1-F3) no asof
    conn = get_connection(db_path)
    try:
        conn.executemany(
            """
            INSERT INTO pilares_semaforo (pilar_id, periodo_referencia, data_ref, estado, cobertura_ok)
            VALUES (?, '2026Q3', ?, 'VERDE', 1)
            """,
            [("P2", asof), ("P3", asof), ("P4", asof)],
        )
        conn.executemany(
            """
            INSERT INTO falseabilidade_estado (condicao_id, periodo_referencia, data_ref, estado, cobertura_ok)
            VALUES (?, '2026Q3', ?, ?, 1)
            """,
            [("F1", asof, "NORMAL"), ("F2", asof, "NORMAL"), ("F3", asof, "NORMAL"), ("TESE_GERAL", asof, "DE_PE")],
        )
        conn.executemany(
            """
            INSERT INTO sinais_compostos_estado (sinal_id, variante, periodo_referencia, data_ref, estado, cobertura_ok)
            VALUES (?, ?, '2026Q3', ?, ?, 1)
            """,
            [("S1", None, asof, "DISPARADO"), ("S2", None, asof, "DISPARADO"), ("S4", None, asof, "ALERTA")],
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "db_path": db_path,
        "universe": universe,
        "asof": asof,
        "prereg_file": prereg_file,
        "prereg_sha": env_pre["preregistration_sha256"],
        "validated_dates": validated_dates,
    }


@pytest.fixture
def ready_4b_db(_module_ready_synth_template: dict[str, Any], tmp_path: Path) -> dict[str, Any]:
    """Cópia isolada e rápida do DB sintético pronto para cada teste de KS/prereg."""
    dst_db = tmp_path / "quant_4b.db"
    dst_prereg = tmp_path / "prereg_v1.json"
    shutil.copy2(_module_ready_synth_template["db_path"], dst_db)
    shutil.copy2(_module_ready_synth_template["prereg_file"], dst_prereg)
    return {
        **_module_ready_synth_template,
        "db_path": dst_db,
        "prereg_file": dst_prereg,
    }


def _assert_ceiling_suspended_by_ks(db_path: Path, asof: str, expected_trigger: str) -> None:
    c_ceil, env_ceil = run_quant_command(_ns(quant_command="ceiling", db=db_path, asof=asof))
    assert c_ceil == int(ExitCode.KILLSWITCH), f"Esperado exit 6 em ceiling, obtido {c_ceil}: {env_ceil}"
    res = env_ceil["result"]
    assert res["ceiling_final"] == "SUSPENSA"
    assert res["ceiling_killswitch"] == "SUSPENSA"
    assert res["mode"] == "SOMENTE_DIAGNOSTICO"
    assert res["ks_active"] == 1
    assert res["costs_modeled"] == 0
    assert expected_trigger in res["justification"]["ks_triggers"]


def test_preregister_freezes_all_33_params_and_is_idempotent(ready_4b_db: dict[str, Any]) -> None:
    """Valida congelamento completo (14 regime + 9 eventos + 10 constantes) e idempotência."""
    info = ready_4b_db
    db_path = info["db_path"]
    prereg_file = info["prereg_file"]
    sha = info["prereg_sha"]

    assert isinstance(sha, str) and len(sha) == 64

    ro = open_ro_connection(db_path)
    try:
        param_rows = ro.execute(
            "SELECT param_key, source_scope, n_obs, preregistration_sha256 FROM quant_param_frozen WHERE regime_version = ?",
            (REGIME_VERSION,),
        ).fetchall()
        keys = {str(r["param_key"]) for r in param_rows}
        expected_keys = (
            set(FROZEN_REGIME_PARAM_KEYS)
            | set(FROZEN_EVENT_PARAM_KEYS)
            | set(PREREG_CONSTANT_PARAMS.keys())
        )
        assert keys == expected_keys
        assert len(keys) == 33
        for r in param_rows:
            assert str(r["preregistration_sha256"]) == sha
            if str(r["source_scope"]) == "DESCRIPTIVE":
                assert int(r["n_obs"]) >= 250
    finally:
        ro.close()

    # 2ª execução de preregister (idempotente -> 0 linhas inseridas)
    c_pre2, env_pre2 = run_quant_command(
        _ns(quant_command="preregister", db=db_path, file=prereg_file, tag="prereg-v1")
    )
    assert c_pre2 == int(ExitCode.OK)
    assert env_pre2["rows_written"] == {}
    assert env_pre2["rows_skipped_idempotent"] == 1 + 5 + 33


def test_ks1_ingestao_trip_and_rearm_rules_ac_4b_4(ready_4b_db: dict[str, Any]) -> None:
    """AC-4B-4 (KS1): disparo por >= 20% ativos sem close, bloqueio de rearme < 10d e rearme após >= 10d limpos."""
    info = ready_4b_db
    db_path = info["db_path"]
    val_dates = info["validated_dates"]
    trip_date = val_dates[-15]
    early_rearm_date = val_dates[-8]  # apenas 7 pregões após trip_date (< 10)
    valid_rearm_date = val_dates[-1]  # 14 pregões após trip_date (>= 10, todos limpos)

    # Remove close de 9 ativos (>= 8 = 20% de 40) apenas em trip_date (fixture temporária)
    conn = get_connection(db_path)
    try:
        conn.execute("DROP TRIGGER IF EXISTS trg_precos_diarios_no_delete")
        tickers_9 = info["universe"].asset_tickers[:9]
        conn.executemany(
            "DELETE FROM precos_diarios WHERE ticker = ? AND data_pregao = ?",
            [(t, trip_date) for t in tickers_9],
        )
        conn.commit()
    finally:
        conn.close()

    c_ks, env_ks = run_quant_command(_ns(quant_command="killswitch", db=db_path, asof=trip_date))
    assert c_ks == int(ExitCode.KILLSWITCH)
    assert "KS1_INGESTAO" in env_ks["result"]["active_triggers"]
    _assert_ceiling_suspended_by_ks(db_path, trip_date, "KS1_INGESTAO")

    # Recusa rearme sem --reason (exit 2)
    c_no_reason, _ = run_quant_command(
        _ns(quant_command="killswitch", db=db_path, asof=valid_rearm_date, rearm="KS1_INGESTAO", reason="")
    )
    assert c_no_reason == int(ExitCode.ARGS)

    # Recusa rearme antes de 10 pregões limpos (exit 6, mantém ativo)
    c_early, env_early = run_quant_command(
        _ns(
            quant_command="killswitch",
            db=db_path,
            asof=early_rearm_date,
            rearm="KS1_INGESTAO",
            reason="Tentativa prematura",
        )
    )
    assert c_early == int(ExitCode.KILLSWITCH)
    assert env_early["result"]["rearm_accepted"] is False
    assert env_early["rows_written"] == {}

    # Aceita rearme após >= 10 pregões limpos consecutivos
    c_ok, env_ok = run_quant_command(
        _ns(
            quant_command="killswitch",
            db=db_path,
            asof=valid_rearm_date,
            rearm="KS1_INGESTAO",
            reason="Ingestao restabelecida por >=10 pregoes",
        )
    )
    assert c_ok == int(ExitCode.OK), f"Rearme valido falhou: {env_ok}"
    assert env_ok["result"]["rearm_accepted"] is True
    assert env_ok["result"]["active_triggers"] == []

    # Agora ceiling volta a DIAGNOSTICO_COM_TETO
    c_ceil_after, env_ceil_after = run_quant_command(_ns(quant_command="ceiling", db=db_path, asof=valid_rearm_date))
    assert c_ceil_after == int(ExitCode.OK)
    assert env_ceil_after["result"]["mode"] == "DIAGNOSTICO_COM_TETO"
    assert env_ceil_after["result"]["ks_active"] == 0


def test_ks2_pit_trigger_ac_4b_4(ready_4b_db: dict[str, Any]) -> None:
    """AC-4B-4 (KS2): violação PIT/authorizer registrada em quant_run_log dispara KS2_PIT -> SUSPENSA."""
    info = ready_4b_db
    db_path = info["db_path"]
    asof = info["asof"]

    conn = get_connection(db_path)
    try:
        conn.execute(
            """
            INSERT INTO quant_run_log
                (run_id, command, asof_date, exit_code, status, calc_version, started_at_utc, finished_at_utc)
            VALUES ('sim-pit-4', 'verify', ?, 4, 'FAILED', 'quant-v1.0.0', '2026-12-19T00:00:00Z', '2026-12-19T00:00:01Z')
            """,
            (asof,),
        )
        conn.commit()
    finally:
        conn.close()

    c_ks, env_ks = run_quant_command(_ns(quant_command="killswitch", db=db_path, asof=asof))
    assert c_ks == int(ExitCode.KILLSWITCH)
    assert "KS2_PIT" in env_ks["result"]["active_triggers"]
    _assert_ceiling_suspended_by_ks(db_path, asof, "KS2_PIT")


def test_ks3_drift_trigger_2_consecutive_days_ac_4b_4(ready_4b_db: dict[str, Any]) -> None:
    """AC-4B-4 (KS3): VOL_C > VOL_C.max por 2 pregões consecutivos dispara KS3_DRIFT -> SUSPENSA."""
    info = ready_4b_db
    db_path = info["db_path"]
    val_dates = info["validated_dates"]
    d_prev, d_asof = val_dates[-2], val_dates[-1]

    # Injeta VOL_C = 9.99 (> VOL_C.max) nos 2 últimos dias de quant_regime_daily (desabilitando trigger AO na fixture)
    conn = get_connection(db_path)
    try:
        conn.execute("DROP TRIGGER IF EXISTS trg_ao_upd_quant_regime_daily")
        for d in (d_prev, d_asof):
            row = conn.execute(
                "SELECT state_json FROM quant_regime_daily WHERE asof_date = ? AND history_scope = 'VALIDATED'",
                (d,),
            ).fetchone()
            st = json.loads(str(row["state_json"]))
            st["VOL_C"] = 9.99
            conn.execute(
                "UPDATE quant_regime_daily SET state_json = ? WHERE asof_date = ? AND history_scope = 'VALIDATED'",
                (json.dumps(st, sort_keys=True), d),
            )
        conn.commit()
    finally:
        conn.close()

    c_ks, env_ks = run_quant_command(_ns(quant_command="killswitch", db=db_path, asof=d_asof))
    assert c_ks == int(ExitCode.KILLSWITCH)
    assert "KS3_DRIFT" in env_ks["result"]["active_triggers"]
    assert "VOL_C" in env_ks["result"]["evaluations"]["KS3_DRIFT"]["detail"]["breached_metrics"]
    _assert_ceiling_suspended_by_ks(db_path, d_asof, "KS3_DRIFT")


def test_ks3_drift_calendar_gap_detected_not_silent(ready_4b_db: dict[str, Any], tmp_path: Path) -> None:
    """F-02: lacuna no calendário SPX em quant_regime_daily (ex.: D-2 e D sem D-1) não gera cálculo
    silencioso de KS3_DRIFT nem disparo falso sobre datas não adjacentes; sinaliza inconsistência (exit 3).
    """
    info = ready_4b_db
    val_dates = info["validated_dates"]
    d_m2 = val_dates[-3]
    d_m1 = val_dates[-2]
    d_asof = val_dates[-1]

    # Caso A: D-2 e D ambos com VOL_C acima do máximo, porém D-1 ausente (lacuna) -> NÃO calcula drift nem dispara KS3
    db_breach_gap = tmp_path / "ks3_gap_breach.db"
    shutil.copy2(info["db_path"], db_breach_gap)
    conn = get_connection(db_breach_gap)
    try:
        conn.execute("DROP TRIGGER IF EXISTS trg_ao_upd_quant_regime_daily")
        conn.execute("DROP TRIGGER IF EXISTS trg_ao_del_quant_regime_daily")
        conn.execute(
            "DELETE FROM quant_regime_daily WHERE asof_date = ? AND history_scope = 'VALIDATED'",
            (d_m1,),
        )
        for d in (d_m2, d_asof):
            row = conn.execute(
                "SELECT state_json FROM quant_regime_daily WHERE asof_date = ? AND history_scope = 'VALIDATED'",
                (d,),
            ).fetchone()
            st = json.loads(str(row["state_json"]))
            st["VOL_C"] = 9.99
            conn.execute(
                "UPDATE quant_regime_daily SET state_json = ? WHERE asof_date = ? AND history_scope = 'VALIDATED'",
                (json.dumps(st, sort_keys=True), d),
            )
        conn.commit()
    finally:
        conn.close()

    c_ks_a, env_ks_a = run_quant_command(_ns(quant_command="killswitch", db=db_breach_gap, asof=d_asof))
    assert c_ks_a == int(ExitCode.INCOMPLETO), f"Esperado exit 3 (INCOMPLETO) na lacuna KS3: {env_ks_a}"
    assert "KS3_DRIFT" not in env_ks_a["result"]["active_triggers"]
    ks3_a = env_ks_a["result"]["evaluations"]["KS3_DRIFT"]
    assert ks3_a["condition_true"] is False
    assert ks3_a["detail"]["gap_detected"] is True
    assert ks3_a["detail"]["inconsistency"] is True
    assert ks3_a["detail"]["missing_prev_date"] == d_m1
    assert ks3_a["detail"]["dates_checked"] == []
    assert any(w["code"] == "KS3_CALENDAR_GAP" for w in env_ks_a["warnings"])

    # Caso B: D-2 e D com valores normais, D-1 ausente -> também NÃO retorna OK silencioso
    db_norm_gap = tmp_path / "ks3_gap_normal.db"
    shutil.copy2(info["db_path"], db_norm_gap)
    conn = get_connection(db_norm_gap)
    try:
        conn.execute("DROP TRIGGER IF EXISTS trg_ao_del_quant_regime_daily")
        conn.execute(
            "DELETE FROM quant_regime_daily WHERE asof_date = ? AND history_scope = 'VALIDATED'",
            (d_m1,),
        )
        conn.commit()
    finally:
        conn.close()

    c_ks_b, env_ks_b = run_quant_command(_ns(quant_command="killswitch", db=db_norm_gap, asof=d_asof))
    assert c_ks_b == int(ExitCode.INCOMPLETO), f"Esperado exit 3 (INCOMPLETO) na lacuna KS3 normal: {env_ks_b}"
    ks3_b = env_ks_b["result"]["evaluations"]["KS3_DRIFT"]
    assert ks3_b["condition_true"] is False
    assert ks3_b["detail"]["gap_detected"] is True
    assert ks3_b["detail"]["missing_prev_date"] == d_m1
    assert any(w["code"] == "KS3_CALENDAR_GAP" for w in env_ks_b["warnings"])


def test_ks4_false_alarms_trip_and_blocked_direct_rearm_ac_4b_4(ready_4b_db: dict[str, Any]) -> None:
    """AC-4B-4 (KS4): 3 últimos alarmes E1/E2 fechados INVALIDADO (ignorando INCONCLUSIVO) -> KS4;
    rearme direto bloqueado mesmo após >= 10 pregões sem nova versão/PROMOTE.
    """
    info = ready_4b_db
    db_path = info["db_path"]
    sha = info["prereg_sha"]
    val_dates = info["validated_dates"]
    trip_date = val_dates[-15]
    rearm_date = val_dates[-1]  # 14 pregões após trip_date

    conn = get_connection(db_path)
    try:
        # Registra DEPLOY antes dos 3 eventos OOS (in_sample=0, counted_nonoverlap=1)
        deploy_date = val_dates[-80]
        conn.execute(
            """
            INSERT INTO preregistration_log
                (entry_type, tag, regime_version, signal_version, preregistration_sha256,
                 deploy_date, frozen_asof, created_at_utc, notes)
            VALUES ('DEPLOY', 'deploy-ks4-v1', ?, ?, ?, ?, '2026-12-18', ?, 'Deploy OOS para teste KS4')
            """,
            (REGIME_VERSION, SIGNAL_VERSION, sha, deploy_date, f"{deploy_date}T00:00:00Z"),
        )
        # Insere 3 eventos OOS E1/E2 fechados como INVALIDADO + 1 INCONCLUSIVO mais recente (deve ser ignorado)
        events = [
            ("ev-1", "E1_ESTRESSE", val_dates[-80], 21, val_dates[-59], val_dates[-59], "INVALIDADO", 0.12),
            ("ev-2", "E2_DETERIORACAO", val_dates[-65], 21, val_dates[-44], val_dates[-44], "INVALIDADO", -0.01),
            ("ev-3", "E1_ESTRESSE", val_dates[-50], 21, val_dates[-29], val_dates[-29], "INVALIDADO", 0.11),
            ("ev-4", "E1_ESTRESSE", val_dates[-40], 21, val_dates[-19], val_dates[-19], "INCONCLUSIVO", None),
        ]
        for eid, etype, odate, h, ddate, cdate, outcome, mval in events:
            conn.execute(
                """
                INSERT INTO quant_event
                    (event_id, event_type, regime_version, signal_version, preregistration_sha256,
                     open_date, horizon_h, due_date_est, in_sample, context_json, computed_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, '{}', ?)
                """,
                (eid, etype, REGIME_VERSION, SIGNAL_VERSION, sha, odate, h, ddate, f"{odate}T22:00:00Z"),
            )
            conn.execute(
                """
                INSERT INTO quant_event_outcome
                    (event_id, close_date, outcome, metric_name, metric_value, counted_nonoverlap, computed_at_utc)
                VALUES (?, ?, ?, 'FWD_VOL21', ?, 1, ?)
                """,
                (eid, cdate, outcome, mval, f"{cdate}T22:00:00Z"),
            )
        conn.commit()
    finally:
        conn.close()

    c_ks, env_ks = run_quant_command(_ns(quant_command="killswitch", db=db_path, asof=trip_date))
    assert c_ks == int(ExitCode.KILLSWITCH)
    assert "KS4_FALSOS_ALARMES" in env_ks["result"]["active_triggers"]
    _assert_ceiling_suspended_by_ks(db_path, trip_date, "KS4_FALSOS_ALARMES")

    # Tenta rearmar direto KS4 após 14 pregões -> DEVE RECUSAR (sem nova regime_version ou PROMOTE)
    c_rearm_blk, env_blk = run_quant_command(
        _ns(
            quant_command="killswitch",
            db=db_path,
            asof=rearm_date,
            rearm="KS4_FALSOS_ALARMES",
            reason="Tentativa de rearme direto proibido",
        )
    )
    assert c_rearm_blk == int(ExitCode.KILLSWITCH)
    assert env_blk["result"]["rearm_accepted"] is False
    assert env_blk["result"]["error_code"] == "KS4_REARM_BLOCKED"

    # Mesmo após inserir um evento OOS CONFIRMADO recente (condição limpa) e PROMOTE -> agora aceita!
    conn = get_connection(db_path)
    try:
        # Evento OOS CONFIRMADO anterior à janela de 10 pregões limpos (em val_dates[-14])
        conn.execute(
            """
            INSERT INTO quant_event
                (event_id, event_type, regime_version, signal_version, preregistration_sha256,
                 open_date, horizon_h, due_date_est, in_sample, context_json, computed_at_utc)
            VALUES ('ev-5', 'E1_ESTRESSE', ?, ?, ?, ?, 21, ?, 0, '{}', ?)
            """,
            (REGIME_VERSION, SIGNAL_VERSION, sha, val_dates[-35], val_dates[-14], f"{val_dates[-35]}T22:00:00Z"),
        )
        conn.execute(
            """
            INSERT INTO quant_event_outcome
                (event_id, close_date, outcome, metric_name, metric_value, counted_nonoverlap, computed_at_utc)
            VALUES ('ev-5', ?, 'CONFIRMADO', 'FWD_VOL21', 0.45, 1, ?)
            """,
            (val_dates[-14], f"{val_dates[-14]}T22:00:00Z"),
        )
        conn.execute(
            """
            INSERT INTO preregistration_log
                (entry_type, tag, regime_version, signal_version, preregistration_sha256,
                 frozen_asof, created_at_utc, notes)
            VALUES ('PROMOTE', 'review-ks4-v1', ?, ?, ?, '2026-12-18', '2099-01-01T00:00:00Z', 'Revisao formal KS4')
            """,
            (REGIME_VERSION, SIGNAL_VERSION, sha),
        )
        conn.commit()
    finally:
        conn.close()

    c_rearm_ok, env_ok = run_quant_command(
        _ns(
            quant_command="killswitch",
            db=db_path,
            asof=rearm_date,
            rearm="KS4_FALSOS_ALARMES",
            reason="Revisao formal registrada via PROMOTE",
        )
    )
    assert c_rearm_ok == int(ExitCode.OK), f"Rearme KS4 apos PROMOTE falhou: {env_ok}"
    assert env_ok["result"]["rearm_accepted"] is True


def test_ks4_ignores_insample_events_b2_1_leak(ready_4b_db: dict[str, Any]) -> None:
    """F-01 (B2_1_KS4_INSAMPLE_LEAK): DEPLOY registrado, 0 eventos OOS (in_sample=0),
    3 eventos in_sample=1 INVALIDADO -> KS4 NÃO dispara (exit 0).
    """
    info = ready_4b_db
    db_path = info["db_path"]
    sha = info["prereg_sha"]
    val_dates = info["validated_dates"]
    deploy_date = val_dates[-80]
    trip_date = val_dates[-15]

    conn = get_connection(db_path)
    try:
        conn.execute(
            """
            INSERT INTO preregistration_log
                (entry_type, tag, regime_version, signal_version, preregistration_sha256,
                 deploy_date, frozen_asof, created_at_utc, notes)
            VALUES ('DEPLOY', 'deploy-v1', ?, ?, ?, ?, '2026-12-18', ?, 'Deploy para teste B2_1')
            """,
            (REGIME_VERSION, SIGNAL_VERSION, sha, deploy_date, f"{deploy_date}T00:00:00Z"),
        )
        events = [
            ("ev-is-1", "E1_ESTRESSE", val_dates[-120], 21, val_dates[-99], val_dates[-99], "INVALIDADO", 0.12),
            ("ev-is-2", "E2_DETERIORACAO", val_dates[-105], 21, val_dates[-84], val_dates[-84], "INVALIDADO", -0.01),
            ("ev-is-3", "E1_ESTRESSE", val_dates[-90], 21, val_dates[-69], val_dates[-69], "INVALIDADO", 0.11),
        ]
        for eid, etype, odate, h, ddate, cdate, outcome, mval in events:
            conn.execute(
                """
                INSERT INTO quant_event
                    (event_id, event_type, regime_version, signal_version, preregistration_sha256,
                     open_date, horizon_h, due_date_est, in_sample, context_json, computed_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, '{}', ?)
                """,
                (eid, etype, REGIME_VERSION, SIGNAL_VERSION, sha, odate, h, ddate, f"{odate}T22:00:00Z"),
            )
            conn.execute(
                """
                INSERT INTO quant_event_outcome
                    (event_id, close_date, outcome, metric_name, metric_value, counted_nonoverlap, computed_at_utc)
                VALUES (?, ?, ?, 'FWD_VOL21', ?, 1, ?)
                """,
                (eid, cdate, outcome, mval, f"{cdate}T22:00:00Z"),
            )
        conn.commit()
    finally:
        conn.close()

    c_ks, env_ks = run_quant_command(_ns(quant_command="killswitch", db=db_path, asof=trip_date))
    assert c_ks == int(ExitCode.OK), f"KS4 não deveria disparar com eventos in_sample=1: {env_ks}"
    assert "KS4_FALSOS_ALARMES" not in env_ks["result"]["active_triggers"]
    assert env_ks["result"]["evaluations"]["KS4_FALSOS_ALARMES"]["condition_true"] is False
    assert env_ks["result"]["evaluations"]["KS4_FALSOS_ALARMES"]["detail"]["n_closed_alarms_checked"] == 0


def test_ks4_ignores_overlapped_oos_events(ready_4b_db: dict[str, Any]) -> None:
    """F-01: 3 eventos OOS (in_sample=0) INVALIDADO com counted_nonoverlap=0 -> KS4 NÃO dispara (exit 0)."""
    info = ready_4b_db
    db_path = info["db_path"]
    sha = info["prereg_sha"]
    val_dates = info["validated_dates"]
    deploy_date = val_dates[-80]
    trip_date = val_dates[-15]

    conn = get_connection(db_path)
    try:
        conn.execute(
            """
            INSERT INTO preregistration_log
                (entry_type, tag, regime_version, signal_version, preregistration_sha256,
                 deploy_date, frozen_asof, created_at_utc, notes)
            VALUES ('DEPLOY', 'deploy-v1', ?, ?, ?, ?, '2026-12-18', ?, 'Deploy para teste nonoverlap')
            """,
            (REGIME_VERSION, SIGNAL_VERSION, sha, deploy_date, f"{deploy_date}T00:00:00Z"),
        )
        events = [
            ("ev-ov-1", "E1_ESTRESSE", val_dates[-75], 21, val_dates[-54], val_dates[-54], "INVALIDADO", 0.12),
            ("ev-ov-2", "E2_DETERIORACAO", val_dates[-70], 21, val_dates[-49], val_dates[-49], "INVALIDADO", -0.01),
            ("ev-ov-3", "E1_ESTRESSE", val_dates[-65], 21, val_dates[-44], val_dates[-44], "INVALIDADO", 0.11),
        ]
        for eid, etype, odate, h, ddate, cdate, outcome, mval in events:
            conn.execute(
                """
                INSERT INTO quant_event
                    (event_id, event_type, regime_version, signal_version, preregistration_sha256,
                     open_date, horizon_h, due_date_est, in_sample, context_json, computed_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, '{}', ?)
                """,
                (eid, etype, REGIME_VERSION, SIGNAL_VERSION, sha, odate, h, ddate, f"{odate}T22:00:00Z"),
            )
            conn.execute(
                """
                INSERT INTO quant_event_outcome
                    (event_id, close_date, outcome, metric_name, metric_value, counted_nonoverlap, computed_at_utc)
                VALUES (?, ?, ?, 'FWD_VOL21', ?, 0, ?)
                """,
                (eid, cdate, outcome, mval, f"{cdate}T22:00:00Z"),
            )
        conn.commit()
    finally:
        conn.close()

    c_ks, env_ks = run_quant_command(_ns(quant_command="killswitch", db=db_path, asof=trip_date))
    assert c_ks == int(ExitCode.OK), f"KS4 não deveria disparar com counted_nonoverlap=0: {env_ks}"
    assert "KS4_FALSOS_ALARMES" not in env_ks["result"]["active_triggers"]
    assert env_ks["result"]["evaluations"]["KS4_FALSOS_ALARMES"]["condition_true"] is False
    assert env_ks["result"]["evaluations"]["KS4_FALSOS_ALARMES"]["detail"]["n_closed_alarms_checked"] == 0


@pytest.mark.parametrize("tamper_target", ["regime_definitions", "quant_param_frozen"])
def test_ks5_prereg_one_byte_tamper_trips_ks5_and_exit5_ac_4b_5(
    ready_4b_db: dict[str, Any], tamper_target: str
) -> None:
    """AC-4B-5: adulteração de 1 byte em regime_definitions ou quant_param_frozen -> KS5_PREREG e exit 5."""
    info = ready_4b_db
    db_path = info["db_path"]
    asof = info["asof"]

    # Simula adulteração direta de 1 byte no arquivo SQLite (contornando trigger AO para testar detecção KS5)
    conn = get_connection(db_path)
    try:
        if tamper_target == "regime_definitions":
            conn.execute("DROP TRIGGER IF EXISTS trg_ao_upd_regime_definitions")
            row = conn.execute(
                "SELECT condition_json FROM regime_definitions WHERE regime_version = ? AND regime_code = 'ESTRESSE'",
                (REGIME_VERSION,),
            ).fetchone()
            orig = str(row["condition_json"])
            tampered = orig + " "  # exatamente +1 byte (espaço) -> JSON válido, porém SHA alterado!
            conn.execute(
                "UPDATE regime_definitions SET condition_json = ? WHERE regime_version = ? AND regime_code = 'ESTRESSE'",
                (tampered, REGIME_VERSION),
            )
        else:
            conn.execute("DROP TRIGGER IF EXISTS trg_ao_upd_quant_param_frozen")
            row = conn.execute(
                "SELECT param_value FROM quant_param_frozen WHERE regime_version = ? AND param_key = 'VOL_C.q90'",
                (REGIME_VERSION,),
            ).fetchone()
            tampered_val = float(row["param_value"]) + 1e-9
            conn.execute(
                "UPDATE quant_param_frozen SET param_value = ? WHERE regime_version = ? AND param_key = 'VOL_C.q90'",
                (tampered_val, REGIME_VERSION),
            )
        conn.commit()
    finally:
        conn.close()

    # 1. quant killswitch detecta adulteração -> dispara KS5_PREREG e sai com exit 5 (5 > 6)
    c_ks, env_ks = run_quant_command(_ns(quant_command="killswitch", db=db_path, asof=asof))
    assert c_ks == int(ExitCode.PREREG_MISMATCH)
    assert "KS5_PREREG" in env_ks["result"]["active_triggers"]

    # Confirma persistência de KS5_PREREG em v_quant_ks_state
    ro = open_ro_connection(db_path)
    try:
        assert "KS5_PREREG" in load_active_ks_triggers(ro)
    finally:
        ro.close()

    # 2. quant regime e quant ceiling também bloqueiam com exit 5
    c_reg, _ = run_quant_command(_ns(quant_command="regime", db=db_path, asof=asof))
    assert c_reg == int(ExitCode.PREREG_MISMATCH)
    c_ceil, _ = run_quant_command(_ns(quant_command="ceiling", db=db_path, asof=asof))
    assert c_ceil == int(ExitCode.PREREG_MISMATCH)


def test_ks6_cobertura_5_consecutive_invalid_days_ac_4b_4(ready_4b_db: dict[str, Any]) -> None:
    """AC-4B-4 (KS6): uma cesta central com retorno inválido por 5 pregões consecutivos -> KS6 -> SUSPENSA."""
    info = ready_4b_db
    db_path = info["db_path"]
    val_dates = info["validated_dates"]
    asof = val_dates[-1]
    last_5 = val_dates[-5:]

    # Remove preços dos ativos da cesta central CIBERSEGURANCA (CRWD, PANW) nos últimos 5 pregões (fixture temporária)
    ciber_members = info["universe"].basket_members["CIBERSEGURANCA"]
    conn = get_connection(db_path)
    try:
        conn.execute("DROP TRIGGER IF EXISTS trg_precos_diarios_no_delete")
        for t in ciber_members:
            for d in last_5:
                conn.execute("DELETE FROM precos_diarios WHERE ticker = ? AND data_pregao = ?", (t, d))
        conn.commit()
    finally:
        conn.close()

    c_ks, env_ks = run_quant_command(_ns(quant_command="killswitch", db=db_path, asof=asof))
    assert c_ks == int(ExitCode.KILLSWITCH)
    assert "KS6_COBERTURA" in env_ks["result"]["active_triggers"]
    assert "CIBERSEGURANCA" in env_ks["result"]["evaluations"]["KS6_COBERTURA"]["detail"]["invalid_5d_baskets"]
    _assert_ceiling_suspended_by_ks(db_path, asof, "KS6_COBERTURA")


def test_regression_a_to_f_after_4b_commands_on_live_db_copy_ac_4b_8(
    live_db_copy: Path, tmp_path: Path
) -> None:
    """AC-4B-8: regressão (a)–(f) verdes em cópia temporária do DB real após preregister, regime, killswitch e ceiling."""
    conn = get_connection(live_db_copy)
    apply_migrations(conn)
    cal_a = load_layer_a_calendar(conn)
    conn.close()
    asof = cal_a[-1]
    assert asof == "2026-12-18"

    prereg_file = tmp_path / "prereg_v1_test.json"

    # 1. preregister (gera + registra)
    c_pre, env_pre = run_quant_command(
        _ns(quant_command="preregister", db=live_db_copy, file=prereg_file, tag="prereg-v1", generate=True, asof=asof)
    )
    assert c_pre == int(ExitCode.OK), f"preregister falhou: {env_pre}"

    # 2. regime (DESCRIPTIVE e VALIDATED backfill)
    c_reg, env_reg = run_quant_command(
        _ns(quant_command="regime", db=live_db_copy, asof=asof, backfill_from="2021-12-01", scope="both")
    )
    assert c_reg == int(ExitCode.OK), f"regime falhou: {env_reg}"

    # 3. killswitch
    c_ks, env_ks = run_quant_command(_ns(quant_command="killswitch", db=live_db_copy, asof=asof))
    assert c_ks in (int(ExitCode.OK), int(ExitCode.KILLSWITCH)), f"killswitch falhou: {env_ks}"

    # 4. ceiling
    c_ceil, env_ceil = run_quant_command(_ns(quant_command="ceiling", db=live_db_copy, asof=asof))
    assert c_ceil in (int(ExitCode.OK), int(ExitCode.KILLSWITCH)), f"ceiling falhou: {env_ceil}"

    # Idempotência na 2ª execução (0 linhas inseridas)
    c_reg2, env_reg2 = run_quant_command(
        _ns(quant_command="regime", db=live_db_copy, asof=asof, backfill_from="2021-12-01", scope="both")
    )
    assert c_reg2 == int(ExitCode.OK)
    assert env_reg2["rows_written"] == {}

    c_ceil2, env_ceil2 = run_quant_command(_ns(quant_command="ceiling", db=live_db_copy, asof=asof))
    assert c_ceil2 == c_ceil
    assert env_ceil2["rows_written"] == {}

    # quant verify --anchor 2026-12-19 -> exit 0 (guardas a, b, c, e, f)
    c_ver, env_ver = run_quant_command(
        _ns(quant_command="verify", db=live_db_copy, anchor="2026-12-19", golden_dir=GOLDEN_DIR)
    )
    assert c_ver == int(ExitCode.OK), f"quant verify falhou após 4B: {env_ver}"
    assert env_ver["result"]["all_passed"] is True

    # Validação explícita das tabelas não-quant
    ro = open_ro_connection(live_db_copy)
    try:
        g_pit = json.loads((GOLDEN_DIR / "golden_pit.json").read_text(encoding="utf-8"))
        for d in g_pit["dates"]:
            assert compute_pit_hash(ro, d) == g_pit["hashes"][d]
        g_anchor = json.loads((GOLDEN_DIR / "golden_layer_b_anchor.json").read_text(encoding="utf-8"))
        cur_anchor = compute_anchor_layer_b_hashes(ro, "2026-12-19")
        assert cur_anchor["pilares_semaforo"] == g_anchor["pilares_semaforo"]
        assert cur_anchor["falseabilidade_estado"] == g_anchor["falseabilidade_estado"]
        g_nq = json.loads((GOLDEN_DIR / "golden_non_quant_tables.json").read_text(encoding="utf-8"))
        for tbl, exp in g_nq["tables"].items():
            assert compute_table_hash(ro, tbl, exclude_quant_migration=True) == exp
    finally:
        ro.close()
