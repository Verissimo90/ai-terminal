# SPEC_QUANT.md — Camada Quantitativa do AI Terminal (`quant-v1`)

| Campo | Valor |
|---|---|
| Status | SPEC executável unificada (sem código). Pré-registro formal ocorre ao fim do Bloco 4B |
| Data de referência | 2026-12-19 |
| Versões | `calc_version = quant-v1.0.0` · `regime_version = regime-v1` · `signal_version = sig-v1` |
| Escopo | Camada **complementar** ao MVP 2. Não substitui nem contamina `P1–P6`, `F1–F5`, `S1–S5` |
| Artefatos permitidos | `db/migrations/004_quant_layer.sql` e `src/terminal/quant/**` (+ 1 aba read-only no Streamlit) |

---

## 0. Premissas, lacunas declaradas e interpretações

**Base de leitura.** Os itens abaixo são **dependências a confirmar por inspeção somente-leitura no passo 0 do Bloco 4A** (contra `SPEC.md`, `thesis_log.md`, `config/universo.yaml` e `db/migrations/001`–`003`). Confirmá-los não altera nenhuma decisão metodológica desta spec; apenas preenche nomes exatos de colunas e listas.

| ID | Dependência | Uso | Se divergir |
|---|---|---|---|
| DEP-1 | Nomes/colunas de `pit_select_financeiro`, `pilares_semaforo`, `falseabilidade_estado` e `sinais_compostos_estado` (incl. `cobertura_ok`, `TESE_GERAL`, `data_ref`) | Camada 3 (`ceiling_b` e metadados `S1–S5`) e testes de regressão | Ajustar só `quant/io/adapters_ro.py` |
| DEP-2 | Conjunto de **cestas centrais** (`central = 1`) entre as 12 | Dispersão, correlação, variáveis de estado | Se `SPEC.md` não define, usa-se o conjunto de cestas referenciadas por `P2`, `P3` e `P4`. Exige $|C| \ge 4$; senão 4A para e reporta |
| DEP-3 | Coluna de preço da Camada A (`close` vs. `adj_close`) e tratamento de feriados internacionais em `precos_diarios` | Retornos de preço e auditoria de costura (`seam_flag`) | O adapter usa a mesma convenção da Camada A para evitar falso `seam_flag` em dias ex-dividendo |
| DEP-4 | Domínio de `TESE_GERAL` (`{DE_PE, ATRASOU, FALHOU, INCOMPLETO}` em `003_mvp2_engine.sql`) | Matriz de propagação (§3.5) | Valor fora do domínio → fail-safe `REDUZIDA` + código `UNKNOWN_TESE_VALUE` |
| DEP-5 | Mapa de tickers de `config/universo.yaml` (40 ativos, fallback `ABB -> ABBNY`, benchmarks `SPX/NDX -> ^GSPC/^NDX` e componentes de `CTRL_SEMIS_EX_CESTA`) | Coleta 5a (`prices_yf.py`) e orçamento | Reutilizar mapa de `universo.yaml` via `adapters_ro.py`; $N_{\text{tickers}} \le 60$ |

**Interpretações fixadas:**

- **I-1.** Retornos são **retornos simples de preço** alinhados à convenção confirmada em `DEP-3` (padrão: `close` split-ajustado; `adj_close` guardado para auditoria).
- **I-2.** A coleta de 5 anos vai de `2021-12-01` até a data atual, **uma única vez** (backfill). Linhas com `trade_date < validated_start` entram como `role = DESCRIPTIVE`. Linhas de `validated_start` em diante entram como `role = CROSSCHECK` (só auditoria de costura contra a Camada A). A série validável **sempre vem da Camada A existente**. O módulo `quant` não faz chamadas `yfinance` diárias. `CTRL_SEMIS_EX_CESTA` em `DESCRIPTIVE` é calculada a partir dos seus componentes listados em `config/universo.yaml`.
- **I-3.** "$\ge 50\%$ dos pilares centrais ou regras centrais" é lido **por grupo, com OU**: $\ge 2$ de `{P2, P3, P4}` sem cobertura, **ou** $\ge 2$ de `{F1, F2, F3}` sem cobertura.
- **I-4.** Se **exatamente 1** de `{F1, F2, F3}` estiver sem cobertura, o teto é `REDUZIDA` (simétrico a `{P2, P3, P4}`).
- **I-5.** Limiares dos regimes são **quantis fixos a priori** (q30/q50/q70/q80/q90) de uma distribuição descritiva **congelada** (§3.4). Não são otimizados. Como o congelamento usa dados até `2026-12-19`, tudo anterior ao deploy é `in_sample = 1`.
- **I-6.** Níveis de Camada B (fundamentos/SEC) **só são lidos** pelo `quant`. Qualquer comparação $t$ vs. $t-1$ feita pelo `quant` usa a interseção $t \cap (t-1)$.
- **I-7.** `quant_viz_payload` é **cache regenerável** (`UPSERT`), isento de append-only. É a única tabela quant com essa isenção.

---

## 1. Tabela de Governança dos Componentes

Legenda de confiabilidade: **A** = determinística/verificável; **M** = estatística com amostra moderada; **B** = baixa potência/in-sample, uso só diagnóstico.

| Componente | Dados | Método exato | Confiabilidade justificada | Pode gerar decisão? | Trava |
|---|---|---|---|---|---|
| **C1 Coleta 5a** | `yfinance`: `close`, `adj_close`, `volume`, splits; $\le 60$ tickers (via `universo.yaml`); `2021-12-01` $\to$ `asof` | `yf.download` em lotes $\le 10$ tickers; grava `DESCRIPTIVE`/`CROSSCHECK`; ticker só `eligible` com `n_valid >= 252` | **M**: fonte única, sem auditoria formal. Mitigada por crosscheck contra Camada A | Não | `--max-calls 12`; `price_epoch` (rebase só explícito); ticker curto (`CRWV`/`GEV`) é coletado mas `eligible = 0` até 252 pregões |
| **C2 Cobertura descritiva** | `quant_price_raw` + Camada A (série costurada) | Por ticker: `first/last_valid`, `n_valid`, gaps (datas do calendário SPX sem close), costura (§3.1) | **A** | Não | Escreve `descriptive_history_coverage`; `eligible = 1 <=> n_valid >= 252` (CHECK) |
| **C3 Fatores + ortogonalização + VIF** | Retornos de `SPX`, `NDX`, `RSP`, `CTRL_SEMIS_EX_CESTA` | Gram-Schmidt modificado, ordem fixa `[F1, F2, F3, F4]` (§3.2); VIF antes/depois | **A** para ortogonalidade (`VIF_depois = 1 +- 1e-6`, CHECK). **M-B** para interpretação: 126 obs, 4 regressores | Não | Ordem e janelas em CHECK de schema (126 = `VALIDATED`, 252 = `DESCRIPTIVE`) |
| **C4 Atribuição por cesta** | Retorno EW de cada cesta $\times\ e_1 \dots e_4$ | OLS univariado sobre fatores ortogonais; EP Newey-West (Bartlett); $R^2$ incremental aditivo | **M-B**: 12 cestas $\times$ 2–4 ativos; EP-HAC aproximado | Não | Sem seleção por p-valor; `t_hac` só descritivo. Janela completa dentro do escopo |
| **C5 Métricas de cesta (Camada 1)** | Preços Camada A (+ descritivo no lookback) | M1–M5 do §3.3 | **M**: poucos ativos/cesta $\to$ breadth discreto | Não | Cobertura mínima por janela (`C_MIN_WINDOW_COV`); `status = INSUFICIENTE` em vez de interpolar |
| **C6 Classificador de regime (Camada 2)** | Variáveis de estado S1–S7 + limiares congelados | Prioridade fixa + histerese (§3.4) | **B**: `PRE_VALIDACAO`; limiares extraídos da mesma janela in-sample | Não (insumo do C7) | Rótulo `PRE_VALIDACAO` obrigatório; HMM/clustering proibidos (teste estático) |
| **C7 Teto operacional (Camada 3)** | Regime, `TESE_GERAL`, cobertura `P2–P4`/`F1–F3`, `S1–S5` (informativo), kill-switch | `teto = min(regime, B, dados, KS)` (§3.5) | **A** (regra pura); o conteúdo informacional é **B** | **Sim, só qualitativo**: `PLENA`/`REDUZIDA`/`DEFENSIVA`/`SUSPENSA`. Sem sizing, sem ordens. Só pode **reduzir** | `costs_modeled = 0` (CHECK). Camada A nunca eleva acima de Camada B (CHECK `instr/MIN`) |
| **C8 Kill-switch** | Ingestão, PIT, drift, falsos alarmes, prereg, cobertura | Gatilhos KS1–KS6 (§3.5) | **A** (regras simples e auditáveis) | **Sim, só rebaixar** para `SOMENTE_DIAGNOSTICO` | Rearme manual + condição objetiva (§3.5) |
| **C9 Validação prospectiva** | `quant_event`, `quant_event_outcome` | Eventos E1–E5 não-sobrepostos, $n_{\text{eff}}$ (séries diárias), IC Wilson 95% (§4) | **A** como registro; **B** como potência estatística ($n$ pequeno) | Não (só rótulo de confiabilidade) | `in_sample = 0` só a partir do `DEPLOY` de `quant-v1` (triggers) |
| **C10 Aba Streamlit** | `quant_viz_payload` | 4 visualizações pré-computadas (§2.4) | n/a | Não | `mode=ro`, `PRAGMA query_only=ON`, $\le 2$ queries, sem import de rede, `< 3 s` |

