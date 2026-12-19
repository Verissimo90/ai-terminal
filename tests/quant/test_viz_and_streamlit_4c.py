"""Testes offline de quant_viz_payload, orçamento de queries <= 2, mode=ro e Streamlit 6 abas (AC-4C-7)."""

from __future__ import annotations

import argparse
import ast
import sqlite3
import time
from pathlib import Path

import numpy as np
import pytest

from terminal.db import DEFAULT_MIGRATIONS_DIR, PROJECT_ROOT
from terminal.quant.cli_quant import run_quant_command
from terminal.quant.contracts import MAX_VIZ_PAYLOAD_BYTES, VIZ_IDS, ExitCode
from terminal.read_model import get_quant_payloads, open_readonly_connection

pytestmark = getattr(pytest.mark, "4C")

STREAMLIT_APP_PATH = PROJECT_ROOT / "app" / "streamlit_app.py"
READ_MODEL_PATH = PROJECT_ROOT / "src" / "terminal" / "read_model.py"
GOLDEN_DIR = PROJECT_ROOT / "tests" / "quant" / "golden"

FORBIDDEN_NETWORK_IMPORTS = ("yfinance", "requests", "httpx", "urllib.request")


def _populate_4c_snapshot_on_copy(db_path: Path) -> None:
    """Executa events + validate + snapshot sobre cópia do DB para popular os 4 payloads."""
    for cmd_ns in (
        argparse.Namespace(
            quant_command="events",
            db=db_path,
            asof="2026-12-18",
            open=True,
            close=True,
            backfill_from="2025-08-11",
            dry_run=False,
            run_id=None,
        ),
        argparse.Namespace(
            quant_command="validate",
            db=db_path,
            asof="2026-12-18",
            dry_run=False,
            run_id=None,
        ),
        argparse.Namespace(
            quant_command="snapshot",
            db=db_path,
            asof="2026-12-18",
            dry_run=False,
            run_id=None,
        ),
    ):
        code, env = run_quant_command(cmd_ns)
        assert code == int(ExitCode.OK), f"{cmd_ns.quant_command} falhou: {env}"


def test_viz_payloads_budget_upsert_and_query_count_le_2(live_db_copy: Path) -> None:
    """AC-4C-7: 4 payloads <= 262.144 bytes, aviso custos não modelados, S1–S5, mode=ro e <= 2 queries SQL."""
    _populate_4c_snapshot_on_copy(live_db_copy)

    # Verifica tamanhos diretamente no banco e reexecução idempotente do UPSERT
    code_snap2, env_snap2 = run_quant_command(
        argparse.Namespace(
            quant_command="snapshot",
            db=live_db_copy,
            asof="2026-12-18",
            dry_run=False,
            run_id=None,
        )
    )
    assert code_snap2 == int(ExitCode.OK)
    assert env_snap2["rows_written"] == {}
    assert env_snap2["rows_skipped_idempotent"] == 4

    # Contagem rigorosa de queries SQL via sqlite3.set_trace_callback (<= 2 queries)
    traced_sql: list[str] = []
    ro_conn = open_readonly_connection(live_db_copy)
    try:
        # Confirma conexão estritamente read-only (PRAGMA query_only = ON)
        with pytest.raises(sqlite3.OperationalError):
            ro_conn.execute("DELETE FROM quant_viz_payload")

        ro_conn.set_trace_callback(lambda stmt: traced_sql.append(stmt.strip()))
        res = get_quant_payloads(live_db_copy, conn=ro_conn)
    finally:
        ro_conn.close()

    select_queries = [q for q in traced_sql if not q.upper().startswith("PRAGMA")]
    assert len(select_queries) <= 2, f"Orçamento excedido ({len(select_queries)} > 2 queries): {select_queries}"
    assert res["has_data"] is True
    assert set(res["payloads"].keys()) == set(VIZ_IDS)
    for vid in VIZ_IDS:
        assert 2 <= res["sizes_bytes"][vid] <= MAX_VIZ_PAYLOAD_BYTES

    # Conteúdo obrigatório em V1_REGIME_TETO
    v1 = res["payloads"]["V1_REGIME_TETO"]
    assert v1["costs_modeled"] == 0
    assert "custos não modelados" in v1["costs_notice"].lower()
    assert "signals_mvp2" in v1
    assert len(v1["series_252"]) == 252
    assert v1["regime_card"]["reliability_status"] == "PRE_VALIDACAO"

    # Conteúdo obrigatório em V4_VALIDACAO
    v4 = res["payloads"]["V4_VALIDACAO"]
    assert v4["ci_method"] == "WILSON_95"
    assert v4["oos_counters"]["n_pregoes_oos"] == 0
    assert v4["reliability_status"] == "PRE_VALIDACAO"
    assert len(v4["events_table"]) == 5


