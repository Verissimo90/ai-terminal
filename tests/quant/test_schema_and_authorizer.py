"""Testes de schema 004_quant_layer.sql, CHECKs, append-only e authorizer (AC-4A-5, AC-4A-10, R24)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from terminal.db import DEFAULT_MIGRATIONS_DIR, _split_sql_statements
from terminal.quant.contracts import QUANT_TABLES, QUANT_VIEWS, ExitCode, QuantAuthorizerError, QuantDbSchemaError
from terminal.quant.io.writer import QuantWriter

pytestmark = getattr(pytest.mark, "4A")


def _apply_004_only(conn: sqlite3.Connection) -> None:
    sql = (DEFAULT_MIGRATIONS_DIR / "004_quant_layer.sql").read_text(encoding="utf-8")
    for stmt in _split_sql_statements(sql):
        conn.execute(stmt)


def test_004_standalone_exact_objects_no_sqlite_sequence_and_idempotent() -> None:
    conn = sqlite3.connect(":memory:")
    _apply_004_only(conn)
    _apply_004_only(conn)  # 2a aplicação idempotente

    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    views = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='view'").fetchall()}
    assert tables == QUANT_TABLES
    assert len(tables) == 20
    assert "sqlite_sequence" not in tables
    assert views == QUANT_VIEWS
    assert len(views) == 1
    conn.close()


def test_window_check_rejects_other_lengths_and_order_is_immutable() -> None:
    """AC-4A-5: janela != 126/252 ou ordem de fator diferente de F1=1..F4=4 são rejeitadas pelo CHECK."""
    conn = sqlite3.connect(":memory:")
    _apply_004_only(conn)

    # Inserção válida VALIDATED 126 F1 order 1
    conn.execute(
        """
        INSERT INTO quant_factor_ortho (
            asof_date, history_scope, window_len, factor_code, order_idx, n_obs,
            vif_before, vif_after, cond_before, cond_after, max_abs_offdiag_after,
            calc_version, row_sha256
        ) VALUES ('2026-12-18','VALIDATED',126,'F1',1,126,1.5,1.0,2.0,1.0,0.0,'quant-v1.0.0','abc')
        """
    )

    # Janela != 126 em VALIDATED -> IntegrityError
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO quant_factor_ortho (
                asof_date, history_scope, window_len, factor_code, order_idx, n_obs,
                vif_before, vif_after, cond_before, cond_after, max_abs_offdiag_after,
                calc_version, row_sha256
            ) VALUES ('2026-12-18','VALIDATED',63,'F2',2,63,1.5,1.0,2.0,1.0,0.0,'quant-v1.0.0','abc')
            """
        )

    # Janela != 252 em DESCRIPTIVE -> IntegrityError
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO quant_factor_ortho (
                asof_date, history_scope, window_len, factor_code, order_idx, n_obs,
                vif_before, vif_after, cond_before, cond_after, max_abs_offdiag_after,
                calc_version, row_sha256
            ) VALUES ('2026-12-18','DESCRIPTIVE',126,'F1',1,126,1.5,1.0,2.0,1.0,0.0,'quant-v1.0.0','abc')
            """
        )

    # Reordenar fatores (F2 com order_idx=1) -> IntegrityError
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO quant_factor_ortho (
                asof_date, history_scope, window_len, factor_code, order_idx, n_obs,
                vif_before, vif_after, cond_before, cond_after, max_abs_offdiag_after,
                calc_version, row_sha256
            ) VALUES ('2026-12-18','VALIDATED',126,'F2',1,126,1.5,1.0,2.0,1.0,0.0,'quant-v1.0.0','abc')
            """
        )

    # quant_basket_attribution: n_obs >= 0 aceito em INSUFICIENTE, janela errada rejeitada
    conn.execute(
        """
        INSERT INTO quant_basket_attribution (
            asof_date, basket_id, history_scope, window_len, factor_code,
            coef, se_hac, t_hac, r2_incr, n_obs, status, calc_version, row_sha256
        ) VALUES ('2026-12-18','HYPERSCALERS','VALIDATED',126,'F1',NULL,NULL,NULL,NULL,0,'INSUFICIENTE','quant-v1.0.0','abc')
        """
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO quant_basket_attribution (
                asof_date, basket_id, history_scope, window_len, factor_code,
                coef, se_hac, t_hac, r2_incr, n_obs, status, calc_version, row_sha256
            ) VALUES ('2026-12-18','HYPERSCALERS','VALIDATED',63,'F2',NULL,NULL,NULL,NULL,0,'INSUFICIENTE','quant-v1.0.0','abc')
            """
        )

    # _252 proibido em VALIDATED em quant_basket_metrics
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO quant_basket_metrics (
                asof_date, basket_id, metric_code, history_scope, value,
                n_valid, n_expected, status, seam_flag, calc_version, row_sha256
            ) VALUES ('2026-12-18','HYPERSCALERS','DD_CUR_252','VALIDATED',-0.1,252,252,'OK',0,'quant-v1.0.0','abc')
            """
        )
    conn.close()


