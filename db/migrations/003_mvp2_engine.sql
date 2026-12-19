-- =============================================================================
-- AI Terminal - Migração 003: Tabelas e estados do Motor Determinístico (Bloco 3B)
-- =============================================================================
-- Migração estritamente aditiva e retrocompatível com 001_core.sql e 002_mvp2_fx_audit.sql:
-- 1. Amplia falseabilidade_estado para suportar estados v1.1 ('ATIVADA', 'DE_PE'),
--    data_ref e detalhes_json (mantendo evidencia_json e trava cobertura_ok).
-- 2. Amplia sinais_compostos_estado para suportar CANDIDATO_*, persistencia_obs,
--    evidencias_json e data_ref (mantendo colunas anteriores, trava cobertura_ok e teto S5).
-- 3. Cria tabela pilares_semaforo para os 6 pilares (P1..P6) com trava cobertura_ok.
-- =============================================================================

-- 1. Evolução retrocompatível de falseabilidade_estado
ALTER TABLE falseabilidade_estado RENAME TO _falseabilidade_estado_v1;

CREATE TABLE falseabilidade_estado (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    condicao_id TEXT NOT NULL CHECK (
        condicao_id IN ('F1', 'F2', 'F3', 'F4', 'F5', 'TESE_GERAL')
    ),
    periodo_referencia TEXT NOT NULL,
    data_ref TEXT,
    estado TEXT NOT NULL CHECK (
        estado IN (
            'NORMAL',
            'ALERTA',
            'ATIVADA',
            'SATISFEITA',
            'INCOMPLETO',
            'DE_PE',
            'SUSTENTADA',
            'ATRASOU',
            'FALHOU'
        )
    ),
    trimestres_consecutivos INTEGER,
    cobertura_ok INTEGER NOT NULL CHECK (cobertura_ok IN (0, 1)),
    in_sample INTEGER NOT NULL DEFAULT 0 CHECK (in_sample IN (0, 1)),
    evidencia_json TEXT NOT NULL DEFAULT '{}',
    detalhes_json TEXT NOT NULL DEFAULT '{}',
    versao_tese TEXT NOT NULL DEFAULT 'thesis-v1',
    run_id INTEGER REFERENCES ingestao_runs(run_id),
    calculado_em TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK (cobertura_ok = 1 OR estado = 'INCOMPLETO')
);

INSERT INTO falseabilidade_estado (
    id,
    condicao_id,
    periodo_referencia,
    data_ref,
    estado,
    trimestres_consecutivos,
    cobertura_ok,
    in_sample,
    evidencia_json,
    detalhes_json,
    versao_tese,
    run_id,
    calculado_em
)
SELECT
    id,
    condicao_id,
    periodo_referencia,
    NULL,
    estado,
    trimestres_consecutivos,
    cobertura_ok,
    in_sample,
    evidencia_json,
    evidencia_json,
    versao_tese,
    run_id,
    calculado_em
FROM _falseabilidade_estado_v1;

DROP TABLE _falseabilidade_estado_v1;

CREATE INDEX IF NOT EXISTS idx_falseabilidade_lookup
    ON falseabilidade_estado (condicao_id, periodo_referencia);
CREATE INDEX IF NOT EXISTS idx_falseabilidade_ref
    ON falseabilidade_estado (condicao_id, periodo_referencia, data_ref);

-- 2. Evolução retrocompatível de sinais_compostos_estado
ALTER TABLE sinais_compostos_estado RENAME TO _sinais_compostos_estado_v1;

CREATE TABLE sinais_compostos_estado (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sinal_id TEXT NOT NULL CHECK (sinal_id IN ('S1', 'S2', 'S3', 'S4', 'S5')),
    variante TEXT,
    periodo_referencia TEXT NOT NULL,
    data_ref TEXT,
    estado TEXT NOT NULL CHECK (
        estado IN ('NORMAL', 'CANDIDATO', 'ALERTA', 'DISPARADO', 'INCOMPLETO')
        OR estado LIKE 'CANDIDATO_%'
    ),
    familias_convergentes INTEGER NOT NULL DEFAULT 0 CHECK (familias_convergentes >= 0),
    observacoes_persistentes INTEGER NOT NULL DEFAULT 0 CHECK (observacoes_persistentes >= 0),
    persistencia_obs INTEGER NOT NULL DEFAULT 0 CHECK (persistencia_obs >= 0),
    cobertura_ok INTEGER NOT NULL CHECK (cobertura_ok IN (0, 1)),
    n_amostra INTEGER,
    ic_inferior REAL,
    ic_superior REAL,
    in_sample INTEGER NOT NULL DEFAULT 0 CHECK (in_sample IN (0, 1)),
    evidencia_json TEXT NOT NULL DEFAULT '{}',
    evidencias_json TEXT NOT NULL DEFAULT '{}',
    run_id INTEGER REFERENCES ingestao_runs(run_id),
    calculado_em TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK (cobertura_ok = 1 OR estado = 'INCOMPLETO'),
    CHECK (sinal_id != 'S5' OR estado != 'DISPARADO')
);

INSERT INTO sinais_compostos_estado (
    id,
    sinal_id,
    variante,
    periodo_referencia,
    data_ref,
    estado,
    familias_convergentes,
    observacoes_persistentes,
    persistencia_obs,
    cobertura_ok,
    n_amostra,
    ic_inferior,
    ic_superior,
    in_sample,
    evidencia_json,
    evidencias_json,
    run_id,
    calculado_em
)
SELECT
    id,
    sinal_id,
    variante,
    periodo_referencia,
    NULL,
    estado,
    familias_convergentes,
    observacoes_persistentes,
    observacoes_persistentes,
    cobertura_ok,
    n_amostra,
    ic_inferior,
    ic_superior,
    in_sample,
    evidencia_json,
    evidencia_json,
    run_id,
    calculado_em
FROM _sinais_compostos_estado_v1;

DROP TABLE _sinais_compostos_estado_v1;

CREATE INDEX IF NOT EXISTS idx_sinais_lookup
    ON sinais_compostos_estado (sinal_id, periodo_referencia);
CREATE INDEX IF NOT EXISTS idx_sinais_ref
    ON sinais_compostos_estado (sinal_id, variante, periodo_referencia, data_ref);

-- 3. Nova tabela de semáforos por pilar (P1..P6) com trava anti-falso-Verde
CREATE TABLE IF NOT EXISTS pilares_semaforo (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pilar_id TEXT NOT NULL CHECK (pilar_id IN ('P1', 'P2', 'P3', 'P4', 'P5', 'P6')),
    periodo_referencia TEXT NOT NULL,
    data_ref TEXT NOT NULL,
    estado TEXT NOT NULL CHECK (estado IN ('VERDE', 'AMARELO', 'VERMELHO', 'INCOMPLETO')),
    cobertura_ok INTEGER NOT NULL CHECK (cobertura_ok IN (0, 1)),
    in_sample INTEGER NOT NULL DEFAULT 0 CHECK (in_sample IN (0, 1)),
    detalhes_json TEXT NOT NULL DEFAULT '{}',
    run_id INTEGER REFERENCES ingestao_runs(run_id),
    calculado_em TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK (cobertura_ok = 1 OR estado = 'INCOMPLETO'),
    UNIQUE (pilar_id, periodo_referencia, data_ref)
);

CREATE INDEX IF NOT EXISTS idx_pilares_semaforo_lookup
    ON pilares_semaforo (pilar_id, periodo_referencia, data_ref);
