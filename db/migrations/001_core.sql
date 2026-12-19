-- =============================================================================
-- AI Terminal - Migração 001: Schema Core (SQLite, Contrato v1.1)
-- =============================================================================
-- Notas operacionais:
-- 1. PRAGMA foreign_keys = ON e journal_mode = WAL são aplicados por conexão em db.py.
-- 2. Biotech (P6.3) está explicitamente adiada para pós-MVP 2 (sem tabela nem KPI aqui).
-- 3. Tabelas de observação bruta (precos_diarios, fx_series, fatos_edgar, inputs_manuais)
--    seguem disciplina append-only protegida por triggers contra UPDATE.
-- =============================================================================

-- -----------------------------------------------------------------------------
-- 1. Espelho das configurações YAML (universo, FX, tags XBRL e limiares)
-- -----------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS cfg_cestas (
    codigo TEXT PRIMARY KEY,
    nome TEXT NOT NULL,
    grupo TEXT NOT NULL CHECK (grupo IN ('CENTRAL', 'SATELITE', 'CONTROLE', 'ESTENDIDA')),
    pilar TEXT NOT NULL,
    cadeia_valor TEXT NOT NULL CHECK (
        cadeia_valor IN ('MONTANTE', 'HYPERSCALER', 'JUSANTE', 'SATELITE', 'CONTROLE', 'ESTENDIDA')
    ),
    entra_no_score INTEGER NOT NULL CHECK (entra_no_score IN (0, 1)),
    metodo_calculo TEXT NOT NULL DEFAULT 'EW_DIARIO_V1',
    data_inclusao TEXT NOT NULL,
    racional TEXT NOT NULL,
    ativa INTEGER NOT NULL DEFAULT 1 CHECK (ativa IN (0, 1)),
    atualizado_em TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK (
        (grupo NOT IN ('CONTROLE', 'ESTENDIDA')) OR (entra_no_score = 0)
    )
);

