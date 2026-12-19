Etapa 1A: Auditoria, KPIs e falseabilidade
1. Cinco falhas e pontos cegos

1. Universo ex-post, sem grupo de controle (Severidade: Alta | Impacta: MVP 1)

As cestas reúnem os vencedores já conhecidos do ciclo 2023–26. Em equal-weight base 100, elas tendem a superar SPX e NDX por construção, então a Camada A confirma a tese sem testá-la.
Há também tickers de exposição mista: AVGO (silício custom + VMware), MSFT/GOOGL/AMZN (nuvem + consumo) e ETN/VRT (elétrico não-IA).
Correção:
Congelar o universo com data_inclusao e racional escrito.
Adicionar 2 cestas-controle: S&P 500 equal-weight e semicondutores amplos excluindo a cesta.
Calcular força relativa contra o controle, não só contra SPX/NDX.
A Camada A (preço) não alimenta o estado de nenhum pilar. Ela é só contexto.

2. Ingestão EDGAR mais frágil do que o contrato assume (Severidade: Alta | Impacta: MVP 1 e MVP 2)

O fluxo de caixa do 10-Q é acumulado no ano (YTD). O 4º trimestre não existe como dado reportado e precisa ser derivado (FY − 9M).
TSM, ASML e ASX são emissores estrangeiros: 20-F/6-K, IFRS, sem XBRL trimestral confiável. ASML reporta em EUR, não só NTD.
ABB deixou a NYSE (ADR em OTC; confirmar) e FANUY é OTC. A liquidez baixa pode violar o critério de "gaps ≤ 1 dia útil".
As tags XBRL de CAPEX variam entre emissores (PaymentsToAcquirePropertyPlantAndEquipment, PaymentsToAcquireProductiveAssets, extensões próprias).
Correção:
Usar a API frames do EDGAR (CY####Qn) para calendarizar.
Marcar o Q4 derivado com derivado=true (Classe B).
Mapear as tags por emissor em uma tabela de configuração.
Tratar TSM, ASML e ASX como Camada A (preço) mais receita mensal da TSMC e entrada manual de 3 campos.
Regra de FX: média do período para fluxos, fim de período para saldos. Fontes FRED: DEXTAUS, DEXUSEU.

3. CAPEX, depreciação e receita de nuvem não são comparáveis entre hyperscalers (Severidade: Alta | Impacta: MVP 1 e MVP 2)

O CAPEX de caixa exclui arrendamentos financeiros e data centers sob leasing.
Os hyperscalers alteraram a vida útil de servidores em momentos diferentes, o que distorce Depreciação/Receita ao longo do tempo.
META não tem receita de nuvem, então a eficiência de CAPEX defasado é indefinida para ela.
MSFT não divulga receita de Azure em US$ de forma trimestral consistente (usar Microsoft Cloud/Intelligent Cloud como proxy). GOOGL Cloud inclui Workspace. Só AWS é razoavelmente limpa.
Correção:
CAPEX_total = caixa + adições por arrendamento financeiro, em campos separados (Classe A).
Registrar vida_util_servidor_vigente e marcar quebras de série.
META = N/A explícito em P4.3.
MSFT e GOOGL marcados como proxy (Classe C).

4. Faltam o canal de financiamento e a demanda contratada (Severidade: Alta | Impacta: MVP 2)

A tese pergunta "quem captura retorno sobre capital", mas o desenho omite:
os compradores marginais fora dos Big4 (Oracle, CoreWeave/neoclouds, compromissos da OpenAI);
o financiamento circular (fornecedor investindo ou financiando o próprio cliente) e a dívida via SPV;
RPO/backlog, a medida primária mais honesta de demanda futura contratada.
CAPEX/CFO não mostra se o gap é coberto por dívida.
Correção:
Adicionar um KPI de RPO/backlog.
Adicionar emissão líquida de dívida / CAPEX (EDGAR, fluxo de financiamento).
Criar a cesta "Estendida/Crédito" (ORCL, CRWV) fora do score central.
Criar o campo manual flag_circularidade (Classe A, extraído de 10-K/8-K).

5. Poder estatístico e disciplina de falseamento (Severidade: Média | Impacta: MVP 1 e MVP 2)

8 trimestres e 12 meses cobrem um único regime. Varrer lag de 3 a 5 sobre 8 trimestres deixa 3 a 5 observações pareadas, o que é ruído.
Nada impede mover o gol depois de ver os dados.
Os preços ajustados do yfinance são reescritos retroativamente (dividendos e splits), o que quebra o append-only. Além disso, ele é um scraper não oficial e pode quebrar.
Correção:
Backfill de ≥ 20 trimestres via EDGAR (desde 2021Q1), apenas para percentis descritivos, sem virar baseline fixo.
Com N < 12, exibir só nível e tendência, com PENDENTE_CALIBRACAO.
Manter um thesis_log.md versionado em git, com as condições de falseamento commitadas antes do MVP 2.
Gravar close bruto e fator_ajuste em colunas separadas.
Usar Stooq como verificação cruzada, com tolerância PENDENTE_CALIBRACAO.
2. KPIs âncora (2 a 3 por pilar)

TTM = soma dos 4 trimestres calendário mais recentes. Isso remove a sazonalidade sem precisar de ΔCAPEX.

ID	Métrica	Fórmula exata	Fonte	Cadência	Classe	Calibração
P1.1	Horizonte de tarefa autônoma	H(t) = maior horizonte (sucesso 50%) entre modelos lançados até t; duplicação = ln2 / β, com β = inclinação OLS de ln H sobre a data em janela móvel	METR (ou Epoch Benchmarking Hub)	Evento/mensal	C	PENDENTE_CALIBRACAO (comparar β contra a janela anterior)
P1.2	Preço de inferência a capacidade constante	P = (3·p_in + p_out)/4 por 1M tokens do modelo mais barato com score ≥ S_ref em benchmark fixo; variação % a/a	Páginas de preço + leaderboard independente	Mensal	C	S_ref fixado e versionado no thesis log; limiar PENDENTE_CALIBRACAO
P1.3	Custo por tarefa concluída	Σᵢ(tok_in·p_in + tok_out·p_out + c_tool) / N_tarefas_resolvidas, em benchmark agêntico fixo; N/A se o leaderboard não reportar custo/tokens	Leaderboards agênticos (semimanual)	Trimestral	C	PENDENTE_CALIBRACAO (série curta; N/A frequente)
P2.1	Intensidade de CAPEX agregada (Big4)	CAPEX_total_TTM / Receita_TTM e variação YoY; CAPEX_total = PPE de caixa + arrend. financeiro	EDGAR (frames)	Trimestral	A (componentes) / B (razão)	Percentil em janela móvel + dispersão entre pares; PENDENTE_CALIBRACAO até N ≥ 12
P2.2	Demanda de foundry avançado	Rec_TSMC_USD(m) = NTD(m) × FX_médio(m); YoY e média móvel de 3 meses	TSMC IR (receita mensal) + FRED DEXTAUS	Mensal	B	PENDENTE_CALIBRACAO
P2.3	Gargalo elétrico	(i) YoY do PPI de transformadores de potência/distribuição; (ii) preço de capacidade do leilão PJM (US$/MW-dia)	FRED/BLS (código a confirmar) + PJM	Mensal / por leilão	A (dado), interpretação proxy	(i) janela móvel; (ii) série histórica de leilões; PENDENTE_CALIBRACAO
P3.1	Demanda contratada de nuvem	RPO/backlog divulgado (MSFT, AMZN/AWS, GOOGL Cloud; ORCL se aprovado); YoY e RPO / Rec_nuvem_TTM	10-Q/releases (parte fora do XBRL, entrada manual)	Trimestral	A / B	PENDENTE_CALIBRACAO
P3.2	Consumo usage-based	mediana(SNOW, DDOG, MDB, NET) de g_YoY(t); aceleração a(t) = g(t) − g(t−1) em p.p.	EDGAR	Trimestral	B	Percentil na própria série; PENDENTE_CALIBRACAO
P3.3	ARR de players privados	ARR declarado (OpenAI/Anthropic/Cursor) com fonte e data; crescimento anualizado entre declarações	Declarações públicas	Evento	C	Sem calibração; apenas tendência
P4.1	CAPEX / CFO	Σ4tri CAPEX_total / Σ4tri CFO, por emissor e agregado	EDGAR	Trimestral	B	z robusto (mediana/MAD) entre os 4 pares + janela móvel; PENDENTE_CALIBRACAO. Valor > 1 tem leitura aritmética: gasto supera geração de caixa
P4.2	Eficiência de CAPEX defasado	E_L(t) = [Rec_nuvem_TTM(t) − Rec_nuvem_TTM(t−4)] / CAPEX_TTM(t−L), L ∈ {3,4,5}, padrão 4; META = N/A	EDGAR/releases	Trimestral	B (AMZN); C (MSFT/GOOGL proxy)	Sweep de L só descritivo até N ≥ 12; PENDENTE_CALIBRACAO
P4.3	Depreciação / Receita	D&A_TTM / Receita_TTM, com anotação de mudança de vida útil	EDGAR	Trimestral	B	PENDENTE_CALIBRACAO; quebras de vida útil marcadas
P5.1	Crescimento de RPO em cibersegurança	RPO(t)/RPO(t−4) − 1 por emissor (CRWD, PANW)	EDGAR (RevenueRemainingPerformanceObligation)	Trimestral	A / B	PENDENTE_CALIBRACAO
P5.2	Crescimento de ARR de plataforma	ARR(t)/ARR(t−4) − 1 (CRWD ARR, PANW NGS ARR)	Releases (entrada manual)	Trimestral	A	PENDENTE_CALIBRACAO
P5.3	Identidade não-humana / auditoria de agentes	Sem KPI objetivo gratuito. Tratar só como Camada C, sem pontuar	n/a	Evento	D	Não entra em semáforo
P6.1	Instalações anuais de robôs	Instalações(ano) / Instalações(ano−1) − 1	IFR World Robotics (resumo público)	Anual	A	PENDENTE_CALIBRACAO (MVP 1 usa só preço)
P6.2	Força relativa da cesta de robótica	RS(t) = Base100_cesta / Base100_NDX	yfinance/Stooq	Diária	B	Descritivo, sem semáforo
P6.3	Biotech AI-native	Contagem de programas em Fase 2+ de empresas AI-native (lista curada)	Releases / ClinicalTrials.gov	Semestral	C	PENDENTE_CALIBRACAO; sugiro adiar para depois do MVP 2

Observações:

FCF Margin = (CFO/Receita) · (1 − CAPEX/CFO). Ela é algebricamente ligada ao CAPEX/CFO, então fica como métrica derivada de exibição para não contar o mesmo sinal duas vezes nos sinais compostos.
Biotech (P6) não tem nenhum ticker no seu universo. Não há cesta para ela no MVP 1.
3. Critérios de falseabilidade da tese

Tese T: até 2027, a aceleração econômica de IA se sustenta porque o capital implantado é recuperado por receita contratada e consumo real, sem depender de financiamento externo crescente.

Todas as condições são baseadas em sinal ou direção, sem cortes numéricos inventados. As janelas de "N trimestres consecutivos" são propostas minhas para você aprovar.

F1. Retorno sobre capital em deterioração. E₄ (P4.2) cai por 4 trimestres consecutivos em ≥ 2 dos 3 emissores com receita de nuvem, enquanto o CAPEX_TTM YoY segue positivo. O capital cresce e a receita incremental por dólar encolhe.
F2. Demanda contratada não sustenta a oferta. O YoY do RPO/backlog de nuvem desacelera por 3 trimestres consecutivos em ≥ 3 das fontes disponíveis, enquanto o CAPEX_TTM agregado dos Big4 não cai.
F3. Dependência de financiamento externo. CAPEX/CFO TTM > 1 em ≥ 2 dos 4 hyperscalers por 4 trimestres consecutivos, com emissão líquida de dívida do conjunto positiva e crescente.
F4. Agentes não chegaram à produção. A aceleração a(t) (P3.2) é negativa por 4 trimestres consecutivos e o crescimento anualizado do ARR privado (P3.3, Classe C) cai entre declarações sucessivas.
F5. Gargalo virou ciclo de estoque. A receita mensal da TSMC em USD tem YoY negativo por 3 meses consecutivos e os dias de estoque têm YoY crescente em ≥ 3 dos 4 emissores de compute/memória (NVDA, AMD, MU, AVGO) por 2 trimestres.

Regra de leitura proposta:

Tese falhou: ≥ 2 condições entre F1, F2 e F3 com a janela fechada.
Tese atrasou: F4 ou F5 isoladas, ou F3 isolada.
Cobertura: condição com cobertura_ok=false nunca é avaliada como satisfeita nem como não satisfeita. Ela fica Incompleto.
Decisões que preciso de você antes da Etapa 1B
VST ou CEG: recomendo VST como padrão, pela tensão de preço spot. CEG teria a vantagem de PPAs com hyperscalers observáveis e contratados.
Robótica: recomendo ROK (cobertura EDGAR) mais ABB/FANUY apenas em preço. Isso exige aceitar gaps maiores nos ADRs OTC ou relaxar o critério de 1 dia útil só para essa cesta.
Cesta Estendida/Crédito (ORCL, CRWV) fora do score central: aprovar ou não.
Biotech: adiar para depois do MVP 2.
Regra de leitura (falhou/atrasou) e as janelas de F1 a F5.

Paro aqui e aguardo sua aprovação para a Etapa 1B.

---

## Etapa 1B e Contrato Fechado (v1.1)

### 1. Decisões fechadas e ajustes obrigatórios
- **Motor de base de dados:** SQLite local (sem DuckDB).
- **Energia:** `VST` como padrão na cesta de Energia e Infraestrutura Elétrica (`VRT`, `ETN`, `GEV`, `VST`).
- **Robótica (satélite):** `ROK` (cobertura EDGAR) + `ABB` e `FANUY` apenas em Camada A (preço), com `gap_max_dias_uteis = 3` apenas nos ADRs OTC. Validar o símbolo de preço da ABB no primeiro load (`ticker_fonte_preco`).
- **Cesta Estendida / Crédito:** `ORCL`, `CRWV` (`grupo = 'ESTENDIDA'`, `entra_no_score = 0`).
- **Biotech (P6.3):** adiada para depois do MVP 2 (sem tabela nem KPI no MVP 1).
- **Método das cestas:** `EW_DIARIO_V1` (média dos retornos diários simples, rebalanceamento diário).
- **Controles (Camada A):** `RSP` (S&P 500 equal-weight) e cesta fixa `SEMIS_EX_CESTA` (`TXN`, `ADI`, `QCOM`, `INTC`, `MCHP`, `ON`, `NXPI`). Total no MVP 1: 9 cestas + 2 controles + 1 Estendida.
- **FX (operação explícita em `cfg_fx`):**
  - `TWD` via FRED `DEXTAUS` (`MOEDA_LOCAL_POR_USD`) -> `DIVIDIR` (`USD = NTD / DEXTAUS`).
  - `EUR` via FRED `DEXUSEU` (`USD_POR_MOEDA_LOCAL`) -> `MULTIPLICAR` (`USD = EUR * DEXUSEU`).
  - Fluxos usam média do período; saldos usam fim de período.
- **F1–F5 consolidadas (v1.1):**
  - `F1`: `P4.2 (E_L)` cai em >=2 de 3 (`AMZN`, `MSFT`, `GOOGL`; `META = N/A` apenas em P4.2) enquanto `CAPEX_TTM YoY > 0` por **3 trimestres consecutivos** (estado `ALERTA` aos 2).
  - `F2`: YoY do RPO de nuvem desacelera em **>=3 de 4** (`MSFT`, `AMZN`, `GOOGL`, `ORCL` conta apenas em F2) e `CAPEX_TTM` agregado Big4 não cai por **3 trimestres**.
  - `F3`: `P4.1 (CAPEX/CFO TTM) > 1` em >=2 de 4 hyperscalers e `P4.4` (emissão líquida de dívida / CAPEX) agregado > 0 e não menor que no trimestre anterior por **3 trimestres consecutivos** (`ALERTA` aos 2).
  - `F4`: `P3.2 a(t) < 0` e desaceleração do YoY de cRPO/RPO de `NOW` e `CRM` (ambos, `P3.4`) por >=2 trimestres dentro de janela de 4 trimestres. `P3.3` (ARR privado) é apenas contexto e nunca trava F4.
  - `F5`: receita mensal TSMC em USD (`NTD / DEXTAUS`) com YoY < 0 por 3 meses consecutivos e `P2.4 (DIO_TTM)` com YoY crescente em >=3 de 4 (`NVDA`, `AMD`, `MU`, `AVGO`) por 2 trimestres.
  - **Leitura agregada:** `Falhou` = >=2 entre F1, F2, F3 satisfeitas; `Atrasou` = F4, F5 ou F3 isoladas. Backfill anterior à tag git `thesis-v1` marcado com `in_sample = 1`.
- **Regras dos 5 sinais compostos (para referência no `thesis_log.md` e preparação do MVP 2):**
  - Exigem >=2 famílias de evidência convergentes, persistência de 2 observações e `cobertura_ok = 1`.
  - **Sinal 1 (Exaustão de CAPEX):** exige histórico >= `L + 6` (11 trimestres para `L = 5`).
  - **Sinal 4 (Rotação de captura de valor):** `Share_jusante` usa **Lucro Bruto GAAP (`GrossProfit_TTM`)** (não `OpIncome_TTM`), excluindo hyperscalers; `CANDIDATO_*` + 1 família fundamental = `ALERTA`; `CANDIDATO_*` + 2 famílias fundamentais = `DISPARADO`.
  - **Sinal 5 (Desacoplamento tecnológico):** Variantes `E` e `S` em janela rolante de 1 trimestre vs. 4 trimestres de referência, estado máximo `ALERTA`, exibindo sempre `n` e intervalo de confiança.
  - `FCF Margin` é apenas de exibição (nunca entra nos sinais para evitar dupla contagem com `CAPEX/CFO`).

### 2. Arquitetura de diretórios
```text
ai-terminal/
├─ SPEC.md
├─ thesis_log.md
├─ manual_inputs.yaml
├─ pyproject.toml
├─ requirements.txt
├─ config/
│  ├─ universo.yaml
│  ├─ xbrl_tags.yaml
│  ├─ fx.yaml
│  └─ limiares.yaml
├─ db/
│  └─ migrations/
│     └─ 001_core.sql
├─ cache/
├─ src/terminal/
│  ├─ __init__.py
│  └─ db.py
└─ tests/
```
