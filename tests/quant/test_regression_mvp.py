"""Testes de regressão obrigatórios do MVP 1 e MVP 2: guardas (a), (b), (c), (e) e (f) (§6.3 SPEC_QUANT.md)."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import pytest

from terminal.db import DEFAULT_MIGRATIONS_DIR, PROJECT_ROOT, apply_migrations, get_connection
from terminal.quant.cli_quant import run_quant_command
from terminal.quant.contracts import QUANT_TABLES, QUANT_VIEWS, ExitCode
from terminal.quant.io.adapters_ro import (
    compute_anchor_layer_b_hashes,
    compute_pit_hash,
    compute_table_hash,
    get_schema_inventory,
    load_layer_a_calendar,
    load_layer_a_prices,
    load_universe_config,
    open_ro_connection,
)
from tests.quant.conftest import FakeYF, make_trading_dates

pytestmark = getattr(pytest.mark, "4A")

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
        "anchor": "2026-12-19",
        "golden_dir": GOLDEN_DIR,
        "migrations_dir": DEFAULT_MIGRATIONS_DIR,
    }
    defaults.update(kwargs)
    return argparse.Namespace(**defaults)


def test_regression_f_migrations_001_003_unchanged_and_004_idempotent(live_db_copy: Path) -> None:
    """Regressão (f): SHA256 de 001..003 idêntico ao golden; 004 aplicada 2x sem erro nem diferença."""
    g_mig = json.loads((GOLDEN_DIR / "golden_migrations.json").read_text(encoding="utf-8"))
    for fname, exp in g_mig["migrations"].items():
        p = DEFAULT_MIGRATIONS_DIR / fname
        assert p.exists(), f"Migração ausente: {fname}"
        cur_text_sha = hashlib.sha256(p.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
        assert cur_text_sha == exp["sha256_text"], f"Migração {fname} foi alterada!"

    conn = get_connection(live_db_copy)
    try:
        applied_1 = apply_migrations(conn)
        inv_1 = get_schema_inventory(conn)
        applied_2 = apply_migrations(conn)
        inv_2 = get_schema_inventory(conn)
        assert applied_2 == []
        assert inv_1 == inv_2
        assert "004_quant_layer.sql" in applied_1 or "quant_price_raw" in inv_1["tables"]
    finally:
        conn.close()


def test_regression_a_b_c_e_full_4a_pipeline_on_live_db_copy(live_db_copy: Path) -> None:
    """Regressão (a), (b), (c), (e) em cópia temporária do DB real após 004 e pipeline 4A completo (100% offline)."""
    conn = get_connection(live_db_copy)
    apply_migrations(conn)
    apply_migrations(conn)  # idempotente
    cal_a = load_layer_a_calendar(conn)
    layer_a_px = load_layer_a_prices(conn)
    conn.close()

    asof = cal_a[-1]
    assert asof == "2026-12-18"

    universe = load_universe_config()
    all_dates = make_trading_dates("2021-12-01", asof)
    # Alinha FakeYF com Camada A nas datas de sobreposição (e gera descritivo antes de validated_start)
    sym_to_can = {sym: can for can, sym in universe.yf_symbol_map.items()}
    fake_yf = FakeYF(all_dates=all_dates, symbol_to_canonical=sym_to_can, seed=42)

    # Captura hash de schema_migrations após 004 (antes do pipeline quant)
    ro_pre = open_ro_connection(live_db_copy)
    sm_pre = compute_table_hash(ro_pre, "schema_migrations", exclude_quant_migration=False)
    existing_raw_rows = int(ro_pre.execute("SELECT COUNT(*) FROM quant_price_raw").fetchone()[0])
    ro_pre.close()

    # Executa pipeline 4A completo (100% offline):
    # - se quant_price_raw estiver vazia na cópia, popula via FakeYF;
    # - se já houver backfill real na cópia, valida cobertura/fatores/métricas sem sobrescrever price_epoch=1.
    if existing_raw_rows == 0:
        c_col, _ = run_quant_command(
            _ns(quant_command="collect", db=live_db_copy, start="2021-12-01", end=asof, max_calls=12),
            downloader=fake_yf,
        )
        assert c_col == int(ExitCode.OK)

    c_cov, _ = run_quant_command(_ns(quant_command="coverage", db=live_db_copy, asof=asof))
    assert c_cov == int(ExitCode.OK)

    c_fac, _ = run_quant_command(_ns(quant_command="factors", db=live_db_copy, asof=asof, scope="both"))
    assert c_fac == int(ExitCode.OK)

    c_met, _ = run_quant_command(_ns(quant_command="metrics", db=live_db_copy, asof=asof))
    assert c_met == int(ExitCode.OK)

    # Executa quant verify --anchor 2026-12-19 -> exit 0
    c_ver, env_ver = run_quant_command(_ns(quant_command="verify", db=live_db_copy, anchor="2026-12-19"))
    assert c_ver == int(ExitCode.OK), f"verify falhou: {env_ver}"
    assert env_ver["result"]["all_passed"] is True

    # Validação explícita individual de (a), (b), (c), (e) contra os golden files
    ro = open_ro_connection(live_db_copy)
    try:
        # (a) pit_select_financeiro
        g_pit = json.loads((GOLDEN_DIR / "golden_pit.json").read_text(encoding="utf-8"))
        for d in g_pit["dates"]:
            assert compute_pit_hash(ro, d) == g_pit["hashes"][d]

        # (b) +20 tabelas, +1 view, sqlite_sequence inalterada
        g_schema = json.loads((GOLDEN_DIR / "golden_schema.json").read_text(encoding="utf-8"))
        inv = get_schema_inventory(ro)
        added_t = set(inv["tables"]) - set(g_schema["tables"])
        added_v = set(inv["views"]) - set(g_schema["views"])
        assert added_t == QUANT_TABLES
        assert len(added_t) == 20
        assert added_v == QUANT_VIEWS
        assert len(added_v) == 1
        assert inv["sqlite_sequence_sha256"] == g_schema["sqlite_sequence_sha256"]

        # (c) snapshot 2026-12-19 imutável
        g_anchor = json.loads((GOLDEN_DIR / "golden_layer_b_anchor.json").read_text(encoding="utf-8"))
        cur_anchor = compute_anchor_layer_b_hashes(ro, "2026-12-19")
        assert cur_anchor["pilares_semaforo"] == g_anchor["pilares_semaforo"]
        assert cur_anchor["falseabilidade_estado"] == g_anchor["falseabilidade_estado"]

        # (e) hash de todas as tabelas não-quant idêntico ao golden + schema_migrations intacta pelo pipeline
        g_nq = json.loads((GOLDEN_DIR / "golden_non_quant_tables.json").read_text(encoding="utf-8"))
        for tbl, exp in g_nq["tables"].items():
            assert compute_table_hash(ro, tbl, exclude_quant_migration=True) == exp
        assert compute_table_hash(ro, "schema_migrations", exclude_quant_migration=False) == sm_pre
    finally:
        ro.close()