CREATE TABLE IF NOT EXISTS cfg_benchmarks (
    codigo TEXT PRIMARY KEY,
    nome TEXT NOT NULL,
    ticker_fonte_preco TEXT NOT NULL,
    ticker_stooq TEXT,
    ativo INTEGER NOT NULL DEFAULT 1 CHECK (ativo IN (0, 1)),
    atualizado_em TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS cfg_ativos (
    ticker TEXT PRIMARY KEY,
    nome TEXT NOT NULL,
    cesta_codigo TEXT NOT NULL REFERENCES cfg_cestas(codigo) ON UPDATE CASCADE,
    cik TEXT,
    ticker_fonte_preco TEXT NOT NULL,
    ticker_stooq TEXT,
    validar_simbolo_preco INTEGER NOT NULL DEFAULT 0 CHECK (validar_simbolo_preco IN (0, 1)),
    cobertura_edgar INTEGER NOT NULL CHECK (cobertura_edgar IN (0, 1)),
    emissor_estrangeiro INTEGER NOT NULL DEFAULT 0 CHECK (emissor_estrangeiro IN (0, 1)),
    padrao_contabil TEXT NOT NULL DEFAULT 'US_GAAP',
    moeda_reporte TEXT NOT NULL DEFAULT 'USD',
    camada_a_apenas INTEGER NOT NULL DEFAULT 0 CHECK (camada_a_apenas IN (0, 1)),
    otc INTEGER NOT NULL DEFAULT 0 CHECK (otc IN (0, 1)),
    gap_max_dias_uteis INTEGER NOT NULL DEFAULT 1 CHECK (gap_max_dias_uteis >= 1),
    exposicao_mista INTEGER NOT NULL DEFAULT 0 CHECK (exposicao_mista IN (0, 1)),
    nota_exposicao TEXT,
    data_inclusao TEXT NOT NULL,
    racional TEXT NOT NULL,
    flags_json TEXT NOT NULL DEFAULT '{}',
    ativo INTEGER NOT NULL DEFAULT 1 CHECK (ativo IN (0, 1)),
    atualizado_em TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS cfg_fx (
    moeda_origem TEXT PRIMARY KEY,
    moeda_destino TEXT NOT NULL DEFAULT 'USD',
    fonte TEXT NOT NULL DEFAULT 'FRED',
    serie_fred TEXT NOT NULL UNIQUE,
    convencao_cotacao TEXT NOT NULL CHECK (
        convencao_cotacao IN ('MOEDA_LOCAL_POR_USD', 'USD_POR_MOEDA_LOCAL')
    ),
    operacao_para_usd TEXT NOT NULL CHECK (
        operacao_para_usd IN ('DIVIDIR', 'MULTIPLICAR')
    ),
    agregacao_fluxo TEXT NOT NULL DEFAULT 'MEDIA_PERIODO' CHECK (agregacao_fluxo = 'MEDIA_PERIODO'),
    agregacao_saldo TEXT NOT NULL DEFAULT 'FIM_PERIODO' CHECK (agregacao_saldo = 'FIM_PERIODO'),
    formula_explicita TEXT NOT NULL,
    observacao TEXT,
    atualizado_em TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK (
        (convencao_cotacao = 'MOEDA_LOCAL_POR_USD' AND operacao_para_usd = 'DIVIDIR')
        OR (convencao_cotacao = 'USD_POR_MOEDA_LOCAL' AND operacao_para_usd = 'MULTIPLICAR')
    )
);

CREATE TABLE IF NOT EXISTS cfg_xbrl_tags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    emissor_ticker TEXT NOT NULL DEFAULT '*',
    conceito TEXT NOT NULL,
    prioridade INTEGER NOT NULL CHECK (prioridade >= 1),
    taxonomia TEXT NOT NULL DEFAULT 'us-gaap',
    tag_xbrl TEXT NOT NULL,
    tipo_fluxo TEXT NOT NULL CHECK (
        tipo_fluxo IN ('FLUXO_TRIMESTRAL', 'FLUXO_YTD', 'SALDO', 'PONTO_NO_TEMPO')
    ),
    unidade TEXT NOT NULL DEFAULT 'USD',
    derivar_q4 INTEGER NOT NULL DEFAULT 0 CHECK (derivar_q4 IN (0, 1)),
    observacao TEXT,
    atualizado_em TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (emissor_ticker, conceito, prioridade),
    UNIQUE (emissor_ticker, conceito, taxonomia, tag_xbrl)
);

CREATE TABLE IF NOT EXISTS cfg_limiares (
    chave TEXT PRIMARY KEY,
    categoria TEXT NOT NULL,
    valor_json TEXT NOT NULL,
    status_calibracao TEXT NOT NULL DEFAULT 'PENDENTE_CALIBRACAO' CHECK (
        status_calibracao IN ('PENDENTE_CALIBRACAO', 'CALIBRADO', 'FIXO_CONTRATO', 'A_CONFIRMAR')
    ),
    versao_contrato TEXT NOT NULL DEFAULT '1.1',
    atualizado_em TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- -----------------------------------------------------------------------------
-- 2. Auditoria de execuções de ingestão e qualidade de dados
-- -----------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS ingestao_runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    fonte TEXT NOT NULL,
    tipo_execucao TEXT NOT NULL DEFAULT 'MANUAL',
    iniciado_em TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    finalizado_em TEXT,
    status TEXT NOT NULL DEFAULT 'EM_EXECUCAO' CHECK (
        status IN ('EM_EXECUCAO', 'SUCESSO', 'PARCIAL', 'FALHA')
    ),
    registros_inseridos INTEGER NOT NULL DEFAULT 0,
    registros_ignorados INTEGER NOT NULL DEFAULT 0,
    erro_resumo TEXT,
    git_commit TEXT,
    parametros_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS qualidade_dados_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER REFERENCES ingestao_runs(run_id),
    entidade TEXT NOT NULL,
    chave_entidade TEXT NOT NULL,
    severidade TEXT NOT NULL CHECK (severidade IN ('INFO', 'ALERTA', 'ERRO')),
    regra TEXT NOT NULL,
    detalhes TEXT NOT NULL,
    criado_em TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- -----------------------------------------------------------------------------
-- 3. Camada A — Preços brutos, validação cruzada (Stooq) e índices de cestas
--    (Apenas contexto; nunca alimenta estado de nenhum pilar)
-- -----------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS precos_diarios (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    data_pregao TEXT NOT NULL,
    fonte TEXT NOT NULL CHECK (fonte IN ('YFINANCE', 'STOOQ')),
    open_bruto REAL,
    high_bruto REAL,
    low_bruto REAL,
    close_bruto REAL NOT NULL CHECK (close_bruto > 0),
    fator_ajuste REAL NOT NULL DEFAULT 1.0 CHECK (fator_ajuste > 0),
    volume REAL,
    moeda TEXT NOT NULL DEFAULT 'USD',
    run_id INTEGER REFERENCES ingestao_runs(run_id),
    coletado_em TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (ticker, data_pregao, fonte, close_bruto, fator_ajuste)
);

CREATE TABLE IF NOT EXISTS precos_validacao_cruzada (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    data_pregao TEXT NOT NULL,
    close_yfinance REAL,
    close_stooq REAL,
    desvio_pct REAL,
    tolerancia_pct REAL,
    status TEXT NOT NULL CHECK (
        status IN ('OK', 'DIVERGENTE', 'PENDENTE_CALIBRACAO', 'SEM_PAR')
    ),
    run_id INTEGER REFERENCES ingestao_runs(run_id),
    verificado_em TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (ticker, data_pregao, verificado_em)
);

CREATE TABLE IF NOT EXISTS cestas_indice_diario (
    cesta_codigo TEXT NOT NULL REFERENCES cfg_cestas(codigo),
    data_pregao TEXT NOT NULL,
    metodo TEXT NOT NULL DEFAULT 'EW_DIARIO_V1',
    retorno_diario REAL,
    indice_base100 REAL NOT NULL CHECK (indice_base100 > 0),
    n_ativos_validos INTEGER NOT NULL CHECK (n_ativos_validos >= 0),
    n_ativos_esperados INTEGER NOT NULL CHECK (n_ativos_esperados >= 1),
    cobertura_ok INTEGER NOT NULL CHECK (cobertura_ok IN (0, 1)),
    rs_vs_spx REAL,
    rs_vs_ndx REAL,
    rs_vs_ctrl_sp500_ew REAL,
    rs_vs_ctrl_semis REAL,
    run_id INTEGER REFERENCES ingestao_runs(run_id),
    calculado_em TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    PRIMARY KEY (cesta_codigo, data_pregao, metodo)
);

-- -----------------------------------------------------------------------------
-- 4. Séries FX (FRED) e Séries Macro (FRED/BLS, PJM, IFR)
-- -----------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS fx_series (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    serie_fred TEXT NOT NULL REFERENCES cfg_fx(serie_fred),
    moeda_origem TEXT NOT NULL REFERENCES cfg_fx(moeda_origem),
    data_obs TEXT NOT NULL,
    taxa REAL NOT NULL CHECK (taxa > 0),
    run_id INTEGER REFERENCES ingestao_runs(run_id),
    coletado_em TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (serie_fred, data_obs, taxa)
);

CREATE TABLE IF NOT EXISTS macro_series (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    serie_id TEXT NOT NULL,
    fonte TEXT NOT NULL,
    data_obs TEXT NOT NULL,
    valor REAL NOT NULL,
    unidade TEXT,
    classe_dado TEXT NOT NULL CHECK (classe_dado IN ('A', 'B', 'C', 'D')),
    in_sample INTEGER NOT NULL DEFAULT 0 CHECK (in_sample IN (0, 1)),
    run_id INTEGER REFERENCES ingestao_runs(run_id),
    coletado_em TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (serie_id, fonte, data_obs, valor)
);

-- -----------------------------------------------------------------------------
-- 5. Camada B — Fatos EDGAR, vida útil de servidores, circularidade e manuais
-- -----------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS fatos_edgar (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL REFERENCES cfg_ativos(ticker),
    cik TEXT NOT NULL,
    conceito TEXT NOT NULL,
    frame_calendario TEXT NOT NULL,
    ano_calendario INTEGER NOT NULL,
    trimestre_calendario INTEGER CHECK (trimestre_calendario IS NULL OR trimestre_calendario BETWEEN 1 AND 4),
    tipo_periodo TEXT NOT NULL CHECK (tipo_periodo IN ('Q', 'YTD', 'FY')),
    data_inicio TEXT,
    data_fim TEXT NOT NULL,
    valor REAL NOT NULL,
    unidade TEXT NOT NULL DEFAULT 'USD',
    moeda TEXT NOT NULL DEFAULT 'USD',
    taxonomia TEXT NOT NULL DEFAULT 'us-gaap',
    tag_xbrl TEXT NOT NULL DEFAULT '',
    form_sec TEXT NOT NULL DEFAULT '',
    accession_number TEXT NOT NULL DEFAULT '',
    filed_at TEXT,
    derivado INTEGER NOT NULL DEFAULT 0 CHECK (derivado IN (0, 1)),
    formula_derivacao TEXT,
    classe_dado TEXT NOT NULL CHECK (classe_dado IN ('A', 'B', 'C', 'D')),
    in_sample INTEGER NOT NULL DEFAULT 0 CHECK (in_sample IN (0, 1)),
    run_id INTEGER REFERENCES ingestao_runs(run_id),
    coletado_em TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK (derivado = 0 OR classe_dado = 'B'),
    UNIQUE (ticker, conceito, frame_calendario, tipo_periodo, valor, derivado, accession_number)
);

CREATE TABLE IF NOT EXISTS vida_util_servidores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL REFERENCES cfg_ativos(ticker),
    data_efetiva TEXT NOT NULL,
    periodo_quebra TEXT NOT NULL,
    vida_util_anterior_anos REAL,
    vida_util_nova_anos REAL NOT NULL CHECK (vida_util_nova_anos > 0),
    quebra_serie INTEGER NOT NULL DEFAULT 1 CHECK (quebra_serie IN (0, 1)),
    fonte TEXT NOT NULL,
    observacao TEXT,
    run_id INTEGER REFERENCES ingestao_runs(run_id),
    registrado_em TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (ticker, periodo_quebra, vida_util_nova_anos)
);

CREATE TABLE IF NOT EXISTS flags_circularidade (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL REFERENCES cfg_ativos(ticker),
    contraparte TEXT,
    periodo TEXT NOT NULL,
    tipo_evento TEXT NOT NULL,
    valor_estimado_usd REAL,
    flag_ativo INTEGER NOT NULL DEFAULT 1 CHECK (flag_ativo IN (0, 1)),
    classe_dado TEXT NOT NULL DEFAULT 'A' CHECK (classe_dado IN ('A', 'B', 'C', 'D')),
    fonte_documento TEXT NOT NULL,
    data_documento TEXT,
    resumo TEXT NOT NULL,
    hash_origem TEXT NOT NULL,
    run_id INTEGER REFERENCES ingestao_runs(run_id),
    registrado_em TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (ticker, periodo, tipo_evento, hash_origem)
);

CREATE TABLE IF NOT EXISTS inputs_manuais (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    categoria TEXT NOT NULL CHECK (
        categoria IN (
            'RECEITA_NUVEM',
            'RPO_BACKLOG',
            'ESTRANGEIRO_3_CAMPOS',
            'TSMC_RECEITA_MENSAL',
            'ARR_CIBER',
            'ARR_PRIVADO',
            'P1_BENCHMARK',
            'PJM_LEILAO',
            'IFR_ROBOTICA'
        )
    ),
    entidade TEXT NOT NULL,
    metrica TEXT NOT NULL,
    periodo TEXT NOT NULL,
    valor REAL NOT NULL,
    moeda TEXT NOT NULL DEFAULT 'USD',
    valor_usd REAL,
    classe_dado TEXT NOT NULL CHECK (classe_dado IN ('A', 'B', 'C', 'D')),
    is_proxy INTEGER NOT NULL DEFAULT 0 CHECK (is_proxy IN (0, 1)),
    in_sample INTEGER NOT NULL DEFAULT 0 CHECK (in_sample IN (0, 1)),
    fonte TEXT NOT NULL,
    data_publicacao TEXT,
    observacao TEXT,
    hash_origem TEXT NOT NULL,
    run_id INTEGER REFERENCES ingestao_runs(run_id),
    registrado_em TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (categoria, entidade, metrica, periodo, hash_origem)
);

-- -----------------------------------------------------------------------------
-- 6. KPIs calculados, Falseabilidade (F1-F5) e Sinais Compostos (S1-S5)
-- -----------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS kpi_valores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kpi_id TEXT NOT NULL,
    entidade TEXT NOT NULL,
    periodo TEXT NOT NULL,
    valor REAL,
    valor_is_na INTEGER NOT NULL DEFAULT 0 CHECK (valor_is_na IN (0, 1)),
    motivo_na TEXT,
    classe_dado TEXT NOT NULL CHECK (classe_dado IN ('A', 'B', 'C', 'D')),
    cobertura_ok INTEGER NOT NULL CHECK (cobertura_ok IN (0, 1)),
    n_observacoes INTEGER,
    status_calibracao TEXT NOT NULL DEFAULT 'PENDENTE_CALIBRACAO' CHECK (
        status_calibracao IN ('PENDENTE_CALIBRACAO', 'CALIBRADO', 'FIXO_CONTRATO')
    ),
    in_sample INTEGER NOT NULL DEFAULT 0 CHECK (in_sample IN (0, 1)),
    apenas_exibicao INTEGER NOT NULL DEFAULT 0 CHECK (apenas_exibicao IN (0, 1)),
    metadados_json TEXT NOT NULL DEFAULT '{}',
    run_id INTEGER REFERENCES ingestao_runs(run_id),
    calculado_em TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK ((valor_is_na = 1 AND valor IS NULL) OR (valor_is_na = 0)),
    UNIQUE (kpi_id, entidade, periodo, calculado_em)
);

