-- =====================================================================
-- 004_quant_layer.sql  (aditiva, idempotente; nao toca 001-003)
-- =====================================================================

-- ---------- 1. Governanca / pre-registro ------------------------------
CREATE TABLE IF NOT EXISTS preregistration_log (
  prereg_id               INTEGER PRIMARY KEY,
  entry_type              TEXT NOT NULL CHECK (entry_type IN ('PREREG','DEPLOY','SUPERSEDE','PROMOTE')),
  tag                     TEXT NOT NULL,
  regime_version          TEXT NOT NULL,
  signal_version          TEXT NOT NULL,
  preregistration_sha256  TEXT NOT NULL
      CHECK (length(preregistration_sha256) = 64 AND preregistration_sha256 NOT GLOB '*[^0-9a-f]*'),
  supersedes_sha256       TEXT CHECK (supersedes_sha256 IS NULL OR length(supersedes_sha256) = 64),
  deploy_date             TEXT CHECK (deploy_date IS NULL OR deploy_date GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]'),
  frozen_asof             TEXT NOT NULL CHECK (frozen_asof GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]'),
  git_commit              TEXT,
  created_at_utc          TEXT NOT NULL,
  notes                   TEXT,
  CHECK (entry_type <> 'DEPLOY'    OR deploy_date IS NOT NULL),
  CHECK (entry_type <> 'SUPERSEDE' OR supersedes_sha256 IS NOT NULL),
  UNIQUE (entry_type, tag, preregistration_sha256)
);

CREATE TABLE IF NOT EXISTS regime_definitions (
  regime_version          TEXT NOT NULL,
  regime_code             TEXT NOT NULL
      CHECK (regime_code IN ('ESTRESSE','DETERIORACAO','ROTACAO_DISPERSAO','CONCENTRACAO','EXPANSAO')),
  priority_rank           INTEGER NOT NULL,
  entry_min_days          INTEGER NOT NULL,
  exit_min_days           INTEGER NOT NULL,
  base_ceiling            TEXT NOT NULL CHECK (base_ceiling IN ('PLENA','REDUZIDA','DEFENSIVA','SUSPENSA')),
  condition_json          TEXT NOT NULL CHECK (json_valid(condition_json)),
  preregistration_sha256  TEXT NOT NULL,
  PRIMARY KEY (regime_version, regime_code),
  UNIQUE (regime_version, priority_rank),
  CHECK (
    (regime_code = 'ESTRESSE'          AND priority_rank = 1 AND entry_min_days = 2 AND exit_min_days = 5) OR
    (regime_code = 'DETERIORACAO'      AND priority_rank = 2 AND entry_min_days = 5 AND exit_min_days = 5) OR
    (regime_code = 'ROTACAO_DISPERSAO' AND priority_rank = 3 AND entry_min_days = 5 AND exit_min_days = 5) OR
    (regime_code = 'CONCENTRACAO'      AND priority_rank = 4 AND entry_min_days = 5 AND exit_min_days = 5) OR
    (regime_code = 'EXPANSAO'          AND priority_rank = 5 AND entry_min_days = 5 AND exit_min_days = 5)
  )
);

CREATE TABLE IF NOT EXISTS quant_param_frozen (
  regime_version          TEXT NOT NULL,
  param_key               TEXT NOT NULL,
  param_value             REAL NOT NULL,
  source_scope            TEXT NOT NULL CHECK (source_scope IN ('DESCRIPTIVE','CONSTANT')),
  n_obs                   INTEGER,
  frozen_asof             TEXT NOT NULL CHECK (frozen_asof GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]'),
  preregistration_sha256  TEXT NOT NULL,
  PRIMARY KEY (regime_version, param_key),
  CHECK (source_scope = 'CONSTANT' OR n_obs >= 250)
);

-- ---------- 2. Coleta e cobertura -------------------------------------
CREATE TABLE IF NOT EXISTS quant_fetch_log (
  fetch_id          TEXT PRIMARY KEY,
  started_at_utc    TEXT NOT NULL,
  finished_at_utc   TEXT,
  start_date        TEXT NOT NULL CHECK (start_date GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]'),
  end_date          TEXT NOT NULL CHECK (end_date   GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]'),
  n_tickers         INTEGER NOT NULL CHECK (n_tickers >= 0),
  n_http_calls      INTEGER NOT NULL CHECK (n_http_calls BETWEEN 0 AND 12),
  status            TEXT NOT NULL CHECK (status IN ('OK','PARTIAL','FAILED')),
  detail_json       TEXT CHECK (detail_json IS NULL OR json_valid(detail_json))
);

