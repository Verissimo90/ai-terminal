"""Testes de validação do Bloco 1 do MVP 1 (YAML, thesis_log.md, 001_core.sql e db.py)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
import yaml

from terminal.db import (
    DEFAULT_CONFIG_DIR,
    DEFAULT_MIGRATIONS_DIR,
    PROJECT_ROOT,
    apply_migrations,
    convert_to_usd,
    finish_ingestion_run,
    get_connection,
    init_db,
    pit_select_financeiro,
    start_ingestion_run,
    sync_config_to_db,
    sync_manual_inputs_to_db,
)


def test_required_block1_files_exist() -> None:
    expected = [
        PROJECT_ROOT / "SPEC.md",
        PROJECT_ROOT / "thesis_log.md",
        PROJECT_ROOT / "manual_inputs.yaml",
        PROJECT_ROOT / "pyproject.toml",
        PROJECT_ROOT / "requirements.txt",
        DEFAULT_CONFIG_DIR / "universo.yaml",
        DEFAULT_CONFIG_DIR / "xbrl_tags.yaml",
        DEFAULT_CONFIG_DIR / "fx.yaml",
        DEFAULT_CONFIG_DIR / "limiares.yaml",
        DEFAULT_MIGRATIONS_DIR / "001_core.sql",
    ]
    for path in expected:
        assert path.exists(), f"Ficheiro obrigatório ausente: {path}"


def test_init_db_and_contract_invariants_12_cestas_40_ativos(tmp_path: Path) -> None:
    db_file = tmp_path / "terminal_test.db"
    conn = init_db(db_path=db_file)
    try:
        # 1. Contagem exata: 12 cestas (8 CENTRAL + 1 SATELITE + 2 CONTROLE + 1 ESTENDIDA) e 40 ativos
        rows = conn.execute(
            "SELECT grupo, COUNT(*) AS n FROM cfg_cestas GROUP BY grupo"
        ).fetchall()
        by_group = {r["grupo"]: r["n"] for r in rows}
        assert by_group == {"CENTRAL": 8, "SATELITE": 1, "CONTROLE": 2, "ESTENDIDA": 1}

        total_ativos = conn.execute("SELECT COUNT(*) FROM cfg_ativos").fetchone()[0]
        assert total_ativos == 40

        # 2. Composição exata das 12 cestas do contrato
        expected_cestas = {
            "COMPUTE_FOUNDRY": {"NVDA", "AMD", "TSM", "ASML"},
            "MEMORIA_PACKAGING": {"MU", "ASX", "AMKR"},
            "REDES_OPTICA": {"AVGO", "MRVL", "COHR", "LITE"},
            "ENERGIA_ELETRICA": {"VRT", "ETN", "GEV", "VST"},
            "HYPERSCALERS": {"MSFT", "AMZN", "GOOGL", "META"},
            "SW_INCUMBENTES": {"NOW", "CRM"},
            "SW_USAGE_BASED": {"SNOW", "DDOG", "MDB", "NET"},
            "CIBERSEGURANCA": {"CRWD", "PANW"},
            "ROBOTICA": {"ROK", "ABB", "FANUY"},
            "CTRL_SP500_EW": {"RSP"},
            "CTRL_SEMIS_EX_CESTA": {"TXN", "ADI", "QCOM", "INTC", "MCHP", "ON", "NXPI"},
            "ESTENDIDA_CREDITO": {"ORCL", "CRWV"},
        }
        actual_cestas: dict[str, set[str]] = {}
        for row in conn.execute("SELECT cesta_codigo, ticker FROM cfg_ativos").fetchall():
            actual_cestas.setdefault(row["cesta_codigo"], set()).add(row["ticker"])
        assert actual_cestas == expected_cestas

        # 3. Sem Biotech no MVP 1
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM cfg_cestas WHERE UPPER(codigo) LIKE '%BIOTECH%'"
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM cfg_limiares WHERE UPPER(chave) = 'KPI.P6.3'"
            ).fetchone()[0]
            == 0
        )

        # 4. Robótica: ROK (EDGAR) + ABB/FANUY (Camada A apenas, gap_max_dias_uteis = 3)
        rob = {
            r["ticker"]: dict(r)
            for r in conn.execute(
                "SELECT ticker, cobertura_edgar, camada_a_apenas, gap_max_dias_uteis, validar_simbolo_preco "
                "FROM cfg_ativos WHERE cesta_codigo = 'ROBOTICA'"
            ).fetchall()
        }
        assert rob["ROK"]["cobertura_edgar"] == 1
        assert rob["ROK"]["gap_max_dias_uteis"] == 1
        assert rob["ABB"]["cobertura_edgar"] == 0
        assert rob["ABB"]["camada_a_apenas"] == 1
        assert rob["ABB"]["gap_max_dias_uteis"] == 3
        assert rob["ABB"]["validar_simbolo_preco"] == 1
        assert rob["FANUY"]["cobertura_edgar"] == 0
        assert rob["FANUY"]["camada_a_apenas"] == 1
        assert rob["FANUY"]["gap_max_dias_uteis"] == 3

        # 5. Estendida/Crédito: entra_no_score = 0
        estendida = conn.execute(
            "SELECT grupo, entra_no_score FROM cfg_cestas WHERE codigo = 'ESTENDIDA_CREDITO'"
        ).fetchone()
        assert estendida["grupo"] == "ESTENDIDA"
        assert estendida["entra_no_score"] == 0

        # 6. FX explícito em cfg_fx e conversão
        assert pytest.approx(convert_to_usd(conn, 320.0, "TWD", 32.0)) == 10.0
        assert pytest.approx(convert_to_usd(conn, 100.0, "EUR", 1.10)) == 110.0
        assert pytest.approx(convert_to_usd(conn, 50.0, "USD")) == 50.0

        # 7. Idempotência de migrações e sync
        assert apply_migrations(conn) == []
        counts_again = sync_config_to_db(conn)
        assert counts_again["cfg_cestas"] == 12
        assert counts_again["cfg_ativos"] == 40
        assert counts_again["cfg_fx"] == 2
    finally:
        conn.close()


def test_append_only_blocks_update_and_delete_and_supports_idempotent_insert(tmp_path: Path) -> None:
    conn = init_db(db_path=tmp_path / "append_only.db")
    try:
        run_id = start_ingestion_run(conn, fonte="YFINANCE", tipo_execucao="TESTE")

        # --- precos_diarios: inserção idempotente + bloqueio UPDATE/DELETE ---
        insert_price_sql = """
            INSERT OR IGNORE INTO precos_diarios (
                ticker, data_pregao, fonte, close_bruto, fator_ajuste, run_id, coletado_em
            ) VALUES ('MSFT', '2026-01-02', 'YFINANCE', 420.0, 1.0, ?, '2026-01-03T00:00:00Z')
        """
        c1 = conn.execute(insert_price_sql, (run_id,))
        c2 = conn.execute(insert_price_sql, (run_id,))
        conn.commit()
        assert c1.rowcount == 1
        assert c2.rowcount == 0  # idempotente

        with pytest.raises(sqlite3.IntegrityError, match="UPDATE proibido"):
            conn.execute("UPDATE precos_diarios SET fator_ajuste = 0.99 WHERE ticker = 'MSFT'")
        with pytest.raises(sqlite3.IntegrityError, match="DELETE proibido"):
            conn.execute("DELETE FROM precos_diarios WHERE ticker = 'MSFT'")

        # Anexa nova revisão de fator_ajuste (ex.: dividendo/split) e valida view
        conn.execute(
            """
            INSERT INTO precos_diarios (
                ticker, data_pregao, fonte, close_bruto, fator_ajuste, run_id, coletado_em
            ) VALUES ('MSFT', '2026-01-02', 'YFINANCE', 420.0, 0.995, ?, '2026-02-01T00:00:00Z')
            """,
            (run_id,),
        )
        conn.commit()
        latest = conn.execute(
            "SELECT close_bruto, fator_ajuste, close_ajustado FROM vw_precos_diarios_atuais "
            "WHERE ticker = 'MSFT' AND data_pregao = '2026-01-02'"
        ).fetchone()
        assert latest["close_bruto"] == 420.0
        assert pytest.approx(latest["fator_ajuste"]) == 0.995
        assert pytest.approx(latest["close_ajustado"]) == 420.0 * 0.995

        # --- fx_series: bloqueio UPDATE/DELETE ---
        conn.execute(
            "INSERT INTO fx_series (serie_fred, moeda_origem, data_obs, taxa, run_id) "
            "VALUES ('DEXTAUS', 'TWD', '2026-01-02', 32.5, ?)",
            (run_id,),
        )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError, match="UPDATE proibido"):
            conn.execute("UPDATE fx_series SET taxa = 33.0 WHERE serie_fred = 'DEXTAUS'")
        with pytest.raises(sqlite3.IntegrityError, match="DELETE proibido"):
            conn.execute("DELETE FROM fx_series WHERE serie_fred = 'DEXTAUS'")

        # --- macro_series: bloqueio UPDATE/DELETE ---
        conn.execute(
            "INSERT INTO macro_series (serie_id, fonte, data_obs, valor, classe_dado, run_id) "
            "VALUES ('WPU1174', 'FRED', '2026-01-01', 350.0, 'A', ?)",
            (run_id,),
        )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError, match="UPDATE proibido"):
            conn.execute("UPDATE macro_series SET valor = 351.0 WHERE serie_id = 'WPU1174'")
        with pytest.raises(sqlite3.IntegrityError, match="DELETE proibido"):
            conn.execute("DELETE FROM macro_series WHERE serie_id = 'WPU1174'")

        # --- fatos_edgar: regra derivado->B, inserção idempotente, bloqueio UPDATE/DELETE ---
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO fatos_edgar (
                    ticker, cik, conceito, frame_calendario, ano_calendario, trimestre_calendario,
                    tipo_periodo, data_fim, valor, derivado, classe_dado, run_id
                ) VALUES ('MSFT', '0000789019', 'capex_caixa', 'CY2025Q4', 2025, 4,
                          'Q', '2025-12-31', 15000000000, 1, 'A', ?)
                """,
                (run_id,),
            )

        insert_edgar_sql = """
            INSERT OR IGNORE INTO fatos_edgar (
                ticker, cik, conceito, frame_calendario, ano_calendario, trimestre_calendario,
                tipo_periodo, data_fim, valor, accession_number, filed_at,
                derivado, formula_derivacao, classe_dado, in_sample, run_id
            ) VALUES ('MSFT', '0000789019', 'capex_caixa', 'CY2025Q4', 2025, 4,
                      'Q', '2025-12-31', 15000000000, '0000789019-26-000001', '2026-01-29',
                      1, 'FY - 9M_YTD', 'B', 1, ?)
        """
        e1 = conn.execute(insert_edgar_sql, (run_id,))
        e2 = conn.execute(insert_edgar_sql, (run_id,))
        conn.commit()
        assert e1.rowcount == 1
        assert e2.rowcount == 0  # idempotente

        with pytest.raises(sqlite3.IntegrityError, match="UPDATE proibido"):
            conn.execute("UPDATE fatos_edgar SET valor = 1 WHERE ticker = 'MSFT'")
        with pytest.raises(sqlite3.IntegrityError, match="DELETE proibido"):
            conn.execute("DELETE FROM fatos_edgar WHERE ticker = 'MSFT'")

        # --- inputs_manuais: bloqueio UPDATE/DELETE ---
        conn.execute(
            """
            INSERT INTO inputs_manuais (
                categoria, entidade, metrica, periodo, valor, moeda, valor_usd,
                classe_dado, fonte, data_publicacao, hash_origem, run_id
            ) VALUES ('RPO_BACKLOG', 'ORCL', 'RPO_TOTAL', '2025Q4', 130e9, 'USD', 130e9,
                      'A', 'ORCL Release', '2026-01-20', 'hash-orcl-1', ?)
            """,
            (run_id,),
        )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError, match="UPDATE proibido"):
            conn.execute("UPDATE inputs_manuais SET valor = 0 WHERE entidade = 'ORCL'")
        with pytest.raises(sqlite3.IntegrityError, match="DELETE proibido"):
            conn.execute("DELETE FROM inputs_manuais WHERE entidade = 'ORCL'")

        # Regras de cobertura na falseabilidade e teto ALERTA no Sinal 5
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO falseabilidade_estado (
                    condicao_id, periodo_referencia, estado, cobertura_ok, run_id
                ) VALUES ('F1', '2025Q4', 'SATISFEITA', 0, ?)
                """,
                (run_id,),
            )

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO sinais_compostos_estado (
                    sinal_id, variante, periodo_referencia, estado, cobertura_ok, run_id
                ) VALUES ('S5', 'E', '2025Q4', 'DISPARADO', 1, ?)
                """,
                (run_id,),
            )

        finish_ingestion_run(conn, run_id, status="SUCESSO", registros_inseridos=5)
        run_row = conn.execute(
            "SELECT status, registros_inseridos FROM ingestao_runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        assert run_row["status"] == "SUCESSO"
        assert run_row["registros_inseridos"] == 5
    finally:
        conn.close()


def test_pit_select_financeiro_precedence_and_cutoff(tmp_path: Path) -> None:
    conn = init_db(db_path=tmp_path / "pit.db")
    try:
        run_id = start_ingestion_run(conn, fonte="TESTE_PIT", tipo_execucao="TESTE")

        # 1. MANUAL publicado em 2026-01-25, mas coletado/registado DEPOIS do EDGAR (2026-03-10)
        conn.execute(
            """
            INSERT INTO inputs_manuais (
                categoria, entidade, metrica, periodo, valor, moeda, valor_usd,
                classe_dado, fonte, data_publicacao, hash_origem, run_id, registrado_em
            ) VALUES (
                'RPO_BACKLOG', 'MSFT', 'RPO_TOTAL', '2025Q4', 295000000000, 'USD', 295000000000,
                'A', 'MSFT Release', '2026-01-25', 'h-msft-manual-1', ?, '2026-03-10T12:00:00Z'
            )
            """,
            (run_id,),
        )

        # 2. EDGAR publicado em 2026-02-01 com duas revisões de coleta (ambas ANTERIORES ao registrado_em do MANUAL)
        conn.execute(
            """
            INSERT INTO fatos_edgar (
                ticker, cik, conceito, frame_calendario, ano_calendario, trimestre_calendario,
                tipo_periodo, data_fim, valor, accession_number, filed_at,
                derivado, classe_dado, run_id, coletado_em
            ) VALUES (
                'MSFT', '0000789019', 'rpo_total', 'CY2025Q4', 2025, 4,
                'Q', '2025-12-31', 298000000000, 'acc-1', '2026-02-01',
                0, 'A', ?, '2026-02-02T00:00:00Z'
            )
            """,
            (run_id,),
        )
        conn.execute(
            """
            INSERT INTO fatos_edgar (
                ticker, cik, conceito, frame_calendario, ano_calendario, trimestre_calendario,
                tipo_periodo, data_fim, valor, accession_number, filed_at,
                derivado, classe_dado, run_id, coletado_em
            ) VALUES (
                'MSFT', '0000789019', 'rpo_total', 'CY2025Q4', 2025, 4,
                'Q', '2025-12-31', 299500000000, 'acc-2', '2026-02-01',
                0, 'A', ?, '2026-02-05T00:00:00Z'
            )
            """,
            (run_id,),
        )
        conn.commit()

        # Antes de 2026-01-25: nada publicado ainda (PiT estrito)
        res_before = pit_select_financeiro(
            conn, "2026-01-24", tickers=["MSFT"], conceitos=["rpo_total"], periodos=["2025Q4"]
        )
        assert res_before == []

        # Em 2026-01-28: apenas MANUAL publicado -> retorna MANUAL
        res_mid = pit_select_financeiro(
            conn, "2026-01-28", tickers=["MSFT"], conceitos=["rpo_total"], periodos=["2025Q4"]
        )
        assert len(res_mid) == 1
        assert res_mid[0]["origem"] == "MANUAL"
        assert res_mid[0]["valor"] == 295000000000

        # Em 2026-03-15: ambos publicados e MANUAL tem coletado_em mais recente (2026-03-10 > 2026-02-05),
        # mas EDGAR vence estritamente (EDGAR > MANUAL antes de MAX(coletado_em)),
        # e entre os dois registos EDGAR prevalece o de coletado_em mais recente (299.5B).
        res_after = pit_select_financeiro(
            conn, "2026-03-15", tickers=["MSFT"], conceitos=["rpo_total"], periodos=["2025Q4"]
        )
        assert len(res_after) == 1
        assert res_after[0]["origem"] == "EDGAR"
        assert res_after[0]["valor"] == 299500000000
        assert res_after[0]["coletado_em"] == "2026-02-05T00:00:00Z"
    finally:
        conn.close()


def test_sync_manual_inputs_foreign_gross_profit_and_idempotent(tmp_path: Path) -> None:
    conn = init_db(db_path=tmp_path / "manual.db")
    sample_yaml = tmp_path / "manual_sample.yaml"
    sample_yaml.write_text(
        yaml.safe_dump(
            {
                "versao": "1.1",
                "emissores_estrangeiros_3_campos": [
                    {
                        "ticker": "TSM",
                        "periodo": "2025Q4",
                        "moeda": "TWD",
                        "receita": 868460000000,
                        "capex": 362000000000,
                        "cfo": 520000000000,
                        "GrossProfit": 512000000000,
                        "classe_dado": "A",
                        "in_sample": True,
                        "fonte": "TSMC Q4 Release",
                        "data_publicacao": "2026-01-16",
                    },
                    {
                        "ticker": "ASML",
                        "periodo": "2025Q4",
                        "moeda": "EUR",
                        "receita": 9263000000,
                        "capex": 410000000,
                        "GrossProfit": 4790000000,
                        "classe_dado": "A",
                        "in_sample": True,
                        "fonte": "ASML Q4 Release",
                        "data_publicacao": "2026-01-29",
                    },
                    {
                        "ticker": "ASX",
                        "periodo": "2025Q4",
                        "moeda": "TWD",
                        "receita": 162264000000,
                        "capex": 25000000000,
                        "GrossProfit": 26600000000,
                        "classe_dado": "A",
                        "in_sample": True,
                        "fonte": "ASE Q4 Release",
                        "data_publicacao": "2026-02-05",
                    },
                ],
                "tsmc_receita_mensal": [
                    {
                        "periodo": "2025-12",
                        "valor_twd": 278163000000,
                        "classe_dado": "A",
                        "in_sample": True,
                        "fonte": "TSMC IR",
                        "data_publicacao": "2026-01-10",
                    }
                ],
                "vida_util_servidores": [
                    {
                        "ticker": "META",
                        "data_efetiva": "2025-01-01",
                        "periodo_quebra": "2025Q1",
                        "vida_util_anterior_anos": 5.0,
                        "vida_util_nova_anos": 5.5,
                        "fonte": "META 10-K",
                    }
                ],
                "flags_circularidade": [
                    {
                        "ticker": "CRWV",
                        "contraparte": "NVDA",
                        "periodo": "2025Q1",
                        "tipo_evento": "VENDOR_FINANCING",
                        "fonte_documento": "S-1",
                        "resumo": "Exemplo de teste unitário.",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    try:
        # TSM (4) + ASML (3) + ASX (3) + TSMC mensal (1) = 11 inputs_manuais
        first = sync_manual_inputs_to_db(conn, manual_inputs_path=sample_yaml)
        assert first == {
            "inputs_manuais": 11,
            "vida_util_servidores": 1,
            "flags_circularidade": 1,
        }
        second = sync_manual_inputs_to_db(conn, manual_inputs_path=sample_yaml)
        assert second == {
            "inputs_manuais": 0,
            "vida_util_servidores": 0,
            "flags_circularidade": 0,
        }

        # Consulta PiT de GrossProfit dos 3 estrangeiros (TSM, ASML, ASX) em 2026-02-10
        gp_rows = pit_select_financeiro(
            conn,
            "2026-02-10",
            tickers=["TSM", "ASML", "ASX"],
            conceitos=["GrossProfit"],
            periodos=["2025Q4"],
        )
        assert {r["ticker"] for r in gp_rows} == {"TSM", "ASML", "ASX"}
        assert all(r["conceito"] == "lucro_bruto" for r in gp_rows)
        assert all(r["metrica_original"] == "GrossProfit" for r in gp_rows)
        assert all(r["origem"] == "MANUAL" for r in gp_rows)
    finally:
        conn.close()


def test_migration_checksum_mismatch_raises(tmp_path: Path) -> None:
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    mig_file = mig_dir / "001_test.sql"
    mig_file.write_text("CREATE TABLE demo (id INTEGER PRIMARY KEY);", encoding="utf-8")

    conn = get_connection(tmp_path / "mig.db")
    try:
        assert apply_migrations(conn, migrations_dir=mig_dir) == ["001_test.sql"]
        mig_file.write_text("CREATE TABLE demo (id INTEGER PRIMARY KEY, x TEXT);", encoding="utf-8")
        with pytest.raises(RuntimeError, match="Checksum divergente"):
            apply_migrations(conn, migrations_dir=mig_dir)
    finally:
        conn.close()