def test_get_quant_payloads_backwards_compatible_without_migration_004(tmp_path: Path) -> None:
    """Retrocompatibilidade: banco sem tabela quant_viz_payload retorna estrutura vazia sem exceção."""
    old_db = tmp_path / "legacy_pre004.db"
    conn = sqlite3.connect(old_db)
    conn.execute("CREATE TABLE dummy (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()

    res = get_quant_payloads(old_db)
    assert res["has_data"] is False
    assert res["payloads"] == {}
    assert res["ks_active"] is False


def test_ui_and_read_model_have_zero_forbidden_network_imports() -> None:
    """AC-4C-7: app/streamlit_app.py e src/terminal/read_model.py não importam yfinance/requests/httpx/urllib.request."""
    for py_path in (STREAMLIT_APP_PATH, READ_MODEL_PATH):
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
                for alias in node.names:
                    imported.add(f"{node.module}.{alias.name}")
        for mod in imported:
            for forb in FORBIDDEN_NETWORK_IMPORTS:
                assert not (mod == forb or mod.startswith(f"{forb}.")), f"{py_path} importa módulo proibido: {mod}"


def test_streamlit_quant_tab_6_tabs_smoke_and_cold_load_p95_under_3s(
    live_db_copy: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-4C-7: smoke test AppTest das 6 abas + benchmark p95 de 20 cargas a frio da aba Quant & Regimes < 3.0s."""
    streamlit_testing = pytest.importorskip("streamlit.testing.v1")
    import streamlit as st

    _populate_4c_snapshot_on_copy(live_db_copy)
    monkeypatch.setenv("TERMINAL_DB_PATH", str(live_db_copy))
    AppTest = streamlit_testing.AppTest

    # 1. Smoke test das 6 abas (preservando as 5 existentes + nova 6ª aba Quant & Regimes)
    at = AppTest.from_file(str(STREAMLIT_APP_PATH), default_timeout=10).run()
    assert not at.exception
    assert len(at.tabs) == 6

    all_other_tabs = [
        ":material/show_chart: Cestas (Base 100)",
        ":material/compare_arrows: Força Relativa",
        ":material/account_balance: Hyperscalers (CAPEX & Caixa)",
        ":material/menu_book: Leitura & Glossário",
        ":material/analytics: Quant & Regimes",
    ]
    for tab_label in all_other_tabs:
        at.session_state["mvp1_tabs"] = tab_label
        at.run()
        assert not at.exception, f"Exceção na aba {tab_label}: {at.exception}"

    # Verifica renderização completa das 4 visualizações V1–V4 na aba Quant & Regimes
    all_subheaders = "\n".join(s.value for s in at.subheader)
    assert "V1 · Regime Atual & Teto Operacional" in all_subheaders
    assert "V2 · Matriz das 12 Cestas" in all_subheaders
    assert "V3 · Atribuição de Fatores Ortogonais" in all_subheaders
    assert "V4 · Validação Prospectiva" in all_subheaders
    assert len(at.echarts_chart) >= 3  # V1 série 252d + V2 heatmap + V3 barras empilhadas R²
    all_info = "\n".join(i.value for i in at.info)
    assert "custos não modelados" in all_info.lower()

    # 2. Benchmark de carga a frio da aba Quant & Regimes: p95 de 20 execuções < 3.0s
    cold_times: list[float] = []
    for _ in range(20):
        st.cache_data.clear()
        t0 = time.perf_counter()
        at_cold = AppTest.from_file(str(STREAMLIT_APP_PATH), default_timeout=10)
        at_cold.session_state["mvp1_tabs"] = ":material/analytics: Quant & Regimes"
        at_cold.run()
        elapsed = time.perf_counter() - t0
        assert not at_cold.exception
        cold_times.append(elapsed)

    p95 = float(np.percentile(cold_times, 95))
    assert p95 < 3.0, f"p95 de carga a frio da aba Quant & Regimes excedeu 3.0s: p95={p95:.3f}s (tempos={cold_times})"
