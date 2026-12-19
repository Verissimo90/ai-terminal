"""Camada de acesso SQLite, migrações e sincronização de configurações YAML (Bloco 1 - MVP 1)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = PROJECT_ROOT / "db" / "terminal.db"
DEFAULT_MIGRATIONS_DIR = PROJECT_ROOT / "db" / "migrations"
DEFAULT_CONFIG_DIR = PROJECT_ROOT / "config"
DEFAULT_MANUAL_INPUTS_PATH = PROJECT_ROOT / "manual_inputs.yaml"


def utc_now_iso() -> str:
    """Retorna timestamp UTC em formato ISO-8601 com sufixo Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _stable_hash(payload: dict[str, Any]) -> str:
    serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return _sha256_text(serialized)


def load_yaml(path: Path | str) -> dict[str, Any]:
    """Lê um ficheiro YAML e garante que a raiz é um mapeamento."""
    file_path = Path(path)
    with file_path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"Esperado mapeamento YAML na raiz de {file_path}, obtido {type(data).__name__}.")
    return data


def get_connection(db_path: Path | str | None = None) -> sqlite3.Connection:
    """Abre conexão SQLite com foreign keys e WAL configurados."""
    if db_path is None:
        env_path = os.environ.get("TERMINAL_DB_PATH")
        resolved: Path | str = Path(env_path) if env_path else DEFAULT_DB_PATH
    else:
        resolved = db_path

    is_memory = str(resolved) == ":memory:" or str(resolved).startswith("file::memory:")
    if not is_memory:
        resolved_path = Path(resolved)
        resolved_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(resolved_path))
    else:
        conn = sqlite3.connect(str(resolved))

    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    if not is_memory:
        conn.execute("PRAGMA journal_mode = WAL;")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Context manager transacional atômico para SQLite."""
    if conn.in_transaction:
        yield conn
        return
    try:
        conn.execute("BEGIN")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _split_sql_statements(sql_script: str) -> list[str]:
    """Divide script SQL em instruções completas, preservando blocos CREATE TRIGGER ... BEGIN ... END."""
    statements: list[str] = []
    buffer: list[str] = []
    for line in sql_script.splitlines(keepends=True):
        buffer.append(line)
        candidate = "".join(buffer)
        if sqlite3.complete_statement(candidate):
            cleaned = candidate.strip()
            if cleaned and not _is_comment_only(cleaned):
                statements.append(cleaned)
            buffer = []
    tail = "".join(buffer).strip()
    if tail and not _is_comment_only(tail):
        raise ValueError(f"Instrução SQL incompleta no final da migração: {tail[:120]!r}")
    return statements


def _is_comment_only(sql: str) -> bool:
    for line in sql.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("--"):
            return False
    return True


def _ensure_migrations_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version TEXT PRIMARY KEY,
            filename TEXT NOT NULL,
            checksum TEXT NOT NULL,
            applied_at TEXT NOT NULL
        );
        """
    )
    if conn.in_transaction:
        conn.commit()


def apply_migrations(
    conn: sqlite3.Connection,
    migrations_dir: Path | str = DEFAULT_MIGRATIONS_DIR,
) -> list[str]:
    """Aplica migrações *.sql pendentes em ordem lexicográfica com validação de checksum."""
    mig_dir = Path(migrations_dir)
    if not mig_dir.exists():
        raise FileNotFoundError(f"Diretório de migrações não encontrado: {mig_dir}")

    _ensure_migrations_table(conn)

    applied_rows = conn.execute(
        "SELECT version, filename, checksum FROM schema_migrations"
    ).fetchall()
    applied_by_version = {row["version"]: row for row in applied_rows}

    newly_applied: list[str] = []
    sql_files = sorted(mig_dir.glob("*.sql"))

    for sql_file in sql_files:
        version = sql_file.stem
        content = sql_file.read_text(encoding="utf-8")
        checksum = _sha256_text(content)

        if version in applied_by_version:
            recorded = applied_by_version[version]["checksum"]
            if recorded != checksum:
                raise RuntimeError(
                    f"Checksum divergente para migração já aplicada '{sql_file.name}': "
                    f"esperado {recorded}, atual {checksum}."
                )
            continue

        statements = _split_sql_statements(content)
        with transaction(conn):
            for stmt in statements:
                conn.execute(stmt)
            conn.execute(
                """
                INSERT INTO schema_migrations (version, filename, checksum, applied_at)
                VALUES (?, ?, ?, ?)
                """,
                (version, sql_file.name, checksum, utc_now_iso()),
            )
        newly_applied.append(sql_file.name)

    return newly_applied