---

## 2. Contratos CLI e Orçamento de Dados

### 2.1 Convenções globais

```text
python -m terminal.cli quant <subcomando> [--db data/ai_terminal.db] [--asof YYYY-MM-DD] [--dry-run] [--run-id ID]
```

- `--asof` é **obrigatório** em todo subcomando que calcula (sem default implícito, para garantir determinismo). `quant status` e `quant verify` são exceções.
- `--asof` precisa ser pregão do calendário SPX da Camada A; caso contrário, exit `2`.
- `stdout` é **sempre um único JSON**; logs vão para `stderr`.
- Escrita idempotente: `INSERT ... ON CONFLICT DO NOTHING`. Se a linha já existir com `row_sha256` diferente $\to$ exit `8` (não determinismo/revisão silenciosa).
- Escritas passam por conexão com `sqlite3.set_authorizer` que **só permite** `INSERT`/`CREATE` em tabelas do conjunto `QUANT_TABLES`. Qualquer escrita fora dele $\to$ exit `9`.

**Envelope JSON (todos os subcomandos):**

```json
{
  "schema": "quant.cli.v1",
  "command": "regime",
  "asof": "2026-12-19",
  "run_id": "20261219T213000Z-ab12",
  "exit_code": 0,
  "status": "OK",
  "calc_version": "quant-v1.0.0",
  "regime_version": "regime-v1",
  "preregistration_sha256": "<64 hex>|null",
  "rows_written": {"quant_regime_daily": 1},
  "rows_skipped_idempotent": 0,
  "warnings": [{"code": "SEAM_WARN", "detail": "..."}],
  "errors": [],
  "result": {},
  "elapsed_ms": 412
}
```

`status` $\in \{\text{OK}, \text{PARTIAL}, \text{FAILED}\}$. `PARTIAL` corresponde a exit `3` (artefatos gravados com marca `INCOMPLETO`).

### 2.2 Subcomandos

| Subcomando | Argumentos | `result` (resumo) | Escreve |
|---|---|---|---|
| `quant collect` | `--start 2021-12-01 --end ASOF [--tickers all\|CSV] [--max-calls 12] [--rebase]` | `calls_used`, `tickers_ok/failed`, `eligible_n`, `short_n` | `quant_fetch_log`, `quant_price_raw` |
| `quant coverage` | `--asof` | por ticker: `n_valid`, `eligible`, `gaps`, `seam_flag` | `descriptive_history_coverage` |
| `quant factors` | `--asof --scope validated\|descriptive\|both` | VIF antes/depois, `cond`, betas/$R^2$ por cesta | `quant_factor_series`, `quant_factor_ortho`, `quant_basket_attribution` |
| `quant metrics` | `--asof [--basket ID]` | M1–M5 + variáveis S1–S7 | `quant_basket_metrics`, `quant_cross_metrics` |
| `quant regime` | `--asof [--backfill-from DATE]` | `regime`, `candidate`, `pending_count`, `reliability_status` | `quant_regime_daily` |
| `quant killswitch` | `--asof [--rearm TRIGGER --reason TEXT]` | gatilhos avaliados e estado | `quant_killswitch_log` |
| `quant ceiling` | `--asof` | `ceiling_final`, componentes, justificativa (+ `S1–S5`), invalidação | `quant_decision_daily` |
| `quant preregister` | `--file prereg.json --tag TAG` | `preregistration_sha256`, `supersedes` | `preregistration_log`, `regime_definitions`, `quant_param_frozen` |
| `quant deploy` | `--tag quant-v1 --date YYYY-MM-DD` | linha `DEPLOY` | `preregistration_log` |
| `quant events` | `--asof [--open] [--close]` | abertos, fechados, invalidados por versão | `quant_event`, `quant_event_outcome` |
| `quant validate` | `--asof` | $n_{\text{eff}}$, IC Wilson 95%, `reliability_status` | `quant_validation_summary`, `quant_neff_daily` |
| `quant snapshot` | `--asof` | 4 payloads, tamanhos | `quant_viz_payload` (UPSERT) |
| `quant verify` | `--anchor 2026-12-19` | hashes vs golden, contagem de tabelas, hash das migrações, tamanho do DB | nada |
| `quant status` | — | última data por tabela, KS ativo, versão, tamanho | nada |
| `quant run-daily` | `--asof [--allow-missing-layer-b]` | orquestra: `verify -> factors -> metrics -> regime -> killswitch -> ceiling -> events -> validate -> snapshot` (fail-fast; exit = maior severidade; exige `evaluate-mvp2 --data-ref D` prévio antes de `ceiling`, salvo `--allow-missing-layer-b`) | todas acima |

### 2.3 Exit codes

| Code | Nome | Significado |
|---|---|---|
| 0 | `OK` | Concluído |
| 1 | `UNEXPECTED` | Exceção não prevista |
| 2 | `ARGS` | Argumento inválido, `asof` não-pregão, `--asof` ausente |
| 3 | `INCOMPLETO` | Gravou, mas há cobertura insuficiente (linhas `INCOMPLETO`/`INSUFICIENTE`) |
| 4 | `PIT_VIOLATION` | `data_publicacao > data_ref` detectado, ou lookahead em teste de guarda |
| 5 | `PREREG_MISMATCH` | SHA256 $\ne$ `preregistration_log`, ou versão não registrada |
| 6 | `KILLSWITCH` | Comando ok, mas estado final = `SOMENTE_DIAGNOSTICO` |
| 7 | `INGESTION_CRITICAL` | Falha crítica de coleta/cobertura de benchmark |
| 8 | `NONDETERMINISM` | Conflito de `row_sha256` em chave idempotente |
| 9 | `DB_SCHEMA` | `004` ausente, DB travado, violação do authorizer |
| 10 | `REGRESSION_FAIL` | Falha nos guardas (a)–(f) do §6.3 |

Precedência quando várias condições coexistem: `4 > 5 > 10 > 9 > 8 > 7 > 6 > 3 > 0`.

### 2.4 Aba Streamlit (4 visualizações pré-computadas)

Todas leem de `quant_viz_payload` (cache UPSERT, 1 linha por `viz_id`). **Nenhum cálculo em runtime.**

| `viz_id` | Visualização | Conteúdo (pré-computado por `quant snapshot`) |
|---|---|---|
| `V1_REGIME_TETO` | Painel de regime e teto | Cartão: regime atual, `regime_since`, candidato pendente + contagem, teto final e componentes, justificativa, **sinais `S1–S5` do MVP 2 (informativo)**, condição de invalidação, estado do kill-switch, `reliability_status`, aviso fixo "custos não modelados". Faixa temporal (últimos 252 pregões) do regime + linhas `VOL_C` e `CORR_C` em relação aos limiares congelados |
| `V2_MATRIZ_CESTAS` | Matriz das 12 cestas | Heatmap cestas $\times$ `{RET_21, RET_63, VOL_21, VOL_63, DD_CUR_126, BR_MA63, BR_MA200, IR_63_SPX, IR_63_RSP}`; cartões de dispersão (std/IQR 21d e 63d) e correlação média central (Pearson e Spearman) |
| `V3_ATRIBUICAO` | Atribuição de fatores | Barras empilhadas de $R^2$ incremental por cesta (`F1`$\to$`F4` + resíduo, janela 126d) + tabela VIF antes/depois + `cond` |
| `V4_VALIDACAO` | Validação prospectiva | Contadores (pregões e trimestres com `in_sample = 0`), tabela E1–E5 (`n`, `n_nonoverlap`, `hit_rate`, IC Wilson 95%, `base_rate`, `status`), progresso dos critérios de saída de `PRE_VALIDACAO` |

