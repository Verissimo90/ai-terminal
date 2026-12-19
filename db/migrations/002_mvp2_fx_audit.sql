-- =============================================================================
-- AI Terminal - Migração 002: Auditoria FX em inputs_manuais (Bloco 3A - MVP 2)
-- =============================================================================
-- Adiciona colunas auditáveis de conversão cambial (fx_serie, fx_operacao,
-- fx_taxa, fx_agregacao) à tabela append-only inputs_manuais sem alterar
-- a migração 001_core.sql já aplicada.
-- =============================================================================

ALTER TABLE inputs_manuais ADD COLUMN fx_serie TEXT;
ALTER TABLE inputs_manuais ADD COLUMN fx_operacao TEXT CHECK (
    fx_operacao IS NULL OR fx_operacao IN ('DIVIDIR', 'MULTIPLICAR', 'IDENTIDADE')
);
ALTER TABLE inputs_manuais ADD COLUMN fx_taxa REAL CHECK (
    fx_taxa IS NULL OR fx_taxa > 0
);
ALTER TABLE inputs_manuais ADD COLUMN fx_agregacao TEXT CHECK (
    fx_agregacao IS NULL OR fx_agregacao IN ('MEDIA_PERIODO', 'FIM_PERIODO')
);