CREATE TABLE IF NOT EXISTS quant_price_raw (
  ticker        TEXT NOT NULL,
  trade_date    TEXT NOT NULL CHECK (trade_date GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]'),
  price_epoch   INTEGER NOT NULL DEFAULT 1 CHECK (price_epoch >= 1),
  close         REAL NOT NULL CHECK (close > 0),
  adj_close     REAL CHECK (adj_close IS NULL OR adj_close > 0),
  volume        REAL CHECK (volume IS NULL OR volume >= 0),
  split_ratio   REAL NOT NULL DEFAULT 1.0 CHECK (split_ratio > 0),
  role          TEXT NOT NULL CHECK (role IN ('DESCRIPTIVE','CROSSCHECK')),
  fetch_id      TEXT NOT NULL REFERENCES quant_fetch_log(fetch_id),
  row_sha256    TEXT NOT NULL,
  PRIMARY KEY (ticker, trade_date, price_epoch)
);
CREATE INDEX IF NOT EXISTS idx_qpr_date ON quant_price_raw(trade_date);

CREATE TABLE IF NOT EXISTS descriptive_history_coverage (
  asof_date             TEXT NOT NULL CHECK (asof_date GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]'),
  ticker                TEXT NOT NULL,
  first_valid_date      TEXT,
  last_valid_date       TEXT,
  n_valid               INTEGER NOT NULL CHECK (n_valid >= 0),
  n_expected            INTEGER NOT NULL CHECK (n_expected >= 0),
  n_gaps                INTEGER NOT NULL CHECK (n_gaps >= 0),
  max_gap_days          INTEGER NOT NULL CHECK (max_gap_days >= 0),
  eligible              INTEGER NOT NULL CHECK (eligible IN (0,1)),
  eligibility_reason    TEXT NOT NULL CHECK (eligibility_reason IN ('OK','EXCLUDED_SHORT','NO_DATA','STALE')),
  seam_overlap_days     INTEGER CHECK (seam_overlap_days IS NULL OR seam_overlap_days >= 0),
  seam_max_abs_ret_diff REAL,
  seam_flag             INTEGER NOT NULL DEFAULT 0 CHECK (seam_flag IN (0,1)),
  calc_version          TEXT NOT NULL,
  computed_at_utc       TEXT NOT NULL,
  row_sha256            TEXT NOT NULL,
  PRIMARY KEY (asof_date, ticker),
  CHECK ((eligible = 1) = (eligibility_reason = 'OK')),
  CHECK (eligible = 0 OR n_valid >= 252)
);

-- ---------- 3. Fatores e atribuicao ----------------------------------
CREATE TABLE IF NOT EXISTS quant_factor_series (
  trade_date     TEXT NOT NULL CHECK (trade_date GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]'),
  factor_code    TEXT NOT NULL CHECK (factor_code IN ('F1','F2','F3','F4')),
  history_scope  TEXT NOT NULL CHECK (history_scope IN ('DESCRIPTIVE','VALIDATED')),
  ret_raw        REAL NOT NULL,
  calc_version   TEXT NOT NULL,
  row_sha256     TEXT NOT NULL,
  PRIMARY KEY (trade_date, factor_code)
);

CREATE TABLE IF NOT EXISTS quant_factor_ortho (
  asof_date             TEXT NOT NULL CHECK (asof_date GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]'),
  history_scope         TEXT NOT NULL CHECK (history_scope IN ('DESCRIPTIVE','VALIDATED')),
  window_len            INTEGER NOT NULL,
  factor_code           TEXT NOT NULL,
  order_idx             INTEGER NOT NULL,
  n_obs                 INTEGER NOT NULL CHECK (n_obs > 0),
  vif_before            REAL NOT NULL CHECK (vif_before >= 0.999999),
  vif_after             REAL NOT NULL CHECK (vif_after BETWEEN 0.999999 AND 1.000001),
  cond_before           REAL NOT NULL CHECK (cond_before >= 1),
  cond_after            REAL NOT NULL CHECK (cond_after >= 1),
  max_abs_offdiag_after REAL NOT NULL CHECK (max_abs_offdiag_after <= 1e-8),
  calc_version          TEXT NOT NULL,
  row_sha256            TEXT NOT NULL,
  PRIMARY KEY (asof_date, history_scope, factor_code),
  CHECK ((history_scope = 'VALIDATED' AND window_len = 126) OR (history_scope = 'DESCRIPTIVE' AND window_len = 252)),
  CHECK ((factor_code='F1' AND order_idx=1) OR (factor_code='F2' AND order_idx=2) OR
         (factor_code='F3' AND order_idx=3) OR (factor_code='F4' AND order_idx=4))
);