**Queries de runtime (máx. 2):**
1. `SELECT viz_id, asof_date, regime_version, payload_json FROM quant_viz_payload` (4 linhas).
2. `SELECT trigger_code, last_action FROM v_quant_ks_state` (para o selo de kill-switch).

**Orçamento:** payload $\le 256\text{ KB}$ cada (CHECK) e total típico $\le 400\text{ KB}$. Conexão `file:...?mode=ro` + `PRAGMA query_only=ON`. Carga da aba `< 3 s` (cold) medida no 4C. O `read_model.py` só expõe `get_quant_payloads()`.

### 2.5 Orçamento de dados

| Item | Backfill único (4A) | Diário (`run-daily`) | Observação |
|---|---|---|---|
| Chamadas `yfinance` | $\le 12$ HTTP ($\le 6$ lotes de $\le 10$ tickers $\times \le 2$ tentativas) | **0** | Preços validáveis vêm da Camada A |
| Linhas `quant_price_raw` | $\approx 60 \times 1.272$ pregões $\approx 76$ mil | 0 | $\approx 9\text{ MB}$ com índices |
| Linhas derivadas por `asof` | — | $\approx 245$: métricas $12\times 12$, atribuição $12\times 7$, ortho 4, cross 12, regime 1, decisão 1 | $\approx 27\text{–}40\text{ KB/dia}$ |
| Backfill derivado `VALIDATED` | $\le 342$ `asof` $\times \approx 245$ linhas | — | $\approx 9\text{ MB}$ |
| Backfill derivado `DESCRIPTIVE` | `regime_daily` diário ($\approx 1.070 \times 1,5\text{ KB}$); métricas/atribuição só em **fim de mês** (60 `asof`) | — | $\approx 4\text{ MB}$ |
| Streamlit | — | $\le 2$ queries, $\le 400\text{ KB}$ lidos | — |
| **Total inicial (estimativa)** | **$\approx 22\text{–}25\text{ MB}$** | **$\approx 10\text{ MB/ano}$** | `quant verify` alerta se tabelas quant $> 100\text{ MB}$ |

Tempo-alvo de `run-daily` $\le 60\text{ s}$ em máquina local.

---

## 3. Especificação Matemática e Regras das 3 Camadas

### 3.1 Convenções comuns

**Calendário.** Pregões = datas com `close` válido de `SPX` na Camada A (e, no descritivo, em `quant_price_raw`). **Sem forward-fill.** Ativo sem `close` numa data (incluindo feriado local de bolsa estrangeira) fica `NaN`.

**Escopos.**
- `VALIDATED`: `asof_date >= validated_start` (primeiro pregão da Camada A). Preços vêm da Camada A.
- `DESCRIPTIVE`: série costurada de 5 anos (`quant_price_raw` com `role = DESCRIPTIVE` antes de `validated_start` + Camada A depois). Uso exclusivo em estatística descritiva, congelamento de limiares e bandas de kill-switch.
- Em métricas de preço (MM200, vol 63d), o lookback de uma data `VALIDATED` pode cruzar a costura. Nesse caso grava-se `seam_flag = 1`. Esse caso só ocorre em datas `in_sample = 1`.
- Atribuição `VALIDATED` exige a janela **inteira** (126) dentro de `VALIDATED`. Atribuição `DESCRIPTIVE` usa janela de 252.

**Universo constante ($t \cap (t-1)$).** O retorno do ativo $i$ em $t$ existe só se $\text{close}_{i,t}$ e $\text{close}_{i,t-1}$ existem. Retorno da cesta $b$:

$$R_{b,t} = \frac{1}{|V_{b,t}|}\sum_{i \in V_{b,t}} r_{i,t},\qquad V_{b,t}=\{i \in b: r_{i,t}\ \text{válido}\}$$

- $R_{b,t}$ é válido se $|V_{b,t}| \ge \max\!\left(\min(2, N_{b,\text{elig}}),\ \lceil C_{\text{MIN\_ASSET\_RATIO}} \cdot N_{b,\text{elig}} \rceil\right)$, onde $N_{b,\text{elig}}$ é o nº de ativos **já elegíveis** da cesta. Isso evita falso `KS6_COBERTURA` em cestas de 1–2 ativos elegíveis (ex.: `ESTENDIDA_CREDITO` enquanto `CRWV < 252` pregões) ou em feriados locais de bolsas internacionais.
- IPOs/spin-offs entram a partir do 1º pregão válido (e `eligible = 1`). **Proibido retroagir pesos** ou reconstruir histórico anterior.
- Toda comparação entre duas datas (retorno, variação de breadth, correlação de ranks entre janelas) usa o conjunto $t \cap (t-1)$. As colunas `n_valid`/`n_expected` registram o tamanho.
- Camada B (27 emissores): o `quant` **não recalcula** pilares. Só lê semáforo/cobertura. Comparações trimestre a trimestre feitas por ele usam a interseção de emissores com dado válido.

**Validade de janela.** Estatística de janela $W$ é calculada se $n_{\text{valid}} \ge \lceil C_{\text{MIN\_WINDOW\_COV}} \cdot W \rceil$ (dias válidos); senão `value = NULL`, `status = INSUFICIENTE`. Nunca se interpola.

**Retornos acumulados.** $C_{b,t,H} = \prod_{s \in (t-H,\, t]} (1 + R_{b,s}) - 1$.  
**Índice da cesta:** $I_{b,t} = \prod_{s \le t} (1 + R_{b,s})$ (EW com rebalanceamento diário).  
**Série `CENTRAL_EW`:** média simples de $R_{b,t}$ sobre cestas centrais válidas ($\ge C_{\text{MIN\_CENTRAL}}$).

**Constantes pré-registradas (não calibradas):**

| Constante | Valor | Constante | Valor |
|---|---|---|---|
| `C_MIN_ASSET_RATIO` | `0.6` | `C_MIN_ASSETS_CAP` | `2` (aplicado via $\min(2, N_{b,\text{elig}})$) |
| `C_MIN_WINDOW_COV` | `0.9` | `C_MIN_BASKETS` (dos 12) | `9` |
| `C_MIN_CENTRAL` | `4` | `KS_REARM_CLEAN_DAYS` | `10` |
| `B_STALE_DAYS` | `7` dias corridos | `MIN_ELIGIBLE_N` | `252` |
| `CI_METHOD` | `WILSON_95` ($z = 1.959964$) | `LATE_COMPUTE_MAX_DAYS` | `5` dias corridos |

### 3.2 Fatores e atribuição (sem multicolinearidade)

**Fatores brutos** (retornos simples diários, ordem imutável):

| # | Código | Definição |
|---|---|---|
| 1 | `F1` | `SPX` |
| 2 | `F2` | `NDX - SPX` |
| 3 | `F3` | `RSP - SPX` |
| 4 | `F4` | `CTRL_SEMIS_EX_CESTA - NDX` |

**Janelas fixas:** $W = 126$ em `VALIDATED`; $W = 252$ apenas em `DESCRIPTIVE`. Rolling com fim em `asof` (só passado).

**Ortogonalização (Gram-Schmidt modificado)**, em cada janela. $f_k$ = fator $k$ centrado pela média da janela:

```text
e1 = f1
para k = 2..4:
    ek = fk
    para j = 1..k-1:
        ek = ek - (<ek, ej> / <ej, ej>) * ej      # uso de ek já atualizado (MGS)
```

- Sem reescalonamento (betas ficam em unidades de retorno).
- **VIF antes:** $\text{VIF}_k = 1 / (1 - R_k^2)$, regredindo $f_k$ nos demais 3 brutos. Reporta-se também $\text{cond}(\text{corr}(f))$.
- **VIF depois:** esperado $1$; tolerância CHECK $|\text{VIF} - 1| \le 10^{-6}$; $\max|\text{offdiag}\,\text{corr}(e)| \le 10^{-8}$. Falha de tolerância é bug de implementação $\to$ exit `1`.

**Regressão por cesta $y = R_b$ (centrada):**

