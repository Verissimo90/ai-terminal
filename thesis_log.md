# Thesis Log — Disciplina de Falseabilidade (v1.1)

> **Governança (append-only):** Este ficheiro regista o enunciado da tese, o universo congelado e as condições de falseabilidade **antes da execução do MVP 2**, evitando mover os critérios após observar os dados. Alterações futuras devem ser anexadas no histórico de revisões com justificativa explícita, preservando a tag git de referência (`thesis-v1`).

---

## 1. Metadados do Contrato

| Campo | Valor |
|---|---|
| **Versão do contrato** | `v1.1` |
| **Tag git de referência** | `thesis-v1` |
| **Data de congelamento** | `2026-12-18` |
| **Regra de backfill** | Todo dado/backfill anterior à tag git `thesis-v1` é marcado com `in_sample = 1`. |
| **Calibração mínima** | Com `N < 12` observações, exibir apenas nível e tendência com estado `PENDENTE_CALIBRACAO`. |
| **Backfill EDGAR** | `>= 20` trimestres (desde `2021Q1`), apenas para percentis descritivos (nunca baseline fixo). |

---

## 2. Enunciado da Tese (`T`)

> **Tese T:** Até 2027, a aceleração econômica de IA se sustenta porque o capital implantado é recuperado por receita contratada e consumo real, sem depender de financiamento externo crescente.

---

## 3. Condições de Falseabilidade (`F1`–`F5`, v1.1)

Todas as condições são baseadas em sinal ou direção, sem cortes numéricos inventados.

| ID | Condição | Regra fechada (v1.1) | Estado intermediário / exceções |
|---|---|---|---|
| **F1** | Retorno sobre capital em deterioração | `P4.2 (E_L)` cai em `>= 2` de `3` emissores (`AMZN`, `MSFT`, `GOOGL`) enquanto `CAPEX_TTM YoY > 0` por **3 trimestres consecutivos**. | Estado `ALERTA` aos **2 trimestres consecutivos**. `META = N/A` apenas em `P4.2`. `MSFT` e `GOOGL` marcados como proxy (Classe C). |
| **F2** | Demanda contratada não sustenta a oferta | YoY do RPO de nuvem (`P3.1`) desacelera em `>= 3` de `4` fontes (`MSFT`, `AMZN`, `GOOGL`, `ORCL`) e `CAPEX_TTM` agregado dos Big4 não cai por **3 trimestres consecutivos**. | `ORCL` pertence à cesta `ESTENDIDA_CREDITO` (`entra_no_score = 0`), mas conta explicitamente em `F2`. |
| **F3** | Dependência de financiamento externo | `P4.1 (CAPEX / CFO TTM) > 1` em `>= 2` de `4` hyperscalers (`MSFT`, `GOOGL`, `AMZN`, `META`) **e** `P4.4` (emissão líquida de dívida / CAPEX) agregado `> 0` e não menor que no trimestre anterior por **3 trimestres consecutivos**. | Estado `ALERTA` aos **2 trimestres consecutivos**. Leitura aritmética de `CAPEX/CFO > 1`: gasto supera geração de caixa. |
| **F4** | Agentes não chegaram à produção | `P3.2 a(t) < 0` (desaceleração da mediana YoY de `SNOW`, `DDOG`, `MDB`, `NET`) **e** desaceleração do YoY de cRPO/RPO de `NOW` e `CRM` (**ambos**, `P3.4`) por `>= 2` trimestres dentro de uma janela de **4 trimestres**. | `P3.3` (ARR privado: OpenAI/Anthropic/Cursor, Classe C) é **apenas contexto e nunca trava F4**. |
| **F5** | Gargalo virou ciclo de estoque | Receita mensal da TSMC em USD (`NTD / DEXTAUS`, `P2.2`) com YoY `< 0` por **3 meses consecutivos** **e** `P2.4 (DIO_TTM)` com YoY crescente em `>= 3` de `4` emissores (`NVDA`, `AMD`, `MU`, `AVGO`) por **2 trimestres**. | FX de fluxo via média do período (`FRED DEXTAUS`, operação `DIVIDIR`). |

### Regra de Leitura Agregada
- **`FALHOU`**: `>= 2` condições satisfeitas entre `F1`, `F2` e `F3` (com janela fechada).
- **`ATRASOU`**: `F4` isolada, `F5` isolada ou `F3` isolada.
- **`INCOMPLETO`**: qualquer condição com `cobertura_ok = 0` **nunca** é avaliada como satisfeita nem como não satisfeita; permanece `INCOMPLETO`.

---

## 4. Universo Congelado, Controles e Exclusões