CREATE TABLE IF NOT EXISTS quant_basket_attribution (
  asof_date      TEXT NOT NULL CHECK (asof_date GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]'),
  basket_id      TEXT NOT NULL,
  history_scope  TEXT NOT NULL CHECK (history_scope IN ('DESCRIPTIVE','VALIDATED')),
  window_len     INTEGER NOT NULL,
  factor_code    TEXT NOT NULL CHECK (factor_code IN ('ALPHA','F1','F2','F3','F4','RESID')),
  coef           REAL,
  se_hac         REAL,
  t_hac          REAL,
  r2_incr        REAL CHECK (r2_incr IS NULL OR r2_incr BETWEEN 0 AND 1),
  n_obs          INTEGER NOT NULL CHECK (n_obs >= 0),
  status         TEXT NOT NULL CHECK (status IN ('OK','INSUFICIENTE')),
  calc_version   TEXT NOT NULL,
  row_sha256     TEXT NOT NULL,
  PRIMARY KEY (asof_date, basket_id, history_scope, factor_code),
  CHECK ((history_scope = 'VALIDATED' AND window_len = 126) OR (history_scope = 'DESCRIPTIVE' AND window_len = 252)),
  CHECK (factor_code <> 'ALPHA' OR r2_incr IS NULL),
  CHECK ((status = 'OK') = (coef IS NOT NULL))
);