$$\beta_k = \frac{\langle y, e_k\rangle}{\langle e_k, e_k\rangle},\qquad \alpha = \bar{y},\qquad \varepsilon = y - \alpha - \sum_{k=1}^{4} \beta_k e_k$$

$$R^2_{\text{incr},k} = \frac{\langle y,e_k\rangle^2}{\langle e_k,e_k\rangle\,\langle y,y\rangle},\qquad \sum_{k=1}^{4} R^2_{\text{incr},k} + R^2_{\text{resid}} = 1$$

**EP-HAC (Newey-West, Bartlett):** score $u_t = e_{k,t}\varepsilon_t$, $K = \lfloor 4(n/100)^{2/9} \rfloor$ (para $n = 126$ e $n = 252$, $K = 4$). $\widehat{\text{Var}}(\beta_k) = \left(\sum e_{k,t}^2\right)^{-2}\left[\gamma_0 + 2\sum_{l=1}^{K}\left(1 - \frac{l}{K+1}\right)\gamma_l\right]$. `t_hac` é **somente descritivo**: nenhuma regra, limiar ou seleção depende dele.

**Proibido:** reordenar fatores, trocar janelas, selecionar fatores por p-valor.

### 3.3 Camada 1 — Diagnóstico (métricas fixas)

| ID | Métrica | Definição exata |
|---|---|---|
| **M1** | Dispersão cross-sectional | Para $H \in \{21, 63\}$: desvio-padrão (`ddof=1`) e IQR ($Q_3 - Q_1$, interpolação linear) de $C_{b,t,H}$ sobre as 12 cestas. Requer $\ge C_{\text{MIN\_BASKETS}}$ válidas |
| **M2** | Breadth interno | Por cesta: % de ativos com $\text{close} > \text{média}(63)$ e $\text{close} > \text{média}(200)$. Ativo sem janela completa sai do denominador. Válido se denominador $\ge \max(\min(2, N_{b,\text{elig}}), \lceil 0.6 \cdot N_{b,\text{elig}} \rceil)$ |
| **M3** | Vol e drawdown | $\text{VOL}_H = \text{std}(R_b, \text{ddof}=1, H) \cdot \sqrt{252}$ para $H \in \{21, 63\}$. $\text{DD\_CUR\_126} = I_t / \max(I, 126\text{d}) - 1$; $\text{MDD\_WIN\_126} = \min(\text{DD}, 126\text{d})$. Variantes `_252` só em `DESCRIPTIVE`, **nunca** usadas em regime |
| **M4** | Momentum relativo vol-ajustado | $a_t = R_{b,t} - R_{\text{ref},t}$, $\text{ref} \in \{\text{SPX}, \text{RSP}\}$. $\text{IR\_63} = \text{mean}(a, 63) / \text{std}(a, 63, \text{ddof}=1) \cdot \sqrt{252}$; também $\text{TE\_63} = \text{std}(a, 63) \cdot \sqrt{252}$ |
| **M5** | Correlação pairwise entre cestas centrais | Média dos pares (fora da diagonal) de correlação de $R_b$ em 63d. Duas versões: Pearson e Spearman. Requer $\ge C_{\text{MIN\_CENTRAL}}$ |

*Fora de escopo (negado):* HHI/entropia de pesos; skew/kurtose em janelas curtas.

### 3.4 Camada 2 — Regimes determinísticos

**Variáveis de estado diárias** (calculadas com as cestas centrais $C$):

| ID | Definição |
|---|---|
| S1 `VOL_C` | mediana em $C$ de `VOL_21` |
| S2 `CORR_C` | M5 Pearson 63d |
| S3 `BR63_C`, `BR200_C` | mediana em $C$ de `BR_MA63`, `BR_MA200` |
| S4 `DEPTH_C` | mediana em $C$ de `−DD_CUR_126` |
| S5 `DISP63` | M1 desvio-padrão, $H = 63$, 12 cestas |
| S6 `SPREAD63` | $C_{\text{NDX},63} - C_{\text{RSP},63}$ |
| S7 `IRSPX_C` | mediana em $C$ de `IR_63_SPX` |

**Limiares congelados** (`quant_param_frozen`, `source_scope = DESCRIPTIVE`, calculados **uma vez** em `frozen_asof` sobre toda a série descritiva válida, $n_{\text{obs}} \ge 250$): `VOL_C.q70,q90,max` · `CORR_C.q50,q80,max` · `BR63_C.q30,q50` · `BR200_C.q30` · `DEPTH_C.q50,q80` · `DISP63.q80,max` · `SPREAD63.q80`. Quantis por interpolação linear. **Jamais recalculados** dentro de uma `regime_version`.

**Candidato diário $c_t$** (primeira condição verdadeira na ordem de prioridade; `EXPANSAO` é o complemento):

| Prior. | Regime | Condição de candidatura | Entrada | Saída | Teto base |
|---|---|---|---|---|---|
| 1 | `ESTRESSE` | $\text{S1} \ge \text{VOL\_C.q90} \land \text{S2} \ge \text{CORR\_C.q80} \land \text{BR63\_C} \le q_{30}$ | **2** pregões consecutivos com $c = \text{ESTRESSE}$ | **5** pregões consecutivos com $c \ne \text{ESTRESSE}$; novo regime = $c$ do 5º dia | `DEFENSIVA` |
| 2 | `DETERIORACAO` | $\text{S4} \ge \text{DEPTH\_C.q80} \land \text{BR200\_C} \le q_{30} \land \text{S7} < 0$ | 5 consecutivos do mesmo candidato | troca normal (5 consecutivos de outro candidato) | `DEFENSIVA` |
| 3 | `ROTACAO_DISPERSAO` | $\text{S5} \ge \text{DISP63.q80} \land \text{S2} \le \text{CORR\_C.q50}$ | 5 | idem | `REDUZIDA` |
| 4 | `CONCENTRACAO` | $\text{S6} \ge \text{SPREAD63.q80} \land \text{BR63\_C} \le q_{50}$ | 5 | idem | `REDUZIDA` |
| 5 | `EXPANSAO` | complemento (nenhuma de 1–4) | 5 | idem | `PLENA` se `positive_confirmation = 1`, senão `REDUZIDA` |

`positive_confirmation = 1` $\iff \text{BR63\_C} \ge q_{50} \land \text{VOL\_C} \le q_{70} \land \text{DEPTH\_C} \le q_{50}$.

**Algoritmo de histerese** (estado: `regime`, `pending`, `pending_count`):

1. Se alguma variável necessária for `NULL` $\to$ `regime_status = INCOMPLETO`; mantém `regime`; contadores **congelados** (dia não conta).
2. Inicialização: primeiro dia completo $\to$ `regime = c_t`, `regime_status = INICIAL`.
3. Se $c_t = \text{regime}$ $\to$ `pending = NULL`, `pending_count = 0`.
4. Se $\text{regime} \ne \text{ESTRESSE}$ e $c_t = \text{ESTRESSE}$: `pending = ESTRESSE`; se `pending_count >= 2` $\to$ troca.
5. Se $\text{regime} = \text{ESTRESSE}$ e $c_t \ne \text{ESTRESSE}$: `pending_count += 1`; se `pending_count = 5` $\to$ `regime = c_t` do dia. Qualquer $c_t = \text{ESTRESSE}$ zera.
6. Demais trocas: se $c_t = \text{pending}$ $\to$ `+1`, senão `pending = c_t`, `pending_count = 1`; troca quando `pending_count = 5`.
7. `regime_since` = data da troca. A mudança confirmada dispara abertura de evento (§4).

Parâmetros de histerese `(2, 5, 5)` estão em `regime_definitions` e **travados por CHECK**. Mudar exige nova migração.

**Reliability do classificador:**
- `PRE_VALIDACAO` (default).
- `VALIDACAO_PRELIMINAR`: avaliada por `quant validate`. Exige **todos**: (i) $\ge 4$ trimestres civis completos **e** $\ge 252$ pregões com `in_sample = 0`; (ii) $\ge 12$ eventos fechados não-sobrepostos (E1–E5 agregados); (iii) $\ge 3$ tipos distintos com $\ge 3$ eventos cada; (iv) nenhum KS4 ativo; (v) nenhum `INVALIDADO_POR_VERSAO` na versão corrente.
- `VALIDADO`: nunca automático. Exige $\ge 8$ trimestres, $\ge 8$ eventos não-sobrepostos em $\ge 2$ tipos com $\text{ci\_low} > \text{base\_rate}$, e linha `PROMOTE` manual em `preregistration_log`.
- O rótulo **não** eleva teto algum.