def test_update_delete_abort_on_append_only_tables() -> None:
    """R24: todas as tabelas quant exceto quant_viz_payload bloqueiam UPDATE e DELETE."""
    conn = sqlite3.connect(":memory:")
    _apply_004_only(conn)

    conn.execute(
        """
        INSERT INTO quant_factor_series (trade_date, factor_code, history_scope, ret_raw, calc_version, row_sha256)
        VALUES ('2026-12-18', 'F1', 'VALIDATED', 0.01, 'quant-v1.0.0', 'abc')
        """
    )
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE quant_factor_series SET ret_raw = 0.02 WHERE trade_date = '2026-12-18'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM quant_factor_series WHERE trade_date = '2026-12-18'")

    # quant_viz_payload permite UPSERT (isento de append-only)
    conn.execute(
        """
        INSERT INTO quant_viz_payload (viz_id, asof_date, regime_version, payload_json, size_bytes, source_sha256, computed_at_utc)
        VALUES ('V1_REGIME_TETO','2026-12-18','regime-v1','{}',2,'abc','2026-12-19T00:00:00Z')
        """
    )
    conn.execute(
        """
        UPDATE quant_viz_payload SET payload_json = '{"a":1}', size_bytes = 7 WHERE viz_id = 'V1_REGIME_TETO'
        """
    )

    # Verifica triggers append-only em todas as 19 tabelas protegidas
    trgs = {
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'trg_ao_%'").fetchall()
    }
    protected = QUANT_TABLES - {"quant_viz_payload"}
    for tbl in protected:
        assert f"trg_ao_upd_{tbl}" in trgs
        assert f"trg_ao_del_{tbl}" in trgs
    conn.close()


def test_authorizer_blocks_non_quant_write_exit9(synthetic_quant_env: dict) -> None:
    """AC-4A-10: violação deliberada do authorizer (escrita fora das 20 tabelas) gera exit 9."""
    db_path: Path = synthetic_quant_env["db_path"]

    with QuantWriter.open(db_path, verify_schema=True) as writer:
        # Escrita direta em precos_diarios bloqueada pelo sqlite3.set_authorizer -> QuantAuthorizerError (exit 9)
        with pytest.raises(QuantAuthorizerError) as exc_info:
            writer.execute_guarded(
                """
                INSERT INTO precos_diarios (ticker, data_pregao, fonte, close_bruto, fator_ajuste)
                VALUES ('SPX', '2026-12-20', 'YFINANCE', 7000.0, 1.0)
                """
            )
        assert int(exc_info.value.exit_code) == int(ExitCode.DB_SCHEMA)

        # UPDATE em tabela não-quant bloqueado -> exit 9
        with pytest.raises(QuantAuthorizerError) as exc_upd:
            writer.execute_guarded("UPDATE cfg_ativos SET nome = 'HACKED' WHERE ticker = 'NVDA'")
        assert int(exc_upd.value.exit_code) == int(ExitCode.DB_SCHEMA)

        # insert_rows_idempotent em tabela fora de QUANT_TABLES -> exit 9
        with pytest.raises(QuantAuthorizerError) as exc_api:
            writer.insert_rows_idempotent("pilares_semaforo", [{"pilar_id": "P1"}], pk_cols=["pilar_id"])
        assert int(exc_api.value.exit_code) == int(ExitCode.DB_SCHEMA)


def test_missing_004_raises_db_schema_exit9(tmp_path: Path) -> None:
    """DB sem migração 004 levanta QuantDbSchemaError (exit 9)."""
    empty_db = tmp_path / "no_004.db"
    conn = sqlite3.connect(str(empty_db))
    conn.execute("CREATE TABLE dummy (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()

    with pytest.raises(QuantDbSchemaError) as exc_info:
        QuantWriter.open(empty_db, verify_schema=True)
    assert int(exc_info.value.exit_code) == int(ExitCode.DB_SCHEMA)