def _validate_universo_contract(universo: dict[str, Any]) -> None:
    cestas = universo.get("cestas", [])
    ativos = universo.get("ativos", [])

    if not cestas or not ativos:
        raise ValueError("universo.yaml deve conter 'cestas' e 'ativos' não vazios.")

    cesta_codigos: set[str] = set()
    cesta_grupos: dict[str, str] = {}
    grupos_count = {"CENTRAL": 0, "SATELITE": 0, "CONTROLE": 0, "ESTENDIDA": 0}
    for cesta in cestas:
        codigo = cesta["codigo"]
        if not isinstance(codigo, str) or not codigo.strip():
            raise ValueError(f"Código de cesta deve ser string não vazia em universo.yaml: {codigo!r}")
        if codigo in cesta_codigos:
            raise ValueError(f"Código de cesta duplicado em universo.yaml: {codigo}")
        if "BIOTECH" in codigo.upper():
            raise ValueError("Biotech (P6.3) está adiada para pós-MVP 2 e não pode existir no MVP 1.")
        cesta_codigos.add(codigo)

        grupo = cesta["grupo"]
        if grupo not in grupos_count:
            raise ValueError(f"Grupo inválido na cesta {codigo}: {grupo}")
        cesta_grupos[codigo] = grupo
        grupos_count[grupo] += 1

        if grupo in ("CONTROLE", "ESTENDIDA") and cesta.get("entra_no_score", False):
            raise ValueError(f"Cesta '{codigo}' ({grupo}) deve ter entra_no_score = false.")

    if (
        grupos_count["CENTRAL"] != 8
        or grupos_count["SATELITE"] != 1
        or grupos_count["CONTROLE"] != 2
        or grupos_count["ESTENDIDA"] != 1
    ):
        raise ValueError(
            "Contrato v1.1 exige 8 cestas CENTRAL + 1 SATELITE + 2 CONTROLE + 1 ESTENDIDA (12 cestas); "
            f"encontrado {grupos_count}."
        )

    tickers: set[str] = set()
    ativos_por_cesta: dict[str, int] = {c: 0 for c in cesta_codigos}
    for ativo in ativos:
        ticker = ativo["ticker"]
        if not isinstance(ticker, str) or not ticker.strip():
            raise ValueError(
                f"Ticker deve ser string não vazia em universo.yaml (use aspas para símbolos como \"ON\"): {ticker!r}"
            )
        if ticker in tickers:
            raise ValueError(f"Ticker duplicado em universo.yaml: {ticker}")
        tickers.add(ticker)
        if ativo["cesta"] not in cesta_codigos:
            raise ValueError(f"Ativo '{ticker}' referencia cesta inexistente '{ativo['cesta']}'.")
        ativos_por_cesta[ativo["cesta"]] += 1

    if len(tickers) != 40:
        raise ValueError(f"Contrato v1.1 exige exatamente 40 ativos; encontrado {len(tickers)}.")

    for codigo, grupo in cesta_grupos.items():
        if grupo in ("CENTRAL", "SATELITE", "ESTENDIDA") and ativos_por_cesta[codigo] < 2:
            raise ValueError(
                f"Cesta '{codigo}' ({grupo}) deve ter pelo menos 2 ativos; encontrado {ativos_por_cesta[codigo]}."
            )


def _validate_fx_contract(fx_cfg: dict[str, Any]) -> None:
    pares = {par["moeda_origem"]: par for par in fx_cfg.get("pares", [])}
    expected = {
        "TWD": ("DEXTAUS", "MOEDA_LOCAL_POR_USD", "DIVIDIR"),
        "EUR": ("DEXUSEU", "USD_POR_MOEDA_LOCAL", "MULTIPLICAR"),
    }
    for moeda, (serie, convencao, operacao) in expected.items():
        if moeda not in pares:
            raise ValueError(f"Par FX obrigatório ausente em fx.yaml: {moeda}")
        par = pares[moeda]
        if (
            par.get("serie_fred") != serie
            or par.get("convencao_cotacao") != convencao
            or par.get("operacao_para_usd") != operacao
        ):
            raise ValueError(
                f"Contrato FX violado para {moeda}: esperado ({serie}, {convencao}, {operacao}), "
                f"obtido ({par.get('serie_fred')}, {par.get('convencao_cotacao')}, {par.get('operacao_para_usd')})."
            )