CREATE TABLE IF NOT EXISTS falseabilidade_estado (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    condicao_id TEXT NOT NULL CHECK (
        condicao_id IN ('F1', 'F2', 'F3', 'F4', 'F5', 'TESE_GERAL')
    ),
    periodo_referencia TEXT NOT NULL,
    estado TEXT NOT NULL CHECK (
        estado IN ('NORMAL', 'ALERTA', 'SATISFEITA', 'INCOMPLETO', 'SUSTENTADA', 'ATRASOU', 'FALHOU')
    ),
    trimestres_consecutivos INTEGER,
    cobertura_ok INTEGER NOT NULL CHECK (cobertura_ok IN (0, 1)),
    in_sample INTEGER NOT NULL DEFAULT 0 CHECK (in_sample IN (0, 1)),
    evidencia_json TEXT NOT NULL DEFAULT '{}',
    versao_tese TEXT NOT NULL DEFAULT 'thesis-v1',
    run_id INTEGER REFERENCES ingestao_runs(run_id),
    calculado_em TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK (cobertura_ok = 1 OR estado = 'INCOMPLETO')
);

CREATE TABLE IF NOT EXISTS sinais_compostos_estado (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sinal_id TEXT NOT NULL CHECK (sinal_id IN ('S1', 'S2', 'S3', 'S4', 'S5')),
    variante TEXT,
    periodo_referencia TEXT NOT NULL,
    estado TEXT NOT NULL CHECK (
        estado IN ('NORMAL', 'CANDIDATO', 'ALERTA', 'DISPARADO', 'INCOMPLETO')
    ),
    familias_convergentes INTEGER NOT NULL DEFAULT 0 CHECK (familias_convergentes >= 0),
    observacoes_persistentes INTEGER NOT NULL DEFAULT 0 CHECK (observacoes_persistentes >= 0),
    cobertura_ok INTEGER NOT NULL CHECK (cobertura_ok IN (0, 1)),
    n_amostra INTEGER,
    ic_inferior REAL,
    ic_superior REAL,
    in_sample INTEGER NOT NULL DEFAULT 0 CHECK (in_sample IN (0, 1)),
    evidencia_json TEXT NOT NULL DEFAULT '{}',
    run_id INTEGER REFERENCES ingestao_runs(run_id),
    calculado_em TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK (cobertura_ok = 1 OR estado = 'INCOMPLETO'),
    CHECK (sinal_id != 'S5' OR estado != 'DISPARADO')
);