### 3.5 Camada 3 — Teto operacional, propagação de `INCOMPLETO` e kill-switch

**Escopo.** Emite apenas faixas qualitativas, com justificativa e condição de invalidação. **Não executa backtest de portfólio. Custos de execução e slippage: fora de escopo, NÃO modelados.** O campo `costs_modeled` é fixo em `0` (CHECK) e a aba exibe aviso.

**Backfill da Camada 3 e ordem operacional obrigatória.** O backfill histórico (`in_sample = 1`) roda até `quant_regime_daily` (Camadas 1 e 2). `quant_decision_daily` (Camada 3) só é computada para `asof >= 2026-12-19` ou datas que possuam snapshot explícito de `evaluate-mvp2` no banco. A idade `B_STALE_DAYS` é medida sobre `data_ref` do último `evaluate-mvp2` (não sobre a data do último 10-Q). **Ordem operacional diária obrigatória:** executar sempre `evaluate-mvp2 --data-ref D` **antes** de `quant run-daily --asof D`. Em `quant run-daily`, uma guarda pré-voo antes de `ceiling` verifica a existência de snapshot da Camada B com `data_ref <= D` e aborta (`exit 2`, sem gravar `quant_decision_daily`) caso ausente, salvo uso explícito de `--allow-missing-layer-b` (emergência/testes sintéticos). O comando unitário `quant ceiling --asof D` isolado preserva o contrato da matriz `ceiling_b` (`B2 -> SUSPENSA` quando `b_data_ref IS NULL`).

**Ordem de severidade:** `PLENA > REDUZIDA > DEFENSIVA > SUSPENSA`.

**Teto final:**

```text
ceiling_final = min( ceiling_regime, ceiling_b, ceiling_data, ceiling_killswitch )
```

**`ceiling_regime`:** tabela do §3.4 (`ESTRESSE`/`DETERIORACAO` $\to$ `DEFENSIVA`; `ROTACAO`/`CONCENTRACAO` $\to$ `REDUZIDA`; `EXPANSAO` $\to$ `PLENA` se `positive_confirmation = 1`, senão `REDUZIDA`).

**`ceiling_data`:** `regime_status = OK|INICIAL` $\to$ `PLENA`; `INCOMPLETO` $\to$ `REDUZIDA`; `SEM_DADOS` $\to$ `SUSPENSA`.

**`ceiling_b` (matriz de propagação — avaliada em ordem, 1ª regra verdadeira vence):**

| # | Condição (Camada B, lida do motor, `data_ref <= asof`, idade $\le$ `B_STALE_DAYS`) | `ceiling_b` |
|---|---|---|
| B1 | `TESE_GERAL == 'FALHOU'` | `SUSPENSA` |
| B2 | $\#\{P_2, P_3, P_4 \text{ com cobertura\_ok} = 0\} \ge 2$ **ou** $\#\{F_1, F_2, F_3 \text{ sem cobertura}\} \ge 2$ | `SUSPENSA` |
| B3 | `TESE_GERAL IN ('INCOMPLETO', 'ATRASOU')` **ou** $\#\{P_2, P_3, P_4 \text{ sem cob.}\} \ge 1$ **ou** $\#\{F_1, F_2, F_3 \text{ sem cob.}\} = 1$ **ou** snapshot do motor ausente/obsoleto (`B_STALE`) | `REDUZIDA` |
| B4 | `TESE_GERAL` fora de `{DE_PE, ATRASOU, FALHOU, INCOMPLETO}` | `REDUZIDA` + `UNKNOWN_TESE_VALUE` |
| B5 | caso contrário (`TESE_GERAL == 'DE_PE'` e cobertura plena em `P2–P4` e `F1–F3`) | `PLENA` |

Linha ausente de `P2`/`P3`/`P4`/`F1`/`F2`/`F3` conta como `cobertura_ok = 0`. **Nenhum sinal da Camada A (preços) pode elevar o teto acima de `ceiling_b`**: garantido pelo `min` e por CHECK no schema.

**Sinais `S1–S5` (informativos):** o estado atual de `S1–S5` (lido de `sinais_compostos_estado`) é incluído em `justification_json` (chave `"signals_mvp2"`) e exibido em `V1_REGIME_TETO`, sem alterar `ceiling_b` na versão `quant-v1`.

**Saídas obrigatórias:** `ceiling_final`; os 4 componentes; `justification_json` (lista ordenada de códigos que causaram cada restrição ativa + snapshot informativo `signals_mvp2`); `invalidation_condition` (texto gerado por template determinístico).

**Kill-switch (rebaixa para `SOMENTE_DIAGNOSTICO` $\Rightarrow$ `SUSPENSA`):**

| ID | Gatilho (determinístico) |
|---|---|
| `KS1_INGESTAO` | Em `asof`: benchmark (`SPX`, `NDX`, `RSP`, `CTRL_SEMIS_EX_CESTA`) sem `close`, **ou** $\ge 20\%$ dos 40 ativos sem `close` ($\ge 8$), **ou** `exit 7` no `run-daily` |
| `KS2_PIT` | Qualquer violação PIT, falha de hash dos guardas (a)–(c) ou do authorizer |
| `KS3_DRIFT` | `VOL_C`, `CORR_C` ou `DISP63` $>$ **máximo** da distribuição descritiva congelada, por **2 pregões consecutivos** |
| `KS4_FALSOS_ALARMES` | Os **3 últimos** eventos de alarme fechados (`E1`, `E2`; ordenados por `close_date`; `INCONCLUSIVO` ignorado) são todos `INVALIDADO` |
| `KS5_PREREG` | SHA256 de `regime_definitions`/`quant_param_frozen` $\ne$ `preregistration_log` |
| `KS6_COBERTURA` | Qualquer cesta central com retorno inválido por **5 pregões consecutivos**, ou $|C| < C_{\text{MIN\_CENTRAL}}$ |

**Rearme.** Só manual: `quant killswitch --rearm KSx --reason "..."`. Exige condição objetiva falsa por $\ge C_{\text{KS\_REARM\_CLEAN\_DAYS}}$ pregões. `KS4` só pode ser rearmado após nova `regime_version` ou registro `PROMOTE`/revisão. O rearme é uma linha nova no log; nada é editado. Estado ativo = última ação do gatilho é `TRIP` (`v_quant_ks_state`).

### 3.6 Os 5 principais modos de falha (*Failure Modes*)

| ID | Modo de falha | Detecção | O que invalida | Ação |
|---|---|---|---|---|
| **FM1** | **Vazamento PIT/lookahead**, incluindo costura descritivo$\leftrightarrow$validado e retroatividade das bandas | Guardas (a)(c)(e); `seam_flag`; testes de data | Toda linha afetada $\to$ `in_sample = 1`; qualquer evento pendente | `KS2`; recompute exige nova versão |
| **FM2** | **Overfitting de limiares**: quantis congelados na mesma janela em que os regimes são estudados | Regra estrutural: tudo anterior ao deploy é `in_sample = 1` | Qualquer alegação de acerto pré-deploy; `VALIDADO` antes de 8 trimestres | Rótulo `PRE_VALIDACAO`; sem backtest de desempenho |
| **FM3** | **Deriva de universo**: IPO/spin-off, troca de composição, poucos ativos por cesta | `n_valid`/`n_expected`; `eligible`; `KS6` | Comparabilidade de séries de cesta e breadth antes/depois da entrada do ativo | $t \cap (t-1)$; `INSUFICIENTE` em vez de imputar |
| **FM4** | **Amostra curta/autocorrelação**: 126 obs, 4 regressores, $n$ de eventos baixo | $n_{\text{eff}}$, `n_nonoverlap`, `AMOSTRA_INSUFICIENTE` | Inferência (`t_hac`, IC, hit-rate); **não** invalida o diagnóstico descritivo | Sem p-valor decisório; IC de Wilson 95% |
| **FM5** | **Falha/revisão do vendor** (`yfinance`): split posterior, delisting, ticker renomeado, divergência vs. Camada A | `quant_fetch_log`, `split_ratio != 1`, `seam_max_abs_ret_diff`, `KS1` | Série descritiva do ticker (marcado `STALE`/`seam_flag`) e eventualmente `KS1` | `--rebase` explícito (novo `price_epoch`, só `DESCRIPTIVE`); nunca sobrescreve |