def sync_config_to_db(
    conn: sqlite3.Connection,
    config_dir: Path | str = DEFAULT_CONFIG_DIR,
) -> dict[str, int]:
    """Sincroniza os ficheiros config/*.yaml para as tabelas cfg_* no SQLite."""
    cfg_dir = Path(config_dir)
    universo = load_yaml(cfg_dir / "universo.yaml")
    fx_cfg = load_yaml(cfg_dir / "fx.yaml")
    xbrl_cfg = load_yaml(cfg_dir / "xbrl_tags.yaml")
    limiares_cfg = load_yaml(cfg_dir / "limiares.yaml")

    _validate_universo_contract(universo)
    _validate_fx_contract(fx_cfg)

    now = utc_now_iso()
    counts = {
        "cfg_cestas": 0,
        "cfg_benchmarks": 0,
        "cfg_ativos": 0,
        "cfg_fx": 0,
        "cfg_xbrl_tags": 0,
        "cfg_limiares": 0,
    }

    with transaction(conn):
        for cesta in universo["cestas"]:
            conn.execute(
                """
                INSERT INTO cfg_cestas (
                    codigo, nome, grupo, pilar, cadeia_valor, entra_no_score,
                    metodo_calculo, data_inclusao, racional, ativa, atualizado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(codigo) DO UPDATE SET
                    nome = excluded.nome,
                    grupo = excluded.grupo,
                    pilar = excluded.pilar,
                    cadeia_valor = excluded.cadeia_valor,
                    entra_no_score = excluded.entra_no_score,
                    metodo_calculo = excluded.metodo_calculo,
                    data_inclusao = excluded.data_inclusao,
                    racional = excluded.racional,
                    ativa = 1,
                    atualizado_em = excluded.atualizado_em
                """,
                (
                    cesta["codigo"],
                    cesta["nome"],
                    cesta["grupo"],
                    str(cesta["pilar"]),
                    cesta["cadeia_valor"],
                    1 if cesta.get("entra_no_score") else 0,
                    cesta.get("metodo_calculo", universo.get("metodo_cestas", "EW_DIARIO_V1")),
                    cesta["data_inclusao"],
                    cesta["racional"],
                    now,
                ),
            )
            counts["cfg_cestas"] += 1

        for bench in universo.get("benchmarks", []):
            conn.execute(
                """
                INSERT INTO cfg_benchmarks (
                    codigo, nome, ticker_fonte_preco, ticker_stooq, ativo, atualizado_em
                ) VALUES (?, ?, ?, ?, 1, ?)
                ON CONFLICT(codigo) DO UPDATE SET
                    nome = excluded.nome,
                    ticker_fonte_preco = excluded.ticker_fonte_preco,
                    ticker_stooq = excluded.ticker_stooq,
                    ativo = 1,
                    atualizado_em = excluded.atualizado_em
                """,
                (
                    bench["codigo"],
                    bench["nome"],
                    bench["ticker_fonte_preco"],
                    bench.get("ticker_stooq"),
                    now,
                ),
            )
            counts["cfg_benchmarks"] += 1

        for ativo in universo["ativos"]:
            flags_json = json.dumps(ativo.get("flags", {}), sort_keys=True, ensure_ascii=False)
            conn.execute(
                """
                INSERT INTO cfg_ativos (
                    ticker, nome, cesta_codigo, cik, ticker_fonte_preco, ticker_stooq,
                    validar_simbolo_preco, cobertura_edgar, emissor_estrangeiro, padrao_contabil,
                    moeda_reporte, camada_a_apenas, otc, gap_max_dias_uteis, exposicao_mista,
                    nota_exposicao, data_inclusao, racional, flags_json, ativo, atualizado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(ticker) DO UPDATE SET
                    nome = excluded.nome,
                    cesta_codigo = excluded.cesta_codigo,
                    cik = excluded.cik,
                    ticker_fonte_preco = excluded.ticker_fonte_preco,
                    ticker_stooq = excluded.ticker_stooq,
                    validar_simbolo_preco = excluded.validar_simbolo_preco,
                    cobertura_edgar = excluded.cobertura_edgar,
                    emissor_estrangeiro = excluded.emissor_estrangeiro,
                    padrao_contabil = excluded.padrao_contabil,
                    moeda_reporte = excluded.moeda_reporte,
                    camada_a_apenas = excluded.camada_a_apenas,
                    otc = excluded.otc,
                    gap_max_dias_uteis = excluded.gap_max_dias_uteis,
                    exposicao_mista = excluded.exposicao_mista,
                    nota_exposicao = excluded.nota_exposicao,
                    data_inclusao = excluded.data_inclusao,
                    racional = excluded.racional,
                    flags_json = excluded.flags_json,
                    ativo = 1,
                    atualizado_em = excluded.atualizado_em
                """,
                (
                    ativo["ticker"],
                    ativo["nome"],
                    ativo["cesta"],
                    ativo.get("cik"),
                    ativo.get("ticker_fonte_preco", ativo["ticker"]),
                    ativo.get("ticker_stooq"),
                    1 if ativo.get("validar_simbolo_preco", False) else 0,
                    1 if ativo.get("cobertura_edgar", False) else 0,
                    1 if ativo.get("emissor_estrangeiro", False) else 0,
                    ativo.get("padrao_contabil", "US_GAAP"),
                    ativo.get("moeda_reporte", "USD"),
                    1 if ativo.get("camada_a_apenas", False) else 0,
                    1 if ativo.get("otc", False) else 0,
                    int(ativo.get("gap_max_dias_uteis", 1)),
                    1 if ativo.get("exposicao_mista", False) else 0,
                    ativo.get("nota_exposicao"),
                    ativo["data_inclusao"],
                    ativo["racional"],
                    flags_json,
                    now,
                ),
            )
            counts["cfg_ativos"] += 1

        for par in fx_cfg.get("pares", []):
            conn.execute(
                """
                INSERT INTO cfg_fx (
                    moeda_origem, moeda_destino, fonte, serie_fred, convencao_cotacao,
                    operacao_para_usd, agregacao_fluxo, agregacao_saldo, formula_explicita,
                    observacao, atualizado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(moeda_origem) DO UPDATE SET
                    moeda_destino = excluded.moeda_destino,
                    fonte = excluded.fonte,
                    serie_fred = excluded.serie_fred,
                    convencao_cotacao = excluded.convencao_cotacao,
                    operacao_para_usd = excluded.operacao_para_usd,
                    agregacao_fluxo = excluded.agregacao_fluxo,
                    agregacao_saldo = excluded.agregacao_saldo,
                    formula_explicita = excluded.formula_explicita,
                    observacao = excluded.observacao,
                    atualizado_em = excluded.atualizado_em
                """,
                (
                    par["moeda_origem"],
                    par.get("moeda_destino", "USD"),
                    par.get("fonte", "FRED"),
                    par["serie_fred"],
                    par["convencao_cotacao"],
                    par["operacao_para_usd"],
                    par.get("agregacao_fluxo", "MEDIA_PERIODO"),
                    par.get("agregacao_saldo", "FIM_PERIODO"),
                    par["formula_explicita"],
                    par.get("observacao"),
                    now,
                ),
            )
            counts["cfg_fx"] += 1

        # Recria tabela de tags XBRL de forma determinística a partir de xbrl_tags.yaml
        conn.execute("DELETE FROM cfg_xbrl_tags")
        padrao = xbrl_cfg.get("padrao", {})
        for conceito, spec in padrao.items():
            for idx, item in enumerate(spec.get("tags", []), start=1):
                conn.execute(
                    """
                    INSERT INTO cfg_xbrl_tags (
                        emissor_ticker, conceito, prioridade, taxonomia, tag_xbrl,
                        tipo_fluxo, unidade, derivar_q4, observacao, atualizado_em
                    ) VALUES ('*', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        conceito,
                        idx,
                        item.get("taxonomia", "us-gaap"),
                        item["tag"],
                        spec["tipo_fluxo"],
                        spec.get("unidade", "USD"),
                        1 if spec.get("derivar_q4", False) else 0,
                        spec.get("observacao"),
                        now,
                    ),
                )
                counts["cfg_xbrl_tags"] += 1

        for emissor, conceitos in xbrl_cfg.get("emissores", {}).items():
            for conceito, tags in conceitos.items():
                if conceito not in padrao:
                    raise ValueError(
                        f"Emissor '{emissor}' define conceito desconhecido em xbrl_tags.yaml: '{conceito}'."
                    )
                base = padrao[conceito]
                for idx, item in enumerate(tags, start=1):
                    conn.execute(
                        """
                        INSERT INTO cfg_xbrl_tags (
                            emissor_ticker, conceito, prioridade, taxonomia, tag_xbrl,
                            tipo_fluxo, unidade, derivar_q4, observacao, atualizado_em
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            emissor,
                            conceito,
                            idx,
                            item.get("taxonomia", "us-gaap"),
                            item["tag"],
                            base["tipo_fluxo"],
                            base.get("unidade", "USD"),
                            1 if base.get("derivar_q4", False) else 0,
                            base.get("observacao"),
                            now,
                        ),
                    )
                    counts["cfg_xbrl_tags"] += 1

        versao_contrato = str(limiares_cfg.get("versao", "1.1"))
        limiares_entries = _flatten_limiares(limiares_cfg)
        for chave, categoria, valor, status in limiares_entries:
            conn.execute(
                """
                INSERT INTO cfg_limiares (
                    chave, categoria, valor_json, status_calibracao, versao_contrato, atualizado_em
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(chave) DO UPDATE SET
                    categoria = excluded.categoria,
                    valor_json = excluded.valor_json,
                    status_calibracao = excluded.status_calibracao,
                    versao_contrato = excluded.versao_contrato,
                    atualizado_em = excluded.atualizado_em
                """,
                (
                    chave,
                    categoria,
                    json.dumps(valor, sort_keys=True, ensure_ascii=False),
                    status,
                    versao_contrato,
                    now,
                ),
            )
            counts["cfg_limiares"] += 1

    return counts