-- -----------------------------------------------------------------------------
-- 7. Índices
-- -----------------------------------------------------------------------------

CREATE INDEX IF NOT EXISTS idx_cfg_ativos_cesta ON cfg_ativos (cesta_codigo);
CREATE INDEX IF NOT EXISTS idx_cfg_xbrl_emissor_conceito ON cfg_xbrl_tags (emissor_ticker, conceito, prioridade);
CREATE INDEX IF NOT EXISTS idx_precos_ticker_data ON precos_diarios (ticker, data_pregao, fonte);
CREATE INDEX IF NOT EXISTS idx_cestas_indice_data ON cestas_indice_diario (data_pregao, cesta_codigo);
CREATE INDEX IF NOT EXISTS idx_fx_serie_data ON fx_series (serie_fred, data_obs);
CREATE INDEX IF NOT EXISTS idx_macro_serie_data ON macro_series (serie_id, data_obs);
CREATE INDEX IF NOT EXISTS idx_fatos_edgar_lookup ON fatos_edgar (ticker, conceito, frame_calendario, tipo_periodo);
CREATE INDEX IF NOT EXISTS idx_inputs_manuais_lookup ON inputs_manuais (categoria, entidade, metrica, periodo);
CREATE INDEX IF NOT EXISTS idx_kpi_valores_lookup ON kpi_valores (kpi_id, entidade, periodo);
CREATE INDEX IF NOT EXISTS idx_falseabilidade_lookup ON falseabilidade_estado (condicao_id, periodo_referencia);
CREATE INDEX IF NOT EXISTS idx_sinais_lookup ON sinais_compostos_estado (sinal_id, periodo_referencia);