---

## 4. Protocolo de Validação Prospectiva (`in_sample = 0`)

### 4.1 Regras gerais

- **Início:** `in_sample = 0` só em `asof >= deploy_date` da linha `DEPLOY` de `quant-v1`, e só se `computed_at_utc <= asof + 5 dias` (absorve feriados prolongados de 4 dias + fuso BRT $\to$ UTC; cálculo mais tardio vira `in_sample = 1`). Triggers de schema impõem as duas regras. Antes do deploy: `in_sample = 1`.
- **Abertura de evento:** no dia em que o regime **muda de forma confirmada** (histerese satisfeita) com `regime_status = OK`. `E5` abre só se `positive_confirmation = 1`.
- **Janela de resultado:** encerramento exato no $h$-ésimo pregão real do `SPX` após `open_date` (`due_date_est` é apenas estimativa calendário na abertura, sem exigir igualdade com `close_date`). Dado faltante no vencimento: espera até $+5$ pregões; depois `INCONCLUSIVO` com `metric_value NULL`.
- **Não-sobreposição:** por tipo e versão, em ordem de `open_date`, aceita-se o evento se `open_date` estiver a $\ge h$ pregões do último evento aceito. Os demais ficam `counted_nonoverlap = 0` (registrados, **não** contam em `n_nonoverlap` nem no IC).
- **Referência `CENTRAL_EW`:** série do §3.1. `FWD_VOL21` = vol anualizada de `CENTRAL_EW` em $t+1 \dots t+21$. `FWD_MDD21` = $\min_s(I_s/I_t - 1)$, $s \in t+1 \dots t+21$.
- **Base-rates e quantis $q$ dos eventos:** distribuições incondicionais **descritivas congeladas** em `quant_param_frozen` (`FWDVOL21_CEW.q50,q75`; `FWDMDD21_CEW.q25,q50`; `BASE.E1..E5`).

### 4.2 Tabela operacional de eventos

| Evento | Horizonte $h$ | Critério de confirmação | Critério de invalidação (falso alarme) | Métrica | Base-rate | IC 95% |
|---|---|---|---|---|---|---|
| **E1** Entrada em `ESTRESSE` | 21 | `FWD_VOL21 >= q75` | `FWD_VOL21 <= q50` (entre $q_{50}$ e $q_{75}$ = `INCONCLUSIVO`) | `hit_rate = confirmados / n_nonoverlap` | `0.25` | Wilson 95% sobre `n_nonoverlap` |
| **E2** Entrada em `DETERIORACAO` | 21 | `FWD_MDD21 <= q25` | `FWD_MDD21 >= q50` | `hit_rate` | `0.25` | Wilson 95% sobre `n_nonoverlap` |
| **E3** Entrada em `ROTACAO_DISPERSAO` | 63 | $\rho_{\text{Spearman}}(C_{b,63}(t), C_{b,63}(t+63)) \le 0.50$ sobre cestas em $t \cap (t+63)$ ($\ge 8$) | $\rho > 0.50$ | `hit_rate` | `BASE.E3` (frequência descritiva) | Wilson 95% sobre `n_nonoverlap` |
| **E4** Entrada em `CONCENTRACAO` | 21 | `FWD_MDD21(CENTRAL_EW) - FWD_MDD21(RSP) < 0` | $\ge 0$ | `hit_rate` | `BASE.E4` (frequência descritiva) | Wilson 95% sobre `n_nonoverlap` |
| **E5** Entrada em `EXPANSAO` (confirmada) | 21 | `FWD_MDD21 >= q50` | `FWD_MDD21 <= q25` | `hit_rate` | `0.50` | Wilson 95% sobre `n_nonoverlap` |

`INCONCLUSIVO` conta como **não-acerto** no `hit_rate` (conservador). `E1` e `E2` são os eventos de "alarme" para o `KS4`.

### 4.3 Fórmulas fixas

**$n_{\text{eff}}$ para séries diárias** (Newey-West/Bartlett), em `quant_neff_daily` para `CENTRAL_EW_RET`, `VOL_C`, `CORR_C`:

$$n_{\text{eff}} = \frac{n}{1 + 2\sum_{k=1}^{K}\left(1 - \frac{k}{K+1}\right)\hat{\rho}_k}, \qquad K = \lfloor 4(n/100)^{2/9} \rfloor$$

- $\hat{\rho}_k$ = autocorrelação amostral (denominador $\sum(x-\bar{x})^2$).
- Resultado limitado a $[1, n]$: denominador $\le 0 \Rightarrow n_{\text{eff}} = n$.
- Uso: IC de médias condicionais por regime ($\bar{x} \pm 1.96 \cdot s / \sqrt{n_{\text{eff}}}$), apenas descritivo.

**IC 95% para eventos não-sobrepostos (Intervalo de Wilson):** cada evento não-sobreposto já encapsula um bloco de $h$ pregões. Para $\hat{p} = k / n_{\text{no}}$ (onde $n_{\text{no}} = \text{n\_nonoverlap} \ge 5$) e $z = 1.959964$:

$$\text{IC}_{\text{Wilson}, 95\%} = \frac{\hat{p} + \frac{z^2}{2n_{\text{no}}} \pm z\sqrt{\frac{\hat{p}(1-\hat{p})}{n_{\text{no}}} + \frac{z^2}{4n_{\text{no}}^2}}}{1 + \frac{z^2}{n_{\text{no}}}}$$

**Status por tipo** (`quant_validation_summary`):

| Condição | Status |
|---|---|
| `n_nonoverlap < 5` | `AMOSTRA_INSUFICIENTE` (`ci_low = NULL`, `ci_high = NULL`) |
| `ci_low > base_rate` | `PASSOU` |
| `ci_high < base_rate` | `NAO_PASSOU` |
| demais | `EM_ACUMULO` |

Sem correção de multiplicidade: por isso `VALIDADO` exige $\ge 2$ tipos com `PASSOU` (§3.4) e aprovação manual.

### 4.4 Versionamento e imutabilidade

- Toda linha de `quant_regime_daily`, `quant_decision_daily`, `quant_event` carrega `regime_version`, `signal_version`, `preregistration_sha256`. Triggers verificam que o SHA existe em `preregistration_log` como `PREREG`.
- `preregistration_sha256` = SHA256 do JSON canônico (chaves ordenadas, UTF-8, LF) de: `regime_definitions`, `quant_param_frozen`, definições E1–E5, constantes do §3.1, ordem/janelas de fatores, matriz do §3.5, parâmetros KS.
- Qualquer mudança de regra $\Rightarrow$ nova `regime_version` + linha `SUPERSEDE` (com `supersedes_sha256`). Eventos **encerrados** permanecem imutáveis. Eventos **pendentes** da versão anterior recebem outcome `INVALIDADO_POR_VERSAO` (linha nova em `quant_event_outcome`).
- Todas as tabelas de auditoria são **append-only** (triggers `BEFORE UPDATE/DELETE -> ABORT`).

---

## 5. Schema — `db/migrations/004_quant_layer.sql`

Regras: apenas `CREATE ... IF NOT EXISTS`; nenhuma alteração em objetos de `001–003`; **sem `AUTOINCREMENT`** (evita criar `sqlite_sequence` e alterar a contagem de tabelas); o runner de migração envolve em transação. Tabelas novas: **20** + 1 view.

```sql
-- =====================================================================
-- 004_quant_layer.sql  (aditiva, idempotente; não toca 001-003)
-- =====================================================================

-- ---------- 1. Governança / pré-registro ------------------------------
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

-- ---------- 3. Fatores e atribuição ----------------------------------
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
```

---

## 6. Rastreabilidade, Regressão e Roteiro

### 6.1 Matriz de rastreabilidade (`Requisito -> Tabela -> Módulo -> Teste offline`)

Módulos sob `src/terminal/quant/`. Testes sob `tests/quant/`. Dados sintéticos com semente fixa; **nenhum teste usa rede** (`yfinance` é substituído por `FakeYF`).