def _flatten_limiares(limiares_cfg: dict[str, Any]) -> list[tuple[str, str, Any, str]]:
    """Extrai blocos de limiares.yaml para armazenamento estruturado em cfg_limiares."""
    rows: list[tuple[str, str, Any, str]] = []
    for section in ("estatistica", "camada_a_preco", "series_macro_fred"):
        if section in limiares_cfg:
            rows.append((section, section, limiares_cfg[section], "PENDENTE_CALIBRACAO"))

    for kpi_id, spec in limiares_cfg.get("kpis", {}).items():
        if kpi_id.upper() == "P6.3":
            raise ValueError("KPI P6.3 (Biotech) está adiado para pós-MVP 2 e não pode existir no MVP 1.")
        status = spec.get("status_calibracao", "PENDENTE_CALIBRACAO")
        rows.append((f"kpi.{kpi_id}", "KPI", spec, status))

    falseabilidade = limiares_cfg.get("falseabilidade", {})
    for cond_id, spec in falseabilidade.get("condicoes", {}).items():
        rows.append((f"falseabilidade.{cond_id}", "FALSEABILIDADE", spec, "FIXO_CONTRATO"))
    if "regra_leitura" in falseabilidade:
        rows.append(("falseabilidade.regra_leitura", "FALSEABILIDADE", falseabilidade["regra_leitura"], "FIXO_CONTRATO"))

    sinais = limiares_cfg.get("sinais_compostos", {})
    if "regras_globais" in sinais:
        rows.append(("sinais.regras_globais", "SINAIS_COMPOSTOS", sinais["regras_globais"], "FIXO_CONTRATO"))
    for sinal_id in ("S1", "S2", "S3", "S4", "S5"):
        if sinal_id in sinais:
            spec = sinais[sinal_id]
            status = spec.get("status_calibracao", "PENDENTE_CALIBRACAO")
            rows.append((f"sinais.{sinal_id}", "SINAIS_COMPOSTOS", spec, status))

    return rows