-- -----------------------------------------------------------------------------
-- 8. Triggers de proteção append-only (bloqueiam UPDATE e DELETE)
-- -----------------------------------------------------------------------------

CREATE TRIGGER IF NOT EXISTS trg_precos_diarios_no_update
BEFORE UPDATE ON precos_diarios
BEGIN
    SELECT RAISE(ABORT, 'precos_diarios e append-only: UPDATE proibido; insira nova observacao');
END;

CREATE TRIGGER IF NOT EXISTS trg_precos_diarios_no_delete
BEFORE DELETE ON precos_diarios
BEGIN
    SELECT RAISE(ABORT, 'precos_diarios e append-only: DELETE proibido');
END;

CREATE TRIGGER IF NOT EXISTS trg_fx_series_no_update
BEFORE UPDATE ON fx_series
BEGIN
    SELECT RAISE(ABORT, 'fx_series e append-only: UPDATE proibido; insira nova observacao');
END;

CREATE TRIGGER IF NOT EXISTS trg_fx_series_no_delete
BEFORE DELETE ON fx_series
BEGIN
    SELECT RAISE(ABORT, 'fx_series e append-only: DELETE proibido');
END;

CREATE TRIGGER IF NOT EXISTS trg_macro_series_no_update
BEFORE UPDATE ON macro_series
BEGIN
    SELECT RAISE(ABORT, 'macro_series e append-only: UPDATE proibido; insira nova observacao');