| Req | Requisito | Tabela(s) | Módulo | Teste offline |
|---|---|---|---|---|
| R01 | Coleta 5a só com `len >= 252` (`CRWV`/`GEV` não quebram) | `quant_price_raw`, `descriptive_history_coverage` | `io/prices_yf.py`, `stats/coverage.py` | `test_coverage_251_vs_252`, `test_late_ipo_collect_ok` |
| R02 | `DESCRIPTIVE` vs `VALIDATED` separados | todas com `history_scope` | `stats/universe.py` | `test_scope_split_and_seam_flag` |
| R03 | Universo constante $t \cap (t-1)$, sem retroagir pesos | `quant_basket_metrics` (`n_valid`) | `stats/universe.py` | `test_intersection_no_backfill_weights` |
| R04 | Gram-Schmidt em ordem fixa | `quant_factor_ortho` | `stats/ortho.py` | `test_mgs_vs_qr`, `test_order_is_immutable` |
| R05 | Janelas 126 (`VALIDATED`) / 252 (`DESCRIPTIVE`) | CHECK em `ortho`/`attribution` | `stats/ortho.py` | `test_window_check_rejects_other_lengths` |
| R06 | VIF antes/depois | `quant_factor_ortho` | `stats/ortho.py` | `test_vif_after_equals_one`, `test_vif_before_known_case` |
| R07 | Métricas M1–M5 | `quant_basket_metrics`, `quant_cross_metrics` | `stats/metrics.py` | `test_m1_m5_golden_values` |
| R08 | 5 regimes exclusivos, prioridade fixa | `quant_regime_daily`, `regime_definitions` | `regime/classifier.py` | `test_priority_truth_table` |
| R09 | Histerese 5/2/5 | `regime_definitions` (CHECK) | `regime/hysteresis.py` | `test_hysteresis_scenarios` |
| R10 | `PRE_VALIDACAO` e critério de promoção | `quant_validation_summary` | `validation/status.py` | `test_reliability_promotion_rules` |
| R11 | Teto qualitativo + justificativa (`S1–S5` informativo) + invalidação | `quant_decision_daily` | `ceiling/layer3.py` | `test_ceiling_outputs_complete` |
| R12 | Propagação de `INCOMPLETO` e `ATRASOU` | `quant_decision_daily` | `ceiling/layer3.py` | `test_incompleto_matrix_exhaustive` |
| R13 | Camada A não eleva acima de B | CHECK `instr/MIN` | `ceiling/layer3.py` | `test_never_above_ceiling_b` |
| R14 | Custos não modelados | `costs_modeled = 0` | `ceiling/layer3.py` | `test_costs_flag_and_no_backtest_imports` |
| R15 | Kill-switch KS1–KS6 e rearme | `quant_killswitch_log`, `v_quant_ks_state` | `ceiling/killswitch.py` | `test_ks_each_trigger`, `test_ks_rearm_rules` |
| R16 | `in_sample = 0` só após `DEPLOY` e $\le +5$ dias | triggers | `versioning.py` | `test_insample_requires_deploy`, `test_late_compute_is_insample1` |
| R17 | Fórmula $n_{\text{eff}}$ | `quant_neff_daily` | `validation/neff.py` | `test_neff_ar1_analytic`, `test_neff_clipped` |
| R18 | Eventos não-sobrepostos + IC Wilson 95% | `quant_event`, `quant_event_outcome`, `quant_validation_summary` | `validation/events.py`, `validation/wilson.py` | `test_nonoverlap_greedy`, `test_wilson_ci_exact` |
| R19 | Versionamento e `INVALIDADO_POR_VERSAO` | `preregistration_log` | `versioning.py` | `test_supersede_closes_pending`, `test_closed_events_immutable` |
| R20 | Escopo negado (HMM, clustering, otimização, LangChain, vetoriais) | — | `tests/quant/test_static.py` | `test_forbidden_imports_in_quant` |
| R21 | Regressão MVP 1–2 (a)–(f) | — | `tests/quant/test_regression_mvp.py` | ver §6.3 |
| R22 | Streamlit read-only `< 3 s` | `quant_viz_payload` | `viz/payloads.py`, `read_model.py` | `test_streamlit_cold_load`, `test_streamlit_query_budget` |
| R23 | Idempotência/determinismo | chaves únicas + `row_sha256` | `io/writer.py` | `test_rerun_inserts_zero_rows`, `test_conflict_exit8` |
| R24 | Append-only | triggers | schema | `test_update_delete_abort` |
| R25 | Contratos CLI e exit codes | `quant_run_log` | `cli_quant.py` | `test_cli_envelope_schema`, `test_exit_code_precedence` |
| R26 | Orçamento de dados | `quant_fetch_log` | `io/prices_yf.py` | `test_max_calls_cap`, `test_db_growth_budget` |

### 6.2 Layout de módulos

```text
src/terminal/quant/
  __init__.py  contracts.py  versioning.py  cli_quant.py
  io/         adapters_ro.py  prices_yf.py  writer.py   # único ponto que importa terminal.* fora de quant
  stats/      universe.py  coverage.py  ortho.py  hac.py  metrics.py
  regime/     state.py  classifier.py  hysteresis.py
  ceiling/    layer3.py  killswitch.py
  validation/ events.py  neff.py  wilson.py  status.py
  viz/        payloads.py
tests/quant/  {golden/, fixtures/, test_*.py}
```

### 6.3 Testes de regressão obrigatórios (MVP 1 e 2)

Todos rodam em **cópia temporária** do DB e comparam com *golden files* gerados **antes** de qualquer código `quant` (passo 0 do 4A).

| ID | Teste |
|---|---|
| (a) | SHA256 do resultado de `pit_select_financeiro(data_ref)` para `2026-12-19` + 3 datas históricas fixas, antes e depois de `run-daily` e da migração `004` |
| (b) | Conjunto de tabelas pré-existentes idêntico ao golden; após `004`: **exatamente +20 tabelas e +1 view**; sem `sqlite_sequence` nova |
| (c) | Snapshot imutável: hash das linhas de `pilares_semaforo` e `falseabilidade_estado` para `2026-12-19` igual ao golden |
| (d) | **AST/imports:** percorre `src/terminal/**.py` fora de `quant/`. Só `cli.py` e `read_model.py` podem importar `terminal.quant`. Inverso: dentro de `quant/`, só `quant/io/` importa outros módulos de `terminal.*`. Proibidos em `quant/`: `hmmlearn`, `sklearn.cluster`, `sklearn.mixture`, `statsmodels.tsa.regime_switching`, `scipy.optimize`, `cvxpy`, `langchain*`, `chromadb`, `faiss`, `pinecone`. Proibidos na UI: `yfinance`, `requests`, `httpx`, `urllib.request` |
| (e) | Após o pipeline completo, hash de **todas as tabelas não-quant** idêntico (authorizer e isolamento) |
| (f) | SHA256 dos arquivos `001`, `002`, `003` idêntico ao golden; migração `004` aplicada duas vezes sem erro e sem diferença |

### 6.4 Roteiro em 3 blocos

#### Bloco 4A — Fundação estatística e fatores (sem decisão)

**Entrega:**
- Passo 0: inspeção somente-leitura (`DEP-1`…`DEP-5`), geração dos golden files.
- `004_quant_layer.sql` completa; módulos `io/`, `stats/`; CLI `collect`, `coverage`, `factors`, `metrics`, `verify`, `status`.
- Nada de regime, teto ou evento.

**Critérios de aceitação objetivos:**

| ID | Critério |
|---|---|
| AC-4A-1 | `pytest tests/quant -m 4A` passa **100% offline** |
| AC-4A-2 | Regressão (a)–(f) verdes |
| AC-4A-3 | Fixture com ticker de 251 pregões $\Rightarrow$ `eligible = 0`; com 252 $\Rightarrow$ `eligible = 1`; coleta de IPO tardio sai com exit `0` |
| AC-4A-4 | $\text{vif\_after} \in 1 \pm 10^{-6}$ em todas as janelas; Gram-Schmidt vs. QR (normalizado por sinal) com diferença $\le 10^{-10}$ |
| AC-4A-5 | Inserir janela $\ne 126/252 \Rightarrow$ violação de CHECK; reordenar fatores é impossível pelo schema |
| AC-4A-6 | 2ª execução de cada comando insere **0** linhas e sai com `0`; perturbar um dado $\Rightarrow$ exit `8` |
| AC-4A-7 | `collect` com `--max-calls 12` nunca ultrapassa o teto (teste com falhas simuladas) |
| AC-4A-8 | Backfill completo em fixture $\Rightarrow$ crescimento do DB $\le 30\text{ MB}$ |
| AC-4A-9 | $t \cap (t-1)$: injetar ativo novo no dia $t$ não altera $R_{b,t-1}$ nem retroage pesos |
| AC-4A-10 | `run` não escreve fora das 20 tabelas (authorizer $\Rightarrow$ exit `9` num teste de violação deliberada) |