def sync_manual_inputs_to_db(
    conn: sqlite3.Connection,
    manual_inputs_path: Path | str = DEFAULT_MANUAL_INPUTS_PATH,
    run_id: int | None = None,
) -> dict[str, int]:
    """Importa entradas de manual_inputs.yaml de forma append-only e idempotente."""
    path = Path(manual_inputs_path)
    if not path.exists():
        return {"inputs_manuais": 0, "vida_util_servidores": 0, "flags_circularidade": 0}

    data = load_yaml(path)
    now = utc_now_iso()
    inserted = {"inputs_manuais": 0, "vida_util_servidores": 0, "flags_circularidade": 0}

    def _insert_manual(
        categoria: str,
        entidade: str,
        metrica: str,
        periodo: str,
        valor: float,
        moeda: str,
        valor_usd: float | None,
        classe_dado: str,
        is_proxy: bool,
        in_sample: bool,
        fonte: str,
        data_publicacao: str | None,
        observacao: str | None,
        raw_entry: dict[str, Any],
    ) -> None:
        hash_origem = _stable_hash(
            {
                "categoria": categoria,
                "entidade": entidade,
                "metrica": metrica,
                "periodo": periodo,
                "valor": float(valor),
                "moeda": moeda,
                "fonte": fonte,
                "raw": raw_entry,
            }
        )
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO inputs_manuais (
                categoria, entidade, metrica, periodo, valor, moeda, valor_usd,
                classe_dado, is_proxy, in_sample, fonte, data_publicacao, observacao,
                hash_origem, run_id, registrado_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                categoria,
                entidade,
                metrica,
                str(periodo),
                float(valor),
                moeda,
                float(valor_usd) if valor_usd is not None else None,
                classe_dado,
                1 if is_proxy else 0,
                1 if in_sample else 0,
                fonte,
                data_publicacao,
                observacao,
                hash_origem,
                run_id,
                now,
            ),
        )
        if cur.rowcount > 0:
            inserted["inputs_manuais"] += 1

    with transaction(conn):
        for entry in data.get("receita_nuvem_trimestral", []) or []:
            _insert_manual(
                categoria="RECEITA_NUVEM",
                entidade=entry["ticker"],
                metrica=entry.get("metrica", "RECEITA_NUVEM"),
                periodo=entry["periodo"],
                valor=entry["valor_usd"],
                moeda="USD",
                valor_usd=entry["valor_usd"],
                classe_dado=entry.get("classe_dado", "C"),
                is_proxy=bool(entry.get("is_proxy", False)),
                in_sample=bool(entry.get("in_sample", False)),
                fonte=entry["fonte"],
                data_publicacao=entry.get("data_publicacao"),
                observacao=entry.get("observacao"),
                raw_entry=entry,
            )

        for entry in data.get("rpo_backlog_trimestral", []) or []:
            _insert_manual(
                categoria="RPO_BACKLOG",
                entidade=entry["ticker"],
                metrica=entry.get("metrica", "RPO_TOTAL"),
                periodo=entry["periodo"],
                valor=entry["valor_usd"],
                moeda="USD",
                valor_usd=entry["valor_usd"],
                classe_dado=entry.get("classe_dado", "A"),
                is_proxy=bool(entry.get("is_proxy", False)),
                in_sample=bool(entry.get("in_sample", False)),
                fonte=entry["fonte"],
                data_publicacao=entry.get("data_publicacao"),
                observacao=entry.get("observacao"),
                raw_entry=entry,
            )

        for entry in data.get("emissores_estrangeiros_3_campos", []) or []:
            moeda = entry["moeda"]
            campos_estrangeiros = (
                ("receita", "RECEITA", "receita_usd"),
                ("capex", "CAPEX", "capex_usd"),
                ("cfo", "CFO", "cfo_usd"),
                ("GrossProfit", "GrossProfit", "GrossProfit_usd"),
                ("lucro_bruto", "GrossProfit", "lucro_bruto_usd"),
            )
            seen_metricas: set[str] = set()
            for campo, metrica_nome, campo_usd in campos_estrangeiros:
                if campo in entry and entry[campo] is not None and metrica_nome not in seen_metricas:
                    seen_metricas.add(metrica_nome)
                    _insert_manual(
                        categoria="ESTRANGEIRO_3_CAMPOS",
                        entidade=entry["ticker"],
                        metrica=metrica_nome,
                        periodo=entry["periodo"],
                        valor=entry[campo],
                        moeda=moeda,
                        valor_usd=entry.get(campo_usd),
                        classe_dado=entry.get("classe_dado", "A"),
                        is_proxy=False,
                        in_sample=bool(entry.get("in_sample", False)),
                        fonte=entry["fonte"],
                        data_publicacao=entry.get("data_publicacao"),
                        observacao=entry.get("observacao"),
                        raw_entry={"campo": metrica_nome, **entry},
                    )

        for entry in data.get("tsmc_receita_mensal", []) or []:
            _insert_manual(
                categoria="TSMC_RECEITA_MENSAL",
                entidade="TSM",
                metrica="RECEITA_MENSAL_TWD",
                periodo=entry["periodo"],
                valor=entry["valor_twd"],
                moeda="TWD",
                valor_usd=entry.get("valor_usd"),
                classe_dado=entry.get("classe_dado", "A"),
                is_proxy=False,
                in_sample=bool(entry.get("in_sample", False)),
                fonte=entry["fonte"],
                data_publicacao=entry.get("data_publicacao"),
                observacao=entry.get("observacao"),
                raw_entry=entry,
            )

        for entry in data.get("arr_ciberseguranca", []) or []:
            _insert_manual(
                categoria="ARR_CIBER",
                entidade=entry["ticker"],
                metrica=entry.get("metrica", "ARR"),
                periodo=entry["periodo"],
                valor=entry["valor_usd"],
                moeda="USD",
                valor_usd=entry["valor_usd"],
                classe_dado=entry.get("classe_dado", "A"),
                is_proxy=False,
                in_sample=bool(entry.get("in_sample", False)),
                fonte=entry["fonte"],
                data_publicacao=entry.get("data_publicacao"),
                observacao=entry.get("observacao"),
                raw_entry=entry,
            )

        for entry in data.get("arr_privados", []) or []:
            _insert_manual(
                categoria="ARR_PRIVADO",
                entidade=entry["entidade"],
                metrica=entry.get("metrica", "ARR_DECLARADO"),
                periodo=entry["periodo"],
                valor=entry["valor_usd"],
                moeda="USD",
                valor_usd=entry["valor_usd"],
                classe_dado=entry.get("classe_dado", "C"),
                is_proxy=False,
                in_sample=bool(entry.get("in_sample", False)),
                fonte=entry["fonte"],
                data_publicacao=entry.get("data_publicacao"),
                observacao=entry.get("observacao"),
                raw_entry=entry,
            )

        for key, categoria, default_entidade, default_classe in (
            ("p1_benchmarks", "P1_BENCHMARK", "FRONTIER", "C"),
            ("p2_leiloes_pjm", "PJM_LEILAO", "PJM", "A"),
            ("p6_ifr_robotica", "IFR_ROBOTICA", "IFR", "A"),
        ):
            for entry in data.get(key, []) or []:
                _insert_manual(
                    categoria=categoria,
                    entidade=entry.get("entidade", default_entidade),
                    metrica=entry["metrica"],
                    periodo=entry["periodo"],
                    valor=entry["valor"],
                    moeda=entry.get("moeda", "USD"),
                    valor_usd=entry.get("valor_usd"),
                    classe_dado=entry.get("classe_dado", default_classe),
                    is_proxy=bool(entry.get("is_proxy", False)),
                    in_sample=bool(entry.get("in_sample", False)),
                    fonte=entry["fonte"],
                    data_publicacao=entry.get("data_publicacao"),
                    observacao=entry.get("observacao"),
                    raw_entry=entry,
                )

        for entry in data.get("vida_util_servidores", []) or []:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO vida_util_servidores (
                    ticker, data_efetiva, periodo_quebra, vida_util_anterior_anos,
                    vida_util_nova_anos, quebra_serie, fonte, observacao, run_id, registrado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry["ticker"],
                    entry["data_efetiva"],
                    entry["periodo_quebra"],
                    entry.get("vida_util_anterior_anos"),
                    float(entry["vida_util_nova_anos"]),
                    1 if entry.get("quebra_serie", True) else 0,
                    entry["fonte"],
                    entry.get("observacao"),
                    run_id,
                    now,
                ),
            )
            if cur.rowcount > 0:
                inserted["vida_util_servidores"] += 1

        for entry in data.get("flags_circularidade", []) or []:
            hash_origem = _stable_hash(entry)
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO flags_circularidade (
                    ticker, contraparte, periodo, tipo_evento, valor_estimado_usd,
                    flag_ativo, classe_dado, fonte_documento, data_documento, resumo,
                    hash_origem, run_id, registrado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry["ticker"],
                    entry.get("contraparte"),
                    str(entry["periodo"]),
                    entry["tipo_evento"],
                    entry.get("valor_estimado_usd"),
                    1 if entry.get("flag_ativo", True) else 0,
                    entry.get("classe_dado", "A"),
                    entry["fonte_documento"],
                    entry.get("data_documento"),
                    entry["resumo"],
                    hash_origem,
                    run_id,
                    now,
                ),
            )
            if cur.rowcount > 0:
                inserted["flags_circularidade"] += 1

    return inserted