END;

CREATE TRIGGER IF NOT EXISTS trg_macro_series_no_delete
BEFORE DELETE ON macro_series
BEGIN
    SELECT RAISE(ABORT, 'macro_series e append-only: DELETE proibido');
END;

CREATE TRIGGER IF NOT EXISTS trg_fatos_edgar_no_update
BEFORE UPDATE ON fatos_edgar
BEGIN
    SELECT RAISE(ABORT, 'fatos_edgar e append-only: UPDATE proibido; insira nova observacao');
END;

CREATE TRIGGER IF NOT EXISTS trg_fatos_edgar_no_delete
BEFORE DELETE ON fatos_edgar
BEGIN
    SELECT RAISE(ABORT, 'fatos_edgar e append-only: DELETE proibido');
END;

CREATE TRIGGER IF NOT EXISTS trg_inputs_manuais_no_update
BEFORE UPDATE ON inputs_manuais
BEGIN
    SELECT RAISE(ABORT, 'inputs_manuais e append-only: UPDATE proibido; insira nova revisao');
END;

CREATE TRIGGER IF NOT EXISTS trg_inputs_manuais_no_delete
BEFORE DELETE ON inputs_manuais
BEGIN
    SELECT RAISE(ABORT, 'inputs_manuais e append-only: DELETE proibido');