Configuração canônica em [`config/universo.yaml`](config/universo.yaml):
- **Total no MVP 1:** **12 cestas e 40 ativos** — **8 cestas `CENTRAL`** (`COMPUTE_FOUNDRY`, `MEMORIA_PACKAGING`, `REDES_OPTICA`, `ENERGIA_ELETRICA`, `HYPERSCALERS`, `SW_INCUMBENTES`, `SW_USAGE_BASED`, `CIBERSEGURANCA`) + **1 satélite** (`ROBOTICA`) + **2 controles** (`CTRL_SP500_EW` via `RSP` e `CTRL_SEMIS_EX_CESTA` com `TXN`, `ADI`, `QCOM`, `INTC`, `MCHP`, `ON`, `NXPI`) + **1 Estendida** (`ESTENDIDA_CREDITO`: `ORCL`, `CRWV`, `entra_no_score = 0`).
- **Energia e Infraestrutura Elétrica:** `VRT`, `ETN`, `GEV`, `VST` (`VST` escolhida como padrão por tensão de preço spot).
- **Robótica (satélite):** `ROK` (cobertura EDGAR) + `ABB` e `FANUY` apenas em Camada A (preço), com `gap_max_dias_uteis = 3` nos ADRs OTC e validação do símbolo de preço da `ABB` (`ticker_fonte_preco`) no primeiro load.
- **Biotech (`P6.3`):** adiada para depois do MVP 2 (sem cesta, sem tabela e sem KPI no MVP 1).
- **Método das cestas:** `EW_DIARIO_V1` (média dos retornos diários simples, rebalanceamento diário).
- **Camada A (preço):** contexto descritivo apenas; nunca alimenta o estado de nenhum pilar.
- **Exposição mista registrada:** `AVGO`, `MSFT`, `GOOGL`, `AMZN`, `ETN`, `VRT`.
- **Emissores estrangeiros (20-F/6-K IFRS):** `TSM` (`TWD`), `ASML` (`EUR`), `ASX` (`TWD`) — Camada A + receita mensal TSMC + 3 campos manuais.

---

## 5. Regras dos 5 Sinais Compostos (Referência MVP 2)

- **Requisitos globais:** todos os 5 sinais compostos exigem `>= 2` famílias de evidência convergentes, persistência de **2 observações** e `cobertura_ok = 1`.
- **Sinal 1 (Exaustão de CAPEX):** exige histórico `>= L + 6` (ou seja, **11 trimestres** para `L = 5`).
- **Sinal 4 (Rotação de captura de valor):** `Share_jusante` usa **Lucro Bruto GAAP (`GrossProfit_TTM`)** — nunca `OpIncome_TTM` — excluindo hyperscalers. `CANDIDATO_*` + 1 família fundamental = `ALERTA`; `CANDIDATO_*` + 2 famílias fundamentais = `DISPARADO`.
- **Sinal 5 (Desacoplamento tecnológico):** Variantes `E` e `S` em janela rolante de 1 trimestre vs. 4 trimestres de referência, estado máximo `ALERTA`, exibindo sempre `n` e intervalo de confiança.
- **`FCF Margin`:** métrica derivada **apenas de exibição** (`(CFO/Receita) * (1 - CAPEX/CFO)`); nunca entra nos sinais compostos para evitar dupla contagem com `CAPEX/CFO`.

---

## 6. Parâmetros `PENDENTE_CALIBRACAO` e Referências Fixadas

| Parâmetro | Estado atual | Observação |
|---|---|---|
| `S_ref` de `P1.2` (benchmark fixo de capacidade constante) | `PENDENTE_CALIBRACAO` | Fixar benchmark e pontuação de referência neste log antes de ativar `P1.2` em produção no MVP 2. |
| Tolerância de cruzamento `yfinance` vs. `Stooq` | `PENDENTE_CALIBRACAO` | Calibrar após o primeiro backfill completo de Camada A. |
| Série FRED/BLS de `P2.3(i)` (PPI transformadores) | `A_CONFIRMAR` | Candidata primária `PCU3353113353111` (alternativas `PCU335311335311`, `WPU1174`). |
| Percentis históricos e z-scores robustos (mediana/MAD) | `PENDENTE_CALIBRACAO` | Bloqueados para sinalização até `N >= 12` observações válidas. |

---

## 7. Histórico de Revisões (Append-Only)

| Data | Versão | Tag Git | Resumo |
|---|---|---|---|
| `2026-12-18` | `v1.1` | `thesis-v1` (alvo) | Congelamento inicial da tese, universo (9+2+1), FX explícito, condições `F1`–`F5` e regras dos 5 sinais compostos (Etapa 1A + Etapa 1B). |
| `2026-12-20` | `v1.1.1` | pós-`thesis-v1` (auditoria F-06) | Formalização de `S_ref` de `P1.2` = `GPQA Diamond >= 56.0% (Epoch AI)` em `config/limiares.yaml` (fórmula blended 3:1 `0.75 * p_in + 0.25 * p_out` em US$/1M tokens), manutenção das travas de obsolescência `p1_1_max_staleness_dias = 365` e `p1_2_max_staleness_dias = 365`, e extensão da série `P1.2` em `manual_inputs.yaml` para 2025–2026 com fronteira oficial verificada (`gpt-5-nano-2025-08-07` em `2025-08-07` a US$ 0,1375/1M e `qwen3.7-flash` em `2026-07-27` a US$ 0,0550/1M via Epoch AI `gpqa_diamond.csv` + preços oficiais de API). |
| `2026-12-20` | `v1.1.2` | pós-`thesis-v1` (governança §6.4) | Registro formal das 3 limitações estruturais da auditoria (§6.4): **(i) viés de seleção ex-post e exposição conglomerada mista** no universo fixo de 40 ativos (vencedores conhecidos do ciclo 2023–2026 e emissores multi-segmento como `AVGO`, `MSFT`, `GOOGL`, `AMZN`, `ETN`, `VRT` diluem a pureza da exposição a IA); **(ii) baixo poder estatístico prospectivo de `E1–E5`** na janela até o fim de 2027 (número esperado pequeno de transições confirmadas não-sobrepostas com histerese 5/2/5 e horizontes de 21/63 pregões, mantendo intervalos de Wilson amplos e alta chance de `AMOSTRA_INSUFICIENTE`/`EM_ACUMULO`); e **(iii) opacidade de financiamento circular e SPVs** enquanto `flags_circularidade` permanecer vazia em `manual_inputs.yaml`, limitando a visibilidade de compromissos fora de balanço, *vendor financing* e estruturas de arrendamento/SPVs até curadoria documental contínua. |