_CONCEITO_ALIASES: dict[str, str] = {
    "grossprofit": "lucro_bruto",
    "gross_profit": "lucro_bruto",
    "lucro_bruto": "lucro_bruto",
    "receita": "receita_total",
    "receita_total": "receita_total",
    "capex": "capex_caixa",
    "capex_caixa": "capex_caixa",
    "cfo": "cfo",
    "rpo": "rpo_total",
    "rpo_total": "rpo_total",
    "crpo": "crpo",
    "receita_nuvem": "receita_nuvem",
}


def normalize_conceito(nome: str) -> str:
    """Normaliza nomes de conceitos/métricas para alinhamento entre EDGAR e inputs manuais."""
    key = nome.strip().lower()
    return _CONCEITO_ALIASES.get(key, key)


def normalize_periodo(periodo: str) -> str:
    """Normaliza frames EDGAR (ex.: CY2025Q4) e períodos manuais (2025Q4) para forma canônica."""
    cleaned = periodo.strip().upper()
    if cleaned.startswith("CY"):
        return cleaned[2:]
    return cleaned


def pit_select_financeiro(
    conn: sqlite3.Connection,
    data_ref: str,
    *,
    tickers: Sequence[str] | None = None,
    conceitos: Sequence[str] | None = None,
    periodos: Sequence[str] | None = None,
    tipo_periodo: str | None = None,
    incluir_ytd: bool = False,
) -> list[dict[str, Any]]:
    """Consulta Point-in-Time (PiT) unificando fatos_edgar e inputs_manuais.

    Regras estritas:
    1. Filtro PiT: apenas registos com data_publicacao (filed_at / data_publicacao) <= data_ref.
    2. Precedência estrita de fonte: EDGAR (1) > MANUAL (2), avaliada ANTES de MAX(coletado_em).
    3. Dentro da mesma fonte, prevalece a revisão mais recente (coletado_em DESC, id DESC).
    """
    data_ref_iso = data_ref.strip()[:10]
    if len(data_ref_iso) != 10:
        raise ValueError(f"data_ref deve iniciar com YYYY-MM-DD, obtido: {data_ref!r}")

    edgar_tipo_clause = ""
    params: list[Any] = [data_ref_iso]
    if tipo_periodo is not None:
        edgar_tipo_clause = "AND e.tipo_periodo = ?"
        params.append(tipo_periodo)
    elif not incluir_ytd:
        edgar_tipo_clause = "AND e.tipo_periodo != 'YTD'"

    params.append(data_ref_iso)

    where_clauses: list[str] = ["rn = 1"]
    if tickers:
        norm_tickers = [t.strip().upper() for t in tickers]
        placeholders = ",".join("?" for _ in norm_tickers)
        where_clauses.append(f"ticker IN ({placeholders})")
        params.extend(norm_tickers)

    if conceitos:
        norm_conceitos = [normalize_conceito(c) for c in conceitos]
        placeholders = ",".join("?" for _ in norm_conceitos)
        where_clauses.append(f"conceito IN ({placeholders})")
        params.extend(norm_conceitos)

    if periodos:
        norm_periodos = [normalize_periodo(p) for p in periodos]
        placeholders = ",".join("?" for _ in norm_periodos)
        where_clauses.append(f"periodo IN ({placeholders})")
        params.extend(norm_periodos)

    sql = f"""
        WITH unificado AS (
            SELECT
                UPPER(e.ticker) AS ticker,
                CASE LOWER(TRIM(e.conceito))
                    WHEN 'grossprofit' THEN 'lucro_bruto'
                    WHEN 'gross_profit' THEN 'lucro_bruto'
                    WHEN 'lucro_bruto' THEN 'lucro_bruto'
                    WHEN 'receita' THEN 'receita_total'
                    WHEN 'receita_total' THEN 'receita_total'
                    WHEN 'capex' THEN 'capex_caixa'
                    WHEN 'capex_caixa' THEN 'capex_caixa'
                    WHEN 'rpo' THEN 'rpo_total'
                    WHEN 'rpo_total' THEN 'rpo_total'
                    ELSE LOWER(TRIM(e.conceito))
                END AS conceito,
                e.conceito AS metrica_original,
                CASE
                    WHEN UPPER(TRIM(e.frame_calendario)) LIKE 'CY%'
                    THEN SUBSTR(UPPER(TRIM(e.frame_calendario)), 3)
                    ELSE UPPER(TRIM(e.frame_calendario))
                END AS periodo,
                e.tipo_periodo AS tipo_periodo,
                e.valor AS valor,
                e.moeda AS moeda,
                CASE WHEN UPPER(e.moeda) = 'USD' THEN e.valor ELSE NULL END AS valor_usd,
                'EDGAR' AS origem,
                1 AS prioridade_fonte,
                e.classe_dado AS classe_dado,
                e.derivado AS derivado,
                0 AS is_proxy,
                e.in_sample AS in_sample,
                e.filed_at AS data_publicacao,
                e.coletado_em AS coletado_em,
                COALESCE(NULLIF(e.form_sec, ''), 'EDGAR') AS fonte,
                e.run_id AS run_id,
                e.id AS row_id
            FROM fatos_edgar e
            WHERE e.filed_at IS NOT NULL
              AND SUBSTR(e.filed_at, 1, 10) <= ?
              {edgar_tipo_clause}

            UNION ALL

            SELECT
                UPPER(m.entidade) AS ticker,
                CASE LOWER(TRIM(m.metrica))
                    WHEN 'grossprofit' THEN 'lucro_bruto'
                    WHEN 'gross_profit' THEN 'lucro_bruto'
                    WHEN 'lucro_bruto' THEN 'lucro_bruto'
                    WHEN 'receita' THEN 'receita_total'
                    WHEN 'receita_total' THEN 'receita_total'
                    WHEN 'capex' THEN 'capex_caixa'
                    WHEN 'capex_caixa' THEN 'capex_caixa'
                    WHEN 'rpo' THEN 'rpo_total'
                    WHEN 'rpo_total' THEN 'rpo_total'
                    ELSE LOWER(TRIM(m.metrica))
                END AS conceito,
                m.metrica AS metrica_original,
                CASE
                    WHEN UPPER(TRIM(m.periodo)) LIKE 'CY%'
                    THEN SUBSTR(UPPER(TRIM(m.periodo)), 3)
                    ELSE UPPER(TRIM(m.periodo))
                END AS periodo,
                'MANUAL' AS tipo_periodo,
                m.valor AS valor,
                m.moeda AS moeda,
                CASE
                    WHEN m.valor_usd IS NOT NULL THEN m.valor_usd
                    WHEN UPPER(m.moeda) = 'USD' THEN m.valor
                    ELSE NULL
                END AS valor_usd,
                'MANUAL' AS origem,
                2 AS prioridade_fonte,
                m.classe_dado AS classe_dado,
                0 AS derivado,
                m.is_proxy AS is_proxy,
                m.in_sample AS in_sample,
                m.data_publicacao AS data_publicacao,
                m.registrado_em AS coletado_em,
                m.fonte AS fonte,
                m.run_id AS run_id,
                m.id AS row_id
            FROM inputs_manuais m
            WHERE m.data_publicacao IS NOT NULL
              AND SUBSTR(m.data_publicacao, 1, 10) <= ?
        ),
        ranqueado AS (
            SELECT
                *,
                ROW_NUMBER() OVER (
                    PARTITION BY ticker, conceito, periodo
                    ORDER BY prioridade_fonte ASC, coletado_em DESC, row_id DESC
                ) AS rn
            FROM unificado
        )
        SELECT
            ticker,
            conceito,
            metrica_original,
            periodo,
            tipo_periodo,
            valor,
            moeda,
            valor_usd,
            origem,
            classe_dado,
            derivado,
            is_proxy,
            in_sample,
            data_publicacao,
            coletado_em,
            fonte,
            run_id
        FROM ranqueado
        WHERE {' AND '.join(where_clauses)}
        ORDER BY ticker ASC, conceito ASC, periodo ASC
    """
    rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def convert_to_usd(
    conn: sqlite3.Connection,
    valor: float,
    moeda_origem: str,
    taxa_fx: float | None = None,
) -> float:
    """Converte um valor monetário para USD seguindo estritamente a regra explícita em cfg_fx."""
    moeda = moeda_origem.upper()
    if moeda == "USD":
        return float(valor)

    if taxa_fx is None or taxa_fx <= 0:
        raise ValueError(f"Taxa FX positiva obrigatória para converter {moeda} -> USD.")

    row = conn.execute(
        "SELECT operacao_para_usd FROM cfg_fx WHERE moeda_origem = ?",
        (moeda,),
    ).fetchone()
    if row is None:
        raise ValueError(f"Moeda '{moeda}' não configurada em cfg_fx.")

    operacao = row["operacao_para_usd"]
    if operacao == "DIVIDIR":
        return float(valor) / float(taxa_fx)
    if operacao == "MULTIPLICAR":
        return float(valor) * float(taxa_fx)
    raise ValueError(f"Operação FX desconhecida em cfg_fx: {operacao}")