END;

-- -----------------------------------------------------------------------------
-- 9. Views auxiliares (versão mais recente de cada série append-only)
-- -----------------------------------------------------------------------------

CREATE VIEW IF NOT EXISTS vw_precos_diarios_atuais AS
SELECT
    p.id,
    p.ticker,
    p.data_pregao,
    p.fonte,
    p.open_bruto,
    p.high_bruto,
    p.low_bruto,
    p.close_bruto,
    p.fator_ajuste,
    (p.close_bruto * p.fator_ajuste) AS close_ajustado,
    p.volume,
    p.moeda,
    p.run_id,
    p.coletado_em
FROM precos_diarios p
WHERE p.id = (
    SELECT p2.id
    FROM precos_diarios p2
    WHERE p2.ticker = p.ticker
      AND p2.data_pregao = p.data_pregao
      AND p2.fonte = p.fonte
    ORDER BY p2.coletado_em DESC, p2.id DESC
    LIMIT 1
);

CREATE VIEW IF NOT EXISTS vw_fx_atuais AS
SELECT
    f.id,
    f.serie_fred,
    f.moeda_origem,
    f.data_obs,
    f.taxa,
    c.convencao_cotacao,
    c.operacao_para_usd,
    f.run_id,
    f.coletado_em
FROM fx_series f
JOIN cfg_fx c ON c.serie_fred = f.serie_fred
WHERE f.id = (
    SELECT f2.id
    FROM fx_series f2
    WHERE f2.serie_fred = f.serie_fred
      AND f2.data_obs = f.data_obs
    ORDER BY f2.coletado_em DESC, f2.id DESC
    LIMIT 1
);

CREATE VIEW IF NOT EXISTS vw_fatos_edgar_atuais AS
SELECT e.*
FROM fatos_edgar e
WHERE e.id = (
    SELECT e2.id
    FROM fatos_edgar e2
    WHERE e2.ticker = e.ticker
      AND e2.conceito = e.conceito
      AND e2.frame_calendario = e.frame_calendario
      AND e2.tipo_periodo = e.tipo_periodo
    ORDER BY e2.coletado_em DESC, e2.id DESC
    LIMIT 1
);