#### Bloco 4B — Regimes, Camada 3 e kill-switch

**Entrega:** `regime/`, `ceiling/`, `versioning.py`; CLI `regime`, `ceiling`, `killswitch`, `preregister`; retro-cálculo de regimes (`in_sample = 1`) sobre o descritivo, com tabela de frequência de regimes **sem** qualquer métrica de desempenho; geração de `prereg_v1.json`, congelamento e registro do SHA.

**Critérios de aceitação objetivos:**

| ID | Critério |
|---|---|
| AC-4B-1 | Tabela-verdade da prioridade: para cada combinação de condições de `ESTRESSE`…`CONCENTRACAO`, o regime candidato é o de menor `priority_rank` verdadeiro; `EXPANSAO` só no complemento |
| AC-4B-2 | Histerese: 4 dias consecutivos de candidato novo **não** trocam; 5 trocam. `ESTRESSE`: 1 dia não entra, 2 entram; saída com 4 dias de $c \ne \text{ESTRESSE}$ não sai, 5 saem; dia `INCOMPLETO` não conta e não zera |
| AC-4B-3 | **Matriz de propagação exaustiva:** enumeração completa de $2^3\ (\text{cobertura P2–P4}) \times 2^3\ (\text{cobertura F1–F3}) \times \{\text{DE\_PE}, \text{ATRASOU}, \text{INCOMPLETO}, \text{FALHOU}, \text{DESCONHECIDO}\} \Rightarrow$ resultado = regras B1–B5; propriedade $\text{ceiling\_final} \le \text{ceiling\_b}$ em 100% dos casos |
| AC-4B-4 | Cada KS1–KS6 é disparado por fixture dedicada e produz `ceiling_final = SUSPENSA` e `mode = SOMENTE_DIAGNOSTICO`; rearme sem condição limpa é recusado |
| AC-4B-5 | Adulterar 1 byte de `regime_definitions`/`quant_param_frozen` $\Rightarrow$ `KS5` e exit `5` |
| AC-4B-6 | Linhas de decisão sempre trazem `justification_json` (incluindo `signals_mvp2`) e `invalidation_condition` não vazios; `costs_modeled = 0` |
| AC-4B-7 | Teste estático: nenhum símbolo de backtest/PnL/otimização em `ceiling/` |
| AC-4B-8 | Regressão (a)–(f) verdes após cada comando novo |

#### Bloco 4C — Validação prospectiva e aba Streamlit

**Entrega:** `validation/`, `viz/`; CLI `events`, `validate`, `snapshot`, `deploy`, `run-daily`; aba Streamlit com as 4 visualizações; tag `quant-v1` + linha `DEPLOY`.

**Critérios de aceitação objetivos:**

| ID | Critério |
|---|---|
| AC-4C-1 | $n_{\text{eff}}$ de AR(1) sintético ($\phi = 0.5$, $n = 2.000$, semente fixa) dentro de $\pm 15\%$ de $n(1-\phi)/(1+\phi)$; sempre em $[1, n]$; denominador $\le 0 \Rightarrow n$ |
| AC-4C-2 | Seleção de eventos não-sobrepostos: casos com eventos a $h-1$ e $h$ dias de distância $\Rightarrow$ só o 2º é aceito; eventos sobrepostos nunca entram em `n_nonoverlap` |
| AC-4C-3 | IC Wilson 95%: validado contra valores analíticos exatos; `n_nonoverlap < 5` $\Rightarrow$ `AMOSTRA_INSUFICIENTE` e `ci_low`/`ci_high` nulos |
| AC-4C-4 | Supersede: nova versão $\Rightarrow$ eventos pendentes ganham `INVALIDADO_POR_VERSAO`; eventos fechados permanecem idênticos (hash antes/depois) |
| AC-4C-5 | Antes do `DEPLOY`, qualquer linha com `in_sample = 0` é rejeitada; depois, linha calculada com `computed_at > asof + 5 dias` é rejeitada como `0` |
| AC-4C-6 | Critérios de `VALIDACAO_PRELIMINAR` testados com fixtures (cada item (i)–(v) falhando isoladamente impede a promoção); `VALIDADO` nunca é automático |
| AC-4C-7 | Streamlit: carga a frio `< 3 s` (p95 de 20 execuções, DB com $\ge 12$ meses de dados quant); **$\le 2$ queries** (contagem via `sqlite3.set_trace_callback`); conexão `mode=ro`; sem importar `yfinance`/`requests`/`httpx`; `size_bytes <= 262144` por payload |
| AC-4C-8 | `run-daily` em DB fixture $\le 60\text{ s}$; exit code segue a precedência do §2.3 |
| AC-4C-9 | Regressão (a)–(f) verdes; `quant verify --anchor 2026-12-19` $\Rightarrow$ exit `0` |
| AC-4C-10 | Tag `quant-v1` criada **somente** se AC-4A, AC-4B e AC-4C estiverem integralmente verdes |

---

## 7. Resumo do que é e do que **não** é decisão

- **Gera decisão (apenas rebaixar/limitar):** Camada 3 (`ceiling_final`) e kill-switch.
- **Nunca gera decisão:** coleta, cobertura, fatores, atribuição, métricas, regime (insumo), validação, Streamlit.
- **Fora de escopo, por regra:** backtest de pesos, otimização de limiares, seleção de fatores por p-valor, HMM/Markov/clustering como decisor, `RSP` como fator único, tratamento de retornos como i.i.d., LangChain/vetoriais, alteração de `001–003`, chamadas de API ou cálculo pesado no Streamlit, modelagem de custos/slippage.

---

## 8. Limitações Conhecidas (Auditoria Pré-Deploy — F-10)

As limitações operacionais e de resolução temporal abaixo são aceitas conscientemente no contrato `quant-v1` (sem mitigação adicional em código neste ciclo) e devem ser consideradas na leitura dos diagnósticos e da validação prospectiva:

1. **Granularidade diária `YYYY-MM-DD` (filings SEC pós-16:00 ET):** O filtro PIT da Camada B (`pit_select_financeiro`, `data_publicacao <= data_ref`) opera em resolução de data civil (`YYYY-MM-DD`), sem carimbo intradiário de hora/minuto (`filed_at` da SEC EDGAR `companyfacts` fornece apenas a data). Consequentemente, filings submetidos após o fechamento do pregão de Nova York (16:00 ET) no dia `D` passam a ser visíveis já na avaliação de `data_ref = D`, gerando potencial vazamento intradiário de até 1 pregão em execuções retrospectivas no próprio dia `D`. Como o módulo `quant` não realiza backtest de execução intradiária nem gera ordens de compra/venda — apenas teto qualitativo de postura diária — e o fechamento da rotina diária ocorre pós-mercado, o impacto operacional é delimitado a essa janela de 1 pregão.
2. **Séries macroeconômicas (`macro_series`) sem vintage ALFRED:** As séries obtidas do FRED (como `PCU335311335311` / PPI de transformadores para `P2.3`, e taxas de câmbio `DEXTAUS`/`DEXUSEU`) armazenam a série mais recente publicada pelo endpoint padrão FRED, sem histórico de revisões *as-reported* (ALFRED). Revisões posteriores de índices BLS (especialmente os 4 meses preliminares do PPI) podem alterar retroativamente leituras passadas de `P2.3` caso a série seja recoletada; em contrapartida, `P2.3` não integra `F1–F5` nem os limiares da Camada 2.
3. **Relação com o buffer `+5 day` de `in_sample = 0`:** Os triggers `trg_*_insample_late` (§4.1 e §5) permitem `date(computed_at_utc) <= date(asof_date, '+5 day')` para absorver feriados prolongados de até 4 dias e diferença de fuso horário BRT $\to$ UTC sem reclassificar rotinas operacionais legítimas para `in_sample = 1`. Essa tolerância implica que uma execução atrasada em até 5 dias corridos após `asof` (dentro do período prospectivo pós-`DEPLOY`) ainda seria aceita como `in_sample = 0` se rodada tardiamente; a mitigação operacional é executar `evaluate-mvp2 --data-ref D` seguido de `quant run-daily --asof D` no próprio dia `D` (após o fechamento) e auditar `computed_at_utc` versus `asof_date` em revisões periódicas.