def start_ingestion_run(
    conn: sqlite3.Connection,
    fonte: str,
    tipo_execucao: str = "MANUAL",
    parametros: dict[str, Any] | None = None,
    git_commit: str | None = None,
) -> int:
    """Regista o início de uma execução de ingestão e devolve o run_id."""
    with transaction(conn):
        cur = conn.execute(
            """
            INSERT INTO ingestao_runs (
                fonte, tipo_execucao, iniciado_em, status, git_commit, parametros_json
            ) VALUES (?, ?, ?, 'EM_EXECUCAO', ?, ?)
            """,
            (
                fonte,
                tipo_execucao,
                utc_now_iso(),
                git_commit,
                json.dumps(parametros or {}, sort_keys=True, ensure_ascii=False),
            ),
        )
        return int(cur.lastrowid)


def finish_ingestion_run(
    conn: sqlite3.Connection,
    run_id: int,
    status: str = "SUCESSO",
    registros_inseridos: int = 0,
    registros_ignorados: int = 0,
    erro_resumo: str | None = None,
) -> None:
    """Finaliza uma execução de ingestão com métricas e status final."""
    with transaction(conn):
        conn.execute(
            """
            UPDATE ingestao_runs
            SET finalizado_em = ?,
                status = ?,
                registros_inseridos = ?,
                registros_ignorados = ?,
                erro_resumo = ?
            WHERE run_id = ?
            """,
            (
                utc_now_iso(),
                status,
                int(registros_inseridos),
                int(registros_ignorados),
                erro_resumo,
                run_id,
            ),
        )