-- ---------- 4. Camada 1: metricas -------------------------------------
CREATE TABLE IF NOT EXISTS quant_basket_metrics (
  asof_date      TEXT NOT NULL CHECK (asof_date GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]'),
  basket_id      TEXT NOT NULL,
  metric_code    TEXT NOT NULL CHECK (metric_code IN (
      'RET_21','RET_63','VOL_21','VOL_63','DD_CUR_126','MDD_WIN_126','DD_CUR_252','MDD_WIN_252',
      'BR_MA63','BR_MA200','IR_63_SPX','IR_63_RSP','TE_63_SPX','TE_63_RSP')),
  history_scope  TEXT NOT NULL CHECK (history_scope IN ('DESCRIPTIVE','VALIDATED')),
  value          REAL,
  n_valid        INTEGER NOT NULL CHECK (n_valid >= 0),
  n_expected     INTEGER NOT NULL CHECK (n_expected >= 0),
  status         TEXT NOT NULL CHECK (status IN ('OK','INSUFICIENTE')),
  seam_flag      INTEGER NOT NULL DEFAULT 0 CHECK (seam_flag IN (0,1)),
  calc_version   TEXT NOT NULL,
  row_sha256     TEXT NOT NULL,
  PRIMARY KEY (asof_date, basket_id, metric_code, history_scope),
  CHECK ((status = 'OK') = (value IS NOT NULL)),
  CHECK (metric_code NOT LIKE '%\_252' ESCAPE '\' OR history_scope = 'DESCRIPTIVE')
);
CREATE INDEX IF NOT EXISTS idx_qbm_asof ON quant_basket_metrics(asof_date);

CREATE TABLE IF NOT EXISTS quant_cross_metrics (
  asof_date      TEXT NOT NULL CHECK (asof_date GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]'),
  metric_code    TEXT NOT NULL CHECK (metric_code IN ('DISP_STD','DISP_IQR','CORR_PEARSON','CORR_SPEARMAN')),
  horizon        INTEGER NOT NULL CHECK (horizon IN (21,63)),
  scope_key      TEXT NOT NULL CHECK (scope_key IN ('ALL12','CENTRAL')),
  history_scope  TEXT NOT NULL CHECK (history_scope IN ('DESCRIPTIVE','VALIDATED')),
  value          REAL,
  n_baskets      INTEGER NOT NULL CHECK (n_baskets >= 0),
  status         TEXT NOT NULL CHECK (status IN ('OK','INSUFICIENTE')),
  calc_version   TEXT NOT NULL,
  row_sha256     TEXT NOT NULL,
  PRIMARY KEY (asof_date, metric_code, horizon, scope_key, history_scope),
  CHECK ((status = 'OK') = (value IS NOT NULL)),
  CHECK ((metric_code LIKE 'DISP%' AND scope_key = 'ALL12') OR (metric_code LIKE 'CORR%' AND scope_key = 'CENTRAL' AND horizon = 63))
);

-- ---------- 5. Camada 2: regimes --------------------------------------
CREATE TABLE IF NOT EXISTS quant_regime_daily (
  asof_date              TEXT NOT NULL CHECK (asof_date GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]'),
  regime_version         TEXT NOT NULL,
  history_scope          TEXT NOT NULL CHECK (history_scope IN ('DESCRIPTIVE','VALIDATED')),
  candidate_regime       TEXT CHECK (candidate_regime IS NULL OR candidate_regime IN
                           ('ESTRESSE','DETERIORACAO','ROTACAO_DISPERSAO','CONCENTRACAO','EXPANSAO')),
  regime                 TEXT,
  regime_status          TEXT NOT NULL CHECK (regime_status IN ('INICIAL','OK','INCOMPLETO','SEM_DADOS')),
  pending_candidate      TEXT,
  pending_count          INTEGER NOT NULL DEFAULT 0 CHECK (pending_count BETWEEN 0 AND 5),
  regime_since           TEXT,
  positive_confirmation  INTEGER NOT NULL DEFAULT 0 CHECK (positive_confirmation IN (0,1)),
  state_json             TEXT NOT NULL CHECK (json_valid(state_json)),
  reliability_status     TEXT NOT NULL DEFAULT 'PRE_VALIDACAO'
                           CHECK (reliability_status IN ('PRE_VALIDACAO','VALIDACAO_PRELIMINAR','VALIDADO')),
  in_sample              INTEGER NOT NULL CHECK (in_sample IN (0,1)),
  signal_version         TEXT NOT NULL,
  preregistration_sha256 TEXT NOT NULL,
  calc_version           TEXT NOT NULL,
  computed_at_utc        TEXT NOT NULL,
  row_sha256             TEXT NOT NULL,
  PRIMARY KEY (asof_date, regime_version, history_scope),
  FOREIGN KEY (regime_version, regime) REFERENCES regime_definitions(regime_version, regime_code),
  CHECK (regime IS NOT NULL OR regime_status = 'SEM_DADOS'),
  CHECK (history_scope = 'VALIDATED' OR in_sample = 1)
);

-- ---------- 6. Camada 3: decisao (teto) e kill-switch -----------------
CREATE TABLE IF NOT EXISTS quant_decision_daily (
  asof_date              TEXT NOT NULL CHECK (asof_date GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]'),
  regime_version         TEXT NOT NULL,
  mode                   TEXT NOT NULL CHECK (mode IN ('DIAGNOSTICO_COM_TETO','SOMENTE_DIAGNOSTICO')),
  ceiling_final          TEXT NOT NULL CHECK (ceiling_final      IN ('PLENA','REDUZIDA','DEFENSIVA','SUSPENSA')),
  ceiling_regime         TEXT NOT NULL CHECK (ceiling_regime     IN ('PLENA','REDUZIDA','DEFENSIVA','SUSPENSA')),
  ceiling_b              TEXT NOT NULL CHECK (ceiling_b          IN ('PLENA','REDUZIDA','DEFENSIVA','SUSPENSA')),
  ceiling_data           TEXT NOT NULL CHECK (ceiling_data       IN ('PLENA','REDUZIDA','DEFENSIVA','SUSPENSA')),
  ceiling_killswitch     TEXT NOT NULL CHECK (ceiling_killswitch IN ('PLENA','SUSPENSA')),
  ks_active              INTEGER NOT NULL CHECK (ks_active IN (0,1)),
  tese_geral             TEXT,
  n_pilares_sem_cob      INTEGER NOT NULL CHECK (n_pilares_sem_cob BETWEEN 0 AND 3),
  n_regras_sem_cob       INTEGER NOT NULL CHECK (n_regras_sem_cob BETWEEN 0 AND 3),
  b_data_ref             TEXT,
  b_stale                INTEGER NOT NULL CHECK (b_stale IN (0,1)),
  justification_json     TEXT NOT NULL CHECK (json_valid(justification_json)),
  invalidation_condition TEXT NOT NULL CHECK (length(invalidation_condition) > 0),
  costs_modeled          INTEGER NOT NULL DEFAULT 0 CHECK (costs_modeled = 0),
  in_sample              INTEGER NOT NULL CHECK (in_sample IN (0,1)),
  signal_version         TEXT NOT NULL,
  preregistration_sha256 TEXT NOT NULL,
  calc_version           TEXT NOT NULL,
  computed_at_utc        TEXT NOT NULL,
  row_sha256             TEXT NOT NULL,
  PRIMARY KEY (asof_date, regime_version),
  CHECK (instr('SUSPENSA DEFENSIVA REDUZIDA PLENA', ceiling_final) =
         MIN(instr('SUSPENSA DEFENSIVA REDUZIDA PLENA', ceiling_regime),
             instr('SUSPENSA DEFENSIVA REDUZIDA PLENA', ceiling_b),
             instr('SUSPENSA DEFENSIVA REDUZIDA PLENA', ceiling_data),
             instr('SUSPENSA DEFENSIVA REDUZIDA PLENA', ceiling_killswitch))),
  CHECK ((ks_active = 1) = (ceiling_killswitch = 'SUSPENSA')),
  CHECK ((ks_active = 1) = (mode = 'SOMENTE_DIAGNOSTICO'))
);

CREATE TABLE IF NOT EXISTS quant_killswitch_log (
  ks_id          INTEGER PRIMARY KEY,
  asof_date      TEXT NOT NULL CHECK (asof_date GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]'),
  trigger_code   TEXT NOT NULL CHECK (trigger_code IN
                   ('KS1_INGESTAO','KS2_PIT','KS3_DRIFT','KS4_FALSOS_ALARMES','KS5_PREREG','KS6_COBERTURA')),
  action         TEXT NOT NULL CHECK (action IN ('TRIP','REARM')),
  regime_version TEXT NOT NULL,
  reason         TEXT,
  detail_json    TEXT CHECK (detail_json IS NULL OR json_valid(detail_json)),
  created_at_utc TEXT NOT NULL,
  UNIQUE (asof_date, trigger_code, action),
  CHECK (action <> 'REARM' OR (reason IS NOT NULL AND length(reason) > 0))
);

-- ---------- 7. Validacao prospectiva ----------------------------------
CREATE TABLE IF NOT EXISTS quant_event (
  event_id               TEXT PRIMARY KEY,
  event_type             TEXT NOT NULL CHECK (event_type IN
                           ('E1_ESTRESSE','E2_DETERIORACAO','E3_ROTACAO','E4_CONCENTRACAO','E5_EXPANSAO')),
  regime_version         TEXT NOT NULL,
  signal_version         TEXT NOT NULL,
  preregistration_sha256 TEXT NOT NULL,
  open_date              TEXT NOT NULL CHECK (open_date GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]'),
  horizon_h              INTEGER NOT NULL CHECK (horizon_h IN (21,63)),
  due_date_est           TEXT NOT NULL CHECK (due_date_est GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]'),
  in_sample              INTEGER NOT NULL CHECK (in_sample IN (0,1)),
  context_json           TEXT NOT NULL CHECK (json_valid(context_json)),
  computed_at_utc        TEXT NOT NULL,
  UNIQUE (event_type, open_date, regime_version),
  CHECK (due_date_est > open_date),
  CHECK ((event_type = 'E3_ROTACAO' AND horizon_h = 63) OR (event_type <> 'E3_ROTACAO' AND horizon_h = 21))
);

CREATE TABLE IF NOT EXISTS quant_event_outcome (
  event_id               TEXT PRIMARY KEY REFERENCES quant_event(event_id),
  close_date             TEXT NOT NULL CHECK (close_date GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]'),
  outcome                TEXT NOT NULL CHECK (outcome IN ('CONFIRMADO','INVALIDADO','INCONCLUSIVO','INVALIDADO_POR_VERSAO')),
  metric_name            TEXT,
  metric_value           REAL,
  counted_nonoverlap     INTEGER NOT NULL CHECK (counted_nonoverlap IN (0,1)),
  overlap_with_event_id  TEXT,
  superseded_by_sha256   TEXT,
  computed_at_utc        TEXT NOT NULL,
  CHECK (outcome <> 'INVALIDADO_POR_VERSAO' OR (superseded_by_sha256 IS NOT NULL AND counted_nonoverlap = 0)),
  CHECK (outcome IN ('INVALIDADO_POR_VERSAO','INCONCLUSIVO') OR metric_value IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS quant_validation_summary (
  asof_date              TEXT NOT NULL CHECK (asof_date GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]'),
  regime_version         TEXT NOT NULL,
  event_type             TEXT NOT NULL CHECK (event_type IN
                           ('E1_ESTRESSE','E2_DETERIORACAO','E3_ROTACAO','E4_CONCENTRACAO','E5_EXPANSAO')),
  horizon_h              INTEGER NOT NULL CHECK (horizon_h IN (21,63)),
  n_total                INTEGER NOT NULL CHECK (n_total >= 0),
  n_closed               INTEGER NOT NULL CHECK (n_closed >= 0),
  n_nonoverlap           INTEGER NOT NULL CHECK (n_nonoverlap >= 0),
  n_confirmed            INTEGER NOT NULL CHECK (n_confirmed >= 0),
  hit_rate               REAL CHECK (hit_rate IS NULL OR hit_rate BETWEEN 0 AND 1),
  ci_method              TEXT NOT NULL DEFAULT 'WILSON_95' CHECK (ci_method = 'WILSON_95'),
  ci_low                 REAL,
  ci_high                REAL,
  base_rate              REAL NOT NULL CHECK (base_rate BETWEEN 0 AND 1),
  status                 TEXT NOT NULL CHECK (status IN ('AMOSTRA_INSUFICIENTE','EM_ACUMULO','PASSOU','NAO_PASSOU')),
  reliability_status     TEXT NOT NULL CHECK (reliability_status IN ('PRE_VALIDACAO','VALIDACAO_PRELIMINAR','VALIDADO')),
  n_pregoes_oos          INTEGER NOT NULL CHECK (n_pregoes_oos >= 0),
  n_trimestres_oos       INTEGER NOT NULL CHECK (n_trimestres_oos >= 0),
  preregistration_sha256 TEXT NOT NULL,
  row_sha256             TEXT NOT NULL,
  PRIMARY KEY (asof_date, regime_version, event_type),
  CHECK (n_nonoverlap <= n_closed AND n_closed <= n_total AND n_confirmed <= n_closed),
  CHECK (status = 'AMOSTRA_INSUFICIENTE' OR (ci_low IS NOT NULL AND ci_high IS NOT NULL AND ci_low <= ci_high))
);

CREATE TABLE IF NOT EXISTS quant_neff_daily (
  asof_date      TEXT NOT NULL CHECK (asof_date GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]'),
  regime_version TEXT NOT NULL,
  series_code    TEXT NOT NULL CHECK (series_code IN ('CENTRAL_EW_RET','VOL_C','CORR_C')),
  n              INTEGER NOT NULL CHECK (n >= 1),
  k_lags         INTEGER NOT NULL CHECK (k_lags >= 0),
  n_eff          REAL NOT NULL,
  row_sha256     TEXT NOT NULL,
  PRIMARY KEY (asof_date, regime_version, series_code),
  CHECK (n_eff >= 1 AND n_eff <= n)
);

-- ---------- 8. Cache da UI e auditoria de execucao --------------------
CREATE TABLE IF NOT EXISTS quant_viz_payload (
  viz_id          TEXT PRIMARY KEY CHECK (viz_id IN
                    ('V1_REGIME_TETO','V2_MATRIZ_CESTAS','V3_ATRIBUICAO','V4_VALIDACAO')),
  asof_date       TEXT NOT NULL CHECK (asof_date GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]'),
  regime_version  TEXT NOT NULL,
  payload_json    TEXT NOT NULL CHECK (json_valid(payload_json)),
  size_bytes      INTEGER NOT NULL CHECK (size_bytes BETWEEN 2 AND 262144),
  source_sha256   TEXT NOT NULL,
  computed_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quant_run_log (
  run_id            TEXT PRIMARY KEY,
  command           TEXT NOT NULL,
  asof_date         TEXT,
  exit_code         INTEGER NOT NULL CHECK (exit_code BETWEEN 0 AND 10),
  status            TEXT NOT NULL CHECK (status IN ('OK','PARTIAL','FAILED')),
  calc_version      TEXT NOT NULL,
  git_commit        TEXT,
  started_at_utc    TEXT NOT NULL,
  finished_at_utc   TEXT,
  rows_written_json TEXT CHECK (rows_written_json IS NULL OR json_valid(rows_written_json)),
  warnings_json     TEXT CHECK (warnings_json IS NULL OR json_valid(warnings_json))
);

-- ---------- 9. View de estado do kill-switch --------------------------
CREATE VIEW IF NOT EXISTS v_quant_ks_state AS
SELECT k.trigger_code, k.action AS last_action, k.asof_date, k.ks_id
FROM quant_killswitch_log k
WHERE k.ks_id = (SELECT MAX(k2.ks_id) FROM quant_killswitch_log k2 WHERE k2.trigger_code = k.trigger_code);

-- ---------- 10. Guardas de in_sample e pre-registro -------------------
-- in_sample = 0 exige DEPLOY com deploy_date <= asof_date
CREATE TRIGGER IF NOT EXISTS trg_regime_insample_deploy BEFORE INSERT ON quant_regime_daily
WHEN NEW.in_sample = 0 AND NOT EXISTS (
  SELECT 1 FROM preregistration_log p
  WHERE p.entry_type = 'DEPLOY' AND p.regime_version = NEW.regime_version AND p.deploy_date <= NEW.asof_date)
BEGIN SELECT RAISE(ABORT, 'in_sample=0 exige DEPLOY com deploy_date <= asof_date'); END;

CREATE TRIGGER IF NOT EXISTS trg_decision_insample_deploy BEFORE INSERT ON quant_decision_daily
WHEN NEW.in_sample = 0 AND NOT EXISTS (
  SELECT 1 FROM preregistration_log p
  WHERE p.entry_type = 'DEPLOY' AND p.regime_version = NEW.regime_version AND p.deploy_date <= NEW.asof_date)
BEGIN SELECT RAISE(ABORT, 'in_sample=0 exige DEPLOY com deploy_date <= asof_date'); END;

CREATE TRIGGER IF NOT EXISTS trg_event_insample_deploy BEFORE INSERT ON quant_event
WHEN NEW.in_sample = 0 AND NOT EXISTS (
  SELECT 1 FROM preregistration_log p
  WHERE p.entry_type = 'DEPLOY' AND p.regime_version = NEW.regime_version AND p.deploy_date <= NEW.open_date)
BEGIN SELECT RAISE(ABORT, 'in_sample=0 exige DEPLOY com deploy_date <= open_date'); END;

-- calculo tardio (> asof + 5 dias corridos) nao pode ser in_sample = 0
CREATE TRIGGER IF NOT EXISTS trg_regime_insample_late BEFORE INSERT ON quant_regime_daily
WHEN NEW.in_sample = 0 AND date(NEW.computed_at_utc) > date(NEW.asof_date, '+5 day')
BEGIN SELECT RAISE(ABORT, 'calculo tardio: in_sample deve ser 1'); END;

CREATE TRIGGER IF NOT EXISTS trg_decision_insample_late BEFORE INSERT ON quant_decision_daily
WHEN NEW.in_sample = 0 AND date(NEW.computed_at_utc) > date(NEW.asof_date, '+5 day')
BEGIN SELECT RAISE(ABORT, 'calculo tardio: in_sample deve ser 1'); END;

CREATE TRIGGER IF NOT EXISTS trg_event_insample_late BEFORE INSERT ON quant_event
WHEN NEW.in_sample = 0 AND date(NEW.computed_at_utc) > date(NEW.open_date, '+5 day')
BEGIN SELECT RAISE(ABORT, 'calculo tardio: in_sample deve ser 1'); END;

-- SHA de pre-registro precisa existir (entry_type = PREREG) para a versao
CREATE TRIGGER IF NOT EXISTS trg_regime_prereg BEFORE INSERT ON quant_regime_daily
WHEN NOT EXISTS (SELECT 1 FROM preregistration_log p WHERE p.entry_type = 'PREREG'
  AND p.regime_version = NEW.regime_version AND p.preregistration_sha256 = NEW.preregistration_sha256)
BEGIN SELECT RAISE(ABORT, 'preregistration_sha256 nao registrado'); END;

CREATE TRIGGER IF NOT EXISTS trg_decision_prereg BEFORE INSERT ON quant_decision_daily
WHEN NOT EXISTS (SELECT 1 FROM preregistration_log p WHERE p.entry_type = 'PREREG'
  AND p.regime_version = NEW.regime_version AND p.preregistration_sha256 = NEW.preregistration_sha256)
BEGIN SELECT RAISE(ABORT, 'preregistration_sha256 nao registrado'); END;

CREATE TRIGGER IF NOT EXISTS trg_event_prereg BEFORE INSERT ON quant_event
WHEN NOT EXISTS (SELECT 1 FROM preregistration_log p WHERE p.entry_type = 'PREREG'
  AND p.regime_version = NEW.regime_version AND p.preregistration_sha256 = NEW.preregistration_sha256)
BEGIN SELECT RAISE(ABORT, 'preregistration_sha256 nao registrado'); END;

-- ---------- 11. Append-only (todas as tabelas, exceto quant_viz_payload) -
CREATE TRIGGER IF NOT EXISTS trg_ao_upd_preregistration_log BEFORE UPDATE ON preregistration_log BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_del_preregistration_log BEFORE DELETE ON preregistration_log BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_upd_regime_definitions BEFORE UPDATE ON regime_definitions BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_del_regime_definitions BEFORE DELETE ON regime_definitions BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_upd_quant_param_frozen BEFORE UPDATE ON quant_param_frozen BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_del_quant_param_frozen BEFORE DELETE ON quant_param_frozen BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_upd_quant_fetch_log BEFORE UPDATE ON quant_fetch_log BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_del_quant_fetch_log BEFORE DELETE ON quant_fetch_log BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_upd_quant_price_raw BEFORE UPDATE ON quant_price_raw BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_del_quant_price_raw BEFORE DELETE ON quant_price_raw BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_upd_descriptive_history_coverage BEFORE UPDATE ON descriptive_history_coverage BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_del_descriptive_history_coverage BEFORE DELETE ON descriptive_history_coverage BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_upd_quant_factor_series BEFORE UPDATE ON quant_factor_series BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_del_quant_factor_series BEFORE DELETE ON quant_factor_series BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_upd_quant_factor_ortho BEFORE UPDATE ON quant_factor_ortho BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_del_quant_factor_ortho BEFORE DELETE ON quant_factor_ortho BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_upd_quant_basket_attribution BEFORE UPDATE ON quant_basket_attribution BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_del_quant_basket_attribution BEFORE DELETE ON quant_basket_attribution BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_upd_quant_basket_metrics BEFORE UPDATE ON quant_basket_metrics BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_del_quant_basket_metrics BEFORE DELETE ON quant_basket_metrics BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_upd_quant_cross_metrics BEFORE UPDATE ON quant_cross_metrics BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_del_quant_cross_metrics BEFORE DELETE ON quant_cross_metrics BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_upd_quant_regime_daily BEFORE UPDATE ON quant_regime_daily BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_del_quant_regime_daily BEFORE DELETE ON quant_regime_daily BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_upd_quant_decision_daily BEFORE UPDATE ON quant_decision_daily BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_del_quant_decision_daily BEFORE DELETE ON quant_decision_daily BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_upd_quant_killswitch_log BEFORE UPDATE ON quant_killswitch_log BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_del_quant_killswitch_log BEFORE DELETE ON quant_killswitch_log BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_upd_quant_event BEFORE UPDATE ON quant_event BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_del_quant_event BEFORE DELETE ON quant_event BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_upd_quant_event_outcome BEFORE UPDATE ON quant_event_outcome BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_del_quant_event_outcome BEFORE DELETE ON quant_event_outcome BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_upd_quant_validation_summary BEFORE UPDATE ON quant_validation_summary BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_del_quant_validation_summary BEFORE DELETE ON quant_validation_summary BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_upd_quant_neff_daily BEFORE UPDATE ON quant_neff_daily BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_del_quant_neff_daily BEFORE DELETE ON quant_neff_daily BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_upd_quant_run_log BEFORE UPDATE ON quant_run_log BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_ao_del_quant_run_log BEFORE DELETE ON quant_run_log BEGIN SELECT RAISE(ABORT,'append-only'); END;