def init_db(
    db_path: Path | str | None = None,
    migrations_dir: Path | str = DEFAULT_MIGRATIONS_DIR,
    config_dir: Path | str = DEFAULT_CONFIG_DIR,
    manual_inputs_path: Path | str = DEFAULT_MANUAL_INPUTS_PATH,
    sync_configs: bool = True,
) -> sqlite3.Connection:
    """Inicializa a base SQLite: aplica migrações e sincroniza YAML de configuração e manuais."""
    conn = get_connection(db_path)
    apply_migrations(conn, migrations_dir=migrations_dir)
    if sync_configs:
        sync_config_to_db(conn, config_dir=config_dir)
        sync_manual_inputs_to_db(conn, manual_inputs_path=manual_inputs_path)
    return conn


def main() -> None:
    """Ponto de entrada CLI simples para inicializar a base do Bloco 1."""
    target_path = Path(os.environ["TERMINAL_DB_PATH"]) if os.environ.get("TERMINAL_DB_PATH") else DEFAULT_DB_PATH
    conn = init_db(db_path=target_path)
    try:
        cestas = conn.execute("SELECT COUNT(*) FROM cfg_cestas").fetchone()[0]
        ativos = conn.execute("SELECT COUNT(*) FROM cfg_ativos").fetchone()[0]
        fx_cnt = conn.execute("SELECT COUNT(*) FROM cfg_fx").fetchone()[0]
        xbrl_cnt = conn.execute("SELECT COUNT(*) FROM cfg_xbrl_tags").fetchone()[0]
        lim_cnt = conn.execute("SELECT COUNT(*) FROM cfg_limiares").fetchone()[0]
        print(
            f"SQLite inicializado ({target_path}): "
            f"{cestas} cestas, {ativos} ativos, {fx_cnt} pares FX, "
            f"{xbrl_cnt} tags XBRL, {lim_cnt} limiares."
        )
    finally:
        conn.close()


if __name__ == "__main__":
    main()
