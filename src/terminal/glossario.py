"""Glossário estruturado e orientado a causalidade para o AI Terminal (MVP 1 + MVP 2).

Disciplina:
- 100% Python puro (sem chamadas externas, sem LLM e sem dependência de YAML em runtime).
- Espelha estritamente o contrato v1.1 congelado em ``config/universo.yaml``,
  ``config/limiares.yaml`` e ``thesis_log.md``.
"""

from __future__ import annotations

import unicodedata
from typing import Any

# =============================================================================
# 1. GUIA DAS 12 CESTAS E 2 CONTROLES
# =============================================================================

NOTAS_ARQUITETURA_UNIVERSO: tuple[dict[str, str], ...] = (
    {
        "titulo": "Por que existem 2 controles (RSP e CTRL_SEMIS_EX_CESTA)",
        "resumo": (
            "As 8 cestas centrais concentram vencedores conhecidos do ciclo 2023–26; contra SPX/NDX "
            "cap-weighted elas tendem a vencer por viés ex-post. `CTRL_SP500_EW` (`RSP`) isola beta "
            "amplo equal-weight, enquanto `CTRL_SEMIS_EX_CESTA` (`TXN`, `ADI`, `QCOM`, `INTC`, `MCHP`, "
            "`ON`, `NXPI`) separa o ciclo geral de semicondutores legados do gargalo específico de IA."
        ),
    },
    {
        "titulo": "Por que ESTENDIDA_CREDITO e ROBOTICA ficam fora do score central",
        "resumo": (
            "`ESTENDIDA_CREDITO` (`ORCL`, `CRWV`) mede compradores marginais e o canal de financiamento/crédito "
            "(dívida garantida por GPUs, circularidade e histórico pós-IPO curto em `CRWV`), entrando apenas "
            "como termômetro lateral (com `ORCL` contabilizada explicitamente em `F2`). `ROBOTICA` (`ROK`, "
            "`ABB`/`ABBNY`, `FANUY`) é satélite de automação física com ciclo industrial próprio e ADRs OTC "
            "de menor liquidez (`gap_max_dias_uteis = 3`), sem contaminar o núcleo de infraestrutura e software."
        ),
    },
    {
        "titulo": "Regra R4 — Limite de interpretação da Camada A (preço)",
        "resumo": (
            "Todas as séries diárias de cestas e spreads pertencem à Camada A: servem exclusivamente como "
            "contexto descritivo de precificação e nunca alimentam o estado de nenhum pilar ou condição "
            "de falseabilidade. Monetização e sustentabilidade só são confirmadas na Camada B (EDGAR/manuais)."
        ),
    },
)

GUIA_CESTAS: tuple[dict[str, Any], ...] = (
    {
        "codigo": "COMPUTE_FOUNDRY",
        "nome": "Compute, Foundry e Litografia",
        "grupo": "CENTRAL",
        "pilar": "P2",
        "cadeia_valor": "MONTANTE",
        "entra_no_score": True,
        "tickers": ("NVDA", "AMD", "TSM", "ASML"),
        "papel_economico": (
            "Elo mais a montante da infraestrutura de IA: aceleradores de treino/inferência, foundry de "
            "nós avançados (CoWoS) e monopólio EUV. Captura a primeira onda de conversão do CAPEX."
        ),
        "observacao_causal": (
            "`NVDA` e `AMD` alimentam `F5` (`P2.4 DIO_TTM`); `TSM` (IFRS/TWD) entra via receita mensal "
            "em USD (`P2.2`) e 3 campos manuais; `ASML` (IFRS/EUR) via 3 campos manuais + FRED `DEXUSEU`."
        ),
    },
    {
        "codigo": "MEMORIA_PACKAGING",
        "nome": "Memória HBM e Empacotamento Avançado (OSAT)",
        "grupo": "CENTRAL",
        "pilar": "P2",
        "cadeia_valor": "MONTANTE",
        "entra_no_score": True,
        "tickers": ("MU", "ASX", "AMKR"),
        "papel_economico": (
            "Gargalo físico de largura de banda de memória (HBM/DRAM de data center) e empacotamento "
            "avançado 2.5D/3D (OSAT), altamente cíclico e sensível a excesso ou escassez de oferta."
        ),
        "observacao_causal": (
            "`MU` compõe `F5` (`P2.4 DIO_TTM`). Liderança isolada aqui indica gargalo físico de curto "
            "prazo; aumento de estoques (`DIO`) testa se a escassez virou ciclo de excesso de oferta."
        ),
    },
    {
        "codigo": "REDES_OPTICA",
        "nome": "Redes, Silício Customizado e Óptica",
        "grupo": "CENTRAL",
        "pilar": "P2",
        "cadeia_valor": "MONTANTE",
        "entra_no_score": True,
        "tickers": ("AVGO", "MRVL", "COHR", "LITE"),
        "papel_economico": (
            "Interconexão de clusters de IA (ASICs customizados, switching Ethernet, DSPs PAM4 e "
            "transceptores ópticos 800G/1.6T) necessária para escalar densidade de GPUs/XPUs."
        ),
        "observacao_causal": (
            "`AVGO` compõe `F5` (`P2.4 DIO_TTM`) e tem exposição mista registrada (VMware); `COHR` "
            "também combina óptica de data center com lasers industriais."
        ),
    },
    {
        "codigo": "ENERGIA_ELETRICA",
        "nome": "Energia e Infraestrutura Elétrica",
        "grupo": "CENTRAL",
        "pilar": "P2",
        "cadeia_valor": "MONTANTE",
        "entra_no_score": True,
        "tickers": ("VRT", "ETN", "GEV", "VST"),
        "papel_economico": (
            "Restrição física de potência, refrigeração líquida, switchgear, turbinas e geração elétrica "
            "para data centers. `VST` foi escolhida como padrão pela sensibilidade ao preço spot."
        ),
        "observacao_causal": (
            "`ETN` e `VRT` possuem exposição mista industrial/data center tradicional; `GEV` tem "
            "histórico EDGAR mais curto por spin-off (abril/2024). Confirmar na Camada B via `P2.3` (PPI/PJM)."
        ),
    },
    {
        "codigo": "HYPERSCALERS",
        "nome": "Hyperscalers (Big4)",
        "grupo": "CENTRAL",
        "pilar": "P2/P3/P4",
        "cadeia_valor": "HYPERSCALER",
        "entra_no_score": True,
        "tickers": ("MSFT", "AMZN", "GOOGL", "META"),
        "papel_economico": (
            "Elo central alocador de CAPEX e distribuidor de computação em nuvem. É onde a tese é "
            "testada: o capital implantado precisa retornar via receita contratada e fluxo de caixa."
        ),
        "observacao_causal": (
            "Excluídos do `Share_jusante` do Sinal 4 para não confundir montante com jusante. "
            "`META = N/A` em `P4.2` (sem nuvem pública); `MSFT` e `GOOGL` são proxies Classe C em nuvem."
        ),
    },
    {
        "codigo": "SW_INCUMBENTES",
        "nome": "Software Incumbente Corporativo",
        "grupo": "CENTRAL",
        "pilar": "P3",
        "cadeia_valor": "JUSANTE",
        "entra_no_score": True,
        "tickers": ("NOW", "CRM"),
        "papel_economico": (
            "Sistemas de registro corporativos com contratos plurianuais (`cRPO`/`RPO` auditáveis). "
            "Testam se agentes de IA expandem receita contratada ou pressionam o modelo por assento."
        ),
        "observacao_causal": (
            "Compõem `P3.4` e a condição `F4`: desaceleração simultânea de `NOW` e `CRM` junto com "
            "perda de tração em `SW_USAGE_BASED` sinaliza atraso na chegada de agentes à produção."
        ),
    },
    {
        "codigo": "SW_USAGE_BASED",
        "nome": "Software e Dados Usage-Based",
        "grupo": "CENTRAL",
        "pilar": "P3",
        "cadeia_valor": "JUSANTE",
        "entra_no_score": True,
        "tickers": ("SNOW", "DDOG", "MDB", "NET"),
        "papel_economico": (
            "Plataformas de dados, observabilidade e edge cobradas por consumo elástico. Capturam mais "
            "rápido o aumento efetivo de workloads de IA rodando em produção empresarial."
        ),
        "observacao_causal": (
            "Mediana YoY e aceleração `a(t)` alimentam `P3.2` e `F4`. Spreads de preço contra "
            "`COMPUTE_FOUNDRY` e `SW_INCUMBENTES` são apenas contexto Camada A (Regra R4)."
        ),
    },
    {
        "codigo": "CIBERSEGURANCA",
        "nome": "Cibersegurança de Plataforma",
        "grupo": "CENTRAL",
        "pilar": "P5",
        "cadeia_valor": "JUSANTE",
        "entra_no_score": True,
        "tickers": ("CRWD", "PANW"),
        "papel_economico": (
            "Beneficiários estruturais da expansão da superfície de ataque gerada por workloads em "
            "nuvem, identidades não-humanas e agentes autônomos."
        ),
        "observacao_causal": (
            "Validada na Camada B por `P5.1` (RPO EDGAR) e `P5.2` (ARR/NGS ARR de releases). "
            "`P5.3` (identidade não-humana) permanece Classe D qualitativa, fora de semáforo."
        ),
    },
    {
        "codigo": "ROBOTICA",
        "nome": "Robótica Industrial (Satélite)",
        "grupo": "SATELITE",
        "pilar": "P6",
        "cadeia_valor": "SATELITE",
        "entra_no_score": False,
        "tickers": ("ROK", "ABB", "FANUY"),
        "papel_economico": (
            "Exposição satélite à extensão física da IA na automação industrial. Fica fora do score "
            "central por depender de ciclo de manufatura tradicional e horizonte de maturação mais longo."
        ),
        "observacao_causal": (
            "`ROK` tem cobertura EDGAR; `ABB` (`ABBNY`) e `FANUY` são ADRs OTC apenas em Camada A "
            "com tolerância relaxada `gap_max_dias_uteis = 3`. `P6.1` (IFR) é anual."
        ),
    },
    {
        "codigo": "CTRL_SP500_EW",
        "nome": "Controle: S&P 500 Equal-Weight",
        "grupo": "CONTROLE",
        "pilar": "CONTROLE",
        "cadeia_valor": "CONTROLE",
        "entra_no_score": False,
        "tickers": ("RSP",),
        "papel_economico": (
            "Controle de mercado amplo equal-weight (`RSP`). Remove o peso concentrado das megacaps "
            "do S&P 500 e serve de régua neutra para isolar beta de mercado das cestas de IA."
        ),
        "observacao_causal": (
            "Fora do score central (`entra_no_score = 0`). Retorno positivo absoluto sem excesso "
            "sobre `RSP` indica movimento de mercado amplo, não tese específica de IA."
        ),
    },
    {
        "codigo": "CTRL_SEMIS_EX_CESTA",
        "nome": "Controle: Semicondutores Amplos (ex-Cesta IA)",
        "grupo": "CONTROLE",
        "pilar": "CONTROLE",
        "cadeia_valor": "CONTROLE",
        "entra_no_score": False,
        "tickers": ("TXN", "ADI", "QCOM", "INTC", "MCHP", "ON", "NXPI"),
        "papel_economico": (
            "Controle de semicondutores tradicionais (analógico, industrial, automotivo, PC/mobile) "
            "excluindo os nomes das cestas centrais de IA."
        ),
        "observacao_causal": (
            "Fora do score central (`entra_no_score = 0`). Permite distinguir se uma alta em "
            "`COMPUTE_FOUNDRY` ou `MEMORIA_PACKAGING` é específica de IA ou ciclo geral de chips."
        ),
    },
    {
        "codigo": "ESTENDIDA_CREDITO",
        "nome": "Estendida / Crédito e Neoclouds",
        "grupo": "ESTENDIDA",
        "pilar": "ESTENDIDA",
        "cadeia_valor": "ESTENDIDA",
        "entra_no_score": False,
        "tickers": ("ORCL", "CRWV"),
        "papel_economico": (
            "Compradores marginais de infraestrutura e canal de crédito/financiamento externo "
            "(neoclouds e expansão financiada por dívida). Funciona como canário de estresse financeiro."
        ),
        "observacao_causal": (
            "Fora do score central (`entra_no_score = 0`) devido ao histórico pós-IPO curto de `CRWV` "
            "e perfil de alavancagem/circularidade; `ORCL` conta explicitamente na condição `F2` (RPO)."
        ),
    },
)

CESTAS_POR_CODIGO: dict[str, dict[str, Any]] = {
    item["codigo"]: item for item in GUIA_CESTAS
}

# =============================================================================
# 2. DICIONÁRIO DE MÉTRICAS E CONTABILIDADE
# =============================================================================

METRICAS_GLOSSARIO: tuple[dict[str, Any], ...] = (
    {
        "id": "EW_DIARIO_V1",
        "termo": "EW_DIARIO_V1 (Cesta Equal-Weight Diária)",
        "subcategoria": "Camada A · Preço",
        "definicao": (
            "Média aritmética simples dos retornos diários dos ativos válidos da cesta no pregão, "
            "encadeada a partir de Base 100 (equivalente a rebalanceamento diário)."
        ),
        "causalidade_uso": (
            "Evita que um único vencedor de altíssima capitalização domine a cesta e permite entrada "
            "limpa de IPOs (ex.: `CRWV`) a partir do dia em que possuem retorno válido, sem reescrever o passado."
        ),
    },
    {
        "id": "FORCA_RELATIVA",
        "termo": "Força Relativa (1M / 3M / 12M) e Spreads",
        "subcategoria": "Camada A · Preço",
        "definicao": (
            "Excesso de retorno (`Ret_cesta − Ret_controle`, em p.p.) e razão relativa "
            "`(1 + Ret_cesta) / (1 + Ret_controle)` calculados em janelas calendário de 1M, 3M e 12M "
            "contra `CTRL_SP500_EW` (`RSP`) e `CTRL_SEMIS_EX_CESTA`, além de spreads entre elos."
        ),
        "causalidade_uso": (
            "Mede onde o mercado está precificando captura de valor na cadeia. Pela Regra R4, é "
            "estritamente contexto de precificação e nunca altera sozinho o estado de pilares ou `F1`–`F5`."
        ),
    },
    {
        "id": "TTM",
        "termo": "TTM (Trailing Twelve Months)",
        "subcategoria": "Camada B · Contabilidade",
        "definicao": (
            "Soma móvel dos 4 trimestres calendário consecutivos mais recentes (`t, t−1, t−2, t−3`). "
            "Só recebe `cobertura_ok = 1` quando os 4 trimestres da janela existem sem lacunas."
        ),
        "causalidade_uso": (
            "Remove sazonalidade (ex.: Q4 de varejo/nuvem) sem depender de `ΔCAPEX` trimestral ruidoso, "
            "permitindo comparar geração de caixa e investimento em base anualizada contínua."
        ),
    },
    {
        "id": "CALENDARIZACAO_FISCAL",
        "termo": "Calendarização Fiscal (ex.: MSFT junho → Q2)",
        "subcategoria": "Camada B · Contabilidade",
        "definicao": (
            "Mapeamento da data de encerramento fiscal de cada 10-Q/10-K para o trimestre calendário "
            "mais próximo com tolerância máxima de `desvio_dias <= 45` (ex.: FY Q4 da `MSFT` em "
            "30/junho vira `CY Q2`; encerramento em janeiro mapeia para o `Q4` calendário anterior)."
        ),
        "causalidade_uso": (
            "Garante que o consolidado `Big4` some exatamente a mesma janela temporal econômica entre "
            "emissores com calendários fiscais diferentes."
        ),
    },
    {
        "id": "YTD_E_Q4_DERIVADO",
        "termo": "Desacumulação YTD e Q4 Derivado (FY − 9M)",
        "subcategoria": "Camada B · Contabilidade",
        "definicao": (
            "Nos 10-Q da SEC, fluxos de caixa (`CFO`, `CAPEX`) são reportados acumulados no ano (`YTD`) "
            "e o 4º trimestre fiscal não existe isoladamente. O pipeline calcula `Q2 = 6M − Q1`, "
            "`Q3 = 9M − 6M` e `Q4 = FY − 9M` (fallback `FY − (Q1+Q2+Q3)`)."
        ),
        "causalidade_uso": (
            "Todo valor desacumulado ou derivado recebe explicitamente `derivado = 1` e `classe_dado = 'B'`, "
            "evitando misturar tags XBRL distintas dentro da mesma subtração."
        ),
    },
    {
        "id": "CAPEX_ARREND_FIN",
        "termo": "CAPEX_arrend_fin e CAPEX_total",
        "subcategoria": "Camada B · Contabilidade",
        "definicao": (
            "`CAPEX_total = CAPEX_caixa + CAPEX_arrend_fin`, somando aquisições de PPE em caixa com "
            "adições de ativos por arrendamento financeiro (*finance leases*) reportadas separadamente."
        ),
        "causalidade_uso": (
            "Sem arrendamento financeiro, o CAPEX real de data centers fica subestimado (sobretudo em "
            "`MSFT`). Quando ausente no XBRL (ex.: `GOOGL` 2020–2023), registra-se `0` com nota auditável (Classe B)."
        ),
    },
    {
        "id": "CAPEX_SOBRE_CFO",
        "termo": "CAPEX / CFO (P4.1) e o corte aritmético > 1.0x",
        "subcategoria": "Camada B · Contabilidade",
        "definicao": (
            "Razão `CAPEX_total_TTM / CFO_TTM` por hyperscaler e no agregado Big4. Não é um corte "
            "estatístico arbitrário: `> 1.0x` tem significado aritmético direto — o investimento total "
            "excede todo o caixa gerado pelas operações."
        ),
        "causalidade_uso": (
            "Acima de `1.0x`, o emissor passa a queimar reserva de caixa, vender ativos ou emitir "
            "dívida líquida. Persistência em `>= 2` de 4 Big4 com `P4.4` crescente aciona `F3`."
        ),
    },
    {
        "id": "DA_SOBRE_RECEITA",
        "termo": "D&A / Receita (P4.3) e vida útil de servidores",
        "subcategoria": "Camada B · Contabilidade",
        "definicao": (
            "Razão `DA_TTM / Revenue_TTM`. Mede a fração da receita absorvida por depreciação e "
            "amortização à medida que a onda de CAPEX entra em operação na DRE."
        ),
        "causalidade_uso": (
            "Sobe com atraso de vários trimestres após saltos de CAPEX. Mudanças na vida útil contábil "
            "de servidores (ex.: 4 → 5 ou 6 anos) achatam artificialmente a razão; por isso a base "
            "registra quebras em `vida_util_servidores` e sinaliza lacunas históricas de XBRL."
        ),
    },
    {
        "id": "FCF_MARGIN_EXIBICAO",
        "termo": "FCF Margin (somente exibição)",
        "subcategoria": "Camada B · Contabilidade",
        "definicao": (
            "`(CFO_TTM − CAPEX_total_TTM) / Revenue_TTM`, algebricamente idêntica a "
            "`(CFO / Receita) × (1 − CAPEX / CFO)`."
        ),
        "causalidade_uso": (
            "Marcada com `apenas_exibicao = 1` e proibida em sinais compostos: como depende diretamente "
            "de `CAPEX / CFO`, incluí-la causaria dupla contagem do mesmo sinal de pressão de caixa."
        ),
    },
    {
        "id": "CLOSE_BRUTO_FATOR_AJUSTE",
        "termo": "close_bruto vs. fator_ajuste (Append-Only)",
        "subcategoria": "Governança · Qualidade de Dados",
        "definicao": (
            "Preços são coletados com `auto_adjust = False`, armazenando `close_bruto` e "
            "`fator_ajuste = Adj Close / Close` em colunas separadas na tabela `precos_diarios` "
            "(protegida por triggers contra `UPDATE` e `DELETE`)."
        ),
        "causalidade_uso": (
            "Splits e dividendos futuros alteram séries ajustadas retroativamente. Separar o preço "
            "bruto do fator preserva auditoria append-only sem reescrever observações históricas."
        ),
    },
    {
        "id": "CLASSES_EVIDENCIA",
        "termo": "Classes de Evidência (A / B / C / D)",
        "subcategoria": "Governança · Qualidade de Dados",
        "definicao": (
            "**Classe A:** dado primário reportado diretamente em fonte oficial auditável (10-Q/10-K, "
            "`close_bruto`, `flag_circularidade`). **Classe B:** derivação determinística de Classe A "
            "(YTD, Q4 = FY − 9M, `CAPEX_total`, TTM, `EW_DIARIO_V1`, FX oficial). **Classe C:** proxy ou "
            "declaração pública não auditada (receita nuvem `MSFT`/`GOOGL`, `P3.3` ARR privado, `P1`). "
            "**Classe D:** qualitativo sem KPI objetivo gratuito (`P5.3`)."
        ),
        "causalidade_uso": (
            "Impede que narrativas ou proxies fracos (Classes C/D) disparem ou travem condições duras "
            "de falseabilidade (ex.: `P3.3` nunca trava `F4`; `P5.3` nunca entra em semáforo)."
        ),
    },
    {
        "id": "POINT_IN_TIME_FILED",
        "termo": "Controle Point-in-Time (filed) e flag in_sample",
        "subcategoria": "Governança · Qualidade de Dados",
        "definicao": (
            "Cada fato EDGAR preserva a data real de publicação na SEC (`filed_at`): comparativos "
            "repetidos mantêm o `filed` original mais antigo, enquanto restatements atualizam o valor. "
            "Observações anteriores à tag `thesis-v1` (`2026-12-18`) levam `in_sample = 1`."
        ),
        "causalidade_uso": (
            "Elimina *look-ahead bias* (usar hoje um número que só existiu semanas depois do fechamento "
            "do trimestre) e separa backfill descritivo de validação fora da amostra."
        ),
    },
)

# =============================================================================
# 3. MATRIZ DE CENÁRIOS CAUSAIS (>= 6 CENÁRIOS REAIS)
# =============================================================================

MATRIZ_CENARIOS_CAUSAIS: tuple[dict[str, str], ...] = (
    {
        "id": "C1",
        "padrao_observado": "Memória/Óptica (`MEMORIA_PACKAGING`, `REDES_OPTICA`) liderando com `HYPERSCALERS` laterais",
        "leitura_economica": (
            "Gargalo físico de oferta (HBM, empacotamento CoWoS/OSAT e óptica 800G/1.6T) capturando "
            "margem imediata, enquanto o mercado desconta o payback do CAPEX nos compradores."
        ),
        "armadilha_nao_conclui": (
            "Não prova aceleração da monetização final nem blinda fornecedores contra futura digestão "
            "de pedidos; escassez de curto prazo convive frequentemente com excesso de encomendas."
        ),
        "confirmar_camada_b": (
            "`P2.2` (receita mensal TSMC em USD), `P2.4` (`DIO_TTM` em `NVDA`/`AMD`/`MU`/`AVGO`), "
            "`P3.1` (RPO de nuvem) e `P4.2` (`E_L` dos Big4)."
        ),
    },
    {
        "id": "C2",
        "padrao_observado": "`SW_USAGE_BASED` superando `SW_INCUMBENTES`",
        "leitura_economica": (
            "Mercado precificando captura mais rápida em modelos de consumo elástico (dados, "
            "observabilidade e edge) frente a software corporativo baseado em assentos."
        ),
        "armadilha_nao_conclui": (
            "Regra R4: spread de Camada A pode refletir apenas juros/múltiplo ou fluxo técnico; não "
            "comprova expansão de workloads em produção nem erosão contratual dos incumbentes."
        ),
        "confirmar_camada_b": (
            "`P3.2` (aceleração `a(t)` da mediana YoY de `SNOW`/`DDOG`/`MDB`/`NET`) confrontada com "
            "`P3.4` (YoY de `cRPO`/`RPO` de `NOW` e `CRM`, regra de `F4`)."
        ),
    },
    {
        "id": "C3",
        "padrao_observado": "`SW_USAGE_BASED` superando `COMPUTE_FOUNDRY`",
        "leitura_economica": (
            "Possível início de rotação de captura de valor de montante (silício) para jusante "
            "(consumo de software e dados), típico da transição de construção para monetização."
        ),
        "armadilha_nao_conclui": (
            "Regra R4: pode ser somente realização ou compressão de múltiplos em semicondutores sem "
            "ganho real de lucro bruto a jusante."
        ),
        "confirmar_camada_b": (
            "Sinal 4 (`Share_jusante` medido em `GrossProfit_TTM` excluindo hyperscalers), `P3.2` "
            "acelerando e `P2.4` (`DIO_TTM`) sem acúmulo anormal de estoque."
        ),
    },
    {
        "id": "C4",
        "padrao_observado": "`ESTENDIDA_CREDITO` (`ORCL`, `CRWV`) afundando com Big4 em `CAPEX/CFO` alto",
        "leitura_economica": (
            "Estresse precoce no canal marginal de financiamento: compradores mais alavancados ou "
            "dependentes de dívida garantida por GPUs sentem aperto de crédito antes dos Big4."
        ),
        "armadilha_nao_conclui": (
            "Volatilidade pós-IPO de `CRWV` ou evento idiossincrático de um único emissor não prova "
            "sozinho quebra estrutural do retorno de capital dos Big4."
        ),
        "confirmar_camada_b": (
            "`P4.1` (`CAPEX/CFO > 1.0x`), `P4.4` (emissão líquida de dívida / CAPEX), "
            "`flag_circularidade` (10-K/8-K) e `P3.1` (RPO incluindo `ORCL` em `F2`)."
        ),
    },
    {
        "id": "C5",
        "padrao_observado": "`CAPEX/CFO > 1.0x` em hyperscalers",
        "leitura_economica": (
            "Investimento total (caixa + arrendamento financeiro) ultrapassou toda a geração "
            "operacional de caixa; aritmeticamente exige consumo de caixa líquido ou dívida externa."
        ),
        "armadilha_nao_conclui": (
            "Um único emissor ou trimestre acima de `1.0x` pode refletir pico pontual de entrega de "
            "data centers já contratados, sem significar deterioração permanente de retorno."
        ),
        "confirmar_camada_b": (
            "Persistência por 2–3 trimestres em `>= 2` de 4 Big4 + `P4.4` positivo e não menor que o "
            "trimestre anterior (`F3`), cruzado com `P3.1` (RPO) e `P4.2` (`E_L`)."
        ),
    },
    {
        "id": "C6",
        "padrao_observado": "`D&A/Receita` subindo com atraso após salto de CAPEX",
        "leitura_economica": (
            "A onda de CAPEX executada 4–8 trimestres antes começou a transitar do balanço para a DRE "
            "via depreciação, elevando o peso de custo fixo sobre a margem operacional."
        ),
        "armadilha_nao_conclui": (
            "Estabilidade aparente pode esconder extensão da vida útil contábil de servidores (ou "
            "lacunas históricas de XBRL), e a subida isolada não separa capacidade produtiva de ociosa."
        ),
        "confirmar_camada_b": (
            "Quebras em `vida_util_servidores`, eficiência defasada `P4.2` (`E_L`), evolução de "
            "`GrossProfit_TTM` e `OpIncome_TTM`."
        ),
    },
)

# =============================================================================
# 4. MAPA DA TESE (ENUNCIADO, F1-F5 E S1-S5)
# =============================================================================

ENUNCIADO_TESE: str = (
    "Até 2027, a aceleração econômica de IA se sustenta porque o capital implantado é recuperado "
    "por receita contratada e consumo real, sem depender de financiamento externo crescente."
)

REGRAS_LEITURA_TESE: tuple[dict[str, str], ...] = (
    {
        "estado": "FALHOU",
        "regra": "`>= 2` condições satisfeitas entre `F1`, `F2` e `F3` (com janela completa fechada).",
    },
    {
        "estado": "ATRASOU",
        "regra": "`F4` isolada, `F5` isolada ou `F3` isolada.",
    },
    {
        "estado": "INCOMPLETO",
        "regra": (
            "Qualquer condição com `cobertura_ok = 0` nunca é marcada como satisfeita nem como "
            "não satisfeita; permanece `INCOMPLETO`."
        ),
    },
)

MAPA_FALSEABILIDADE: tuple[dict[str, Any], ...] = (
    {
        "id": "F1",
        "nome": "Retorno sobre capital em deterioração",
        "kpis": ("P4.2", "CAPEX_TTM"),
        "regra_fechada": (
            "`P4.2 (E_L)` cai em `>= 2` de 3 emissores (`AMZN`, `MSFT`, `GOOGL`) enquanto "
            "`CAPEX_TTM YoY > 0` por **3 trimestres consecutivos**."
        ),
        "excecoes_alerta": (
            "Estado `ALERTA` aos 2 trimestres consecutivos. `META = N/A` apenas em `P4.2`. "
            "`MSFT` e `GOOGL` marcados como proxy de nuvem (Classe C)."
        ),
        "status_mvp": "Aguardando manual_inputs.yaml",
        "badge_color": "orange",
        "dados_ativos_mvp1": "`CAPEX_total_TTM` dos Big4 (SEC EDGAR) e regra `F1` ativos no motor determinístico.",
        "entra_mvp2": "Preencher `receita_nuvem_trimestral` (AMZN, MSFT, GOOGL) em `manual_inputs.yaml` para destravar `P4.2 (E_L)`.",
    },
    {
        "id": "F2",
        "nome": "Demanda contratada não sustenta a oferta",
        "kpis": ("P3.1", "CAPEX_TTM"),
        "regra_fechada": (
            "YoY do RPO/backlog de nuvem (`P3.1`) desacelera em `>= 3` de 4 fontes (`MSFT`, `AMZN`, "
            "`GOOGL`, `ORCL`) e `CAPEX_TTM` agregado dos Big4 não cai por **3 trimestres consecutivos**."
        ),
        "excecoes_alerta": (
            "`ORCL` pertence à cesta `ESTENDIDA_CREDITO` (`entra_no_score = 0`), mas conta explicitamente em `F2`."
        ),
        "status_mvp": "Aguardando manual_inputs.yaml",
        "badge_color": "orange",
        "dados_ativos_mvp1": "`CAPEX_total_TTM` Big4 e RPO via SEC EDGAR (`MSFT`, `GOOGL`, `ORCL`) ativos no motor.",
        "entra_mvp2": "Preencher `rpo_backlog_trimestral` da `AMZN` em `manual_inputs.yaml` para fechar quórum de `F2`.",
    },
    {
        "id": "F3",
        "nome": "Dependência de financiamento externo",
        "kpis": ("P4.1", "P4.4"),
        "regra_fechada": (
            "`P4.1 (CAPEX/CFO TTM) > 1.0x` em `>= 2` de 4 hyperscalers (`MSFT`, `GOOGL`, `AMZN`, `META`) "
            "**e** `P4.4` (emissão líquida de dívida / CAPEX) agregado `> 0` e não menor que no "
            "trimestre anterior por **3 trimestres consecutivos**."
        ),
        "excecoes_alerta": (
            "Estado `ALERTA` aos 2 trimestres consecutivos. Leitura aritmética de `> 1.0x`: gasto supera caixa operacional."
        ),
        "status_mvp": "Ativo no Motor MVP 2",
        "badge_color": "green",
        "dados_ativos_mvp1": "`P4.1 (CAPEX/CFO TTM)` e `P4.4` (Emissão Líquida de Dívida / CAPEX) dos 4 Big4 ativos via SEC EDGAR.",
        "entra_mvp2": "Cobertura integral no motor determinístico (`evaluate-mvp2`), com contador de persistência 2/3 trimestres.",
    },
    {
        "id": "F4",
        "nome": "Agentes não chegaram à produção",
        "kpis": ("P3.2", "P3.4"),
        "regra_fechada": (
            "`P3.2 a(t) < 0` (desaceleração da mediana YoY de `SNOW`, `DDOG`, `MDB`, `NET`) **e** "
            "desaceleração do YoY de `cRPO`/`RPO` de `NOW` e `CRM` (**ambos**, `P3.4`) por `>= 2` "
            "trimestres dentro de uma janela de **4 trimestres**."
        ),
        "excecoes_alerta": (
            "`P3.3` (ARR privado: OpenAI/Anthropic/Cursor, Classe C) é apenas contexto e nunca trava `F4`."
        ),
        "status_mvp": "Ativo no Motor MVP 2",
        "badge_color": "green",
        "dados_ativos_mvp1": "`P3.2` (`SNOW`/`DDOG`/`MDB`/`NET`) e `P3.4` (`NOW`/`CRM` RPO/cRPO) ativos via SEC EDGAR.",
        "entra_mvp2": "Cobertura integral no motor determinístico (`evaluate-mvp2`) com janela rolante 2-de-4 trimestres.",
    },
    {
        "id": "F5",
        "nome": "Gargalo virou ciclo de estoque",
        "kpis": ("P2.2", "P2.4"),
        "regra_fechada": (
            "Receita mensal da TSMC em USD (`NTD / DEXTAUS`, `P2.2`) com YoY `< 0` por **3 meses "
            "consecutivos** **e** `P2.4 (DIO_TTM)` com YoY crescente em `>= 3` de 4 emissores "
            "(`NVDA`, `AMD`, `MU`, `AVGO`) por **2 trimestres**."
        ),
        "excecoes_alerta": (
            "FX de fluxo convertido pela média do período (`FRED DEXTAUS`, operação explícita `DIVIDIR`)."
        ),
        "status_mvp": "Aguardando manual_inputs.yaml",
        "badge_color": "orange",
        "dados_ativos_mvp1": "Braço `P2.4 (DIO_TTM)` (`NVDA`, `AMD`, `MU`, `AVGO`) ativo via SEC EDGAR com sub-estado auditável.",
        "entra_mvp2": "Preencher `tsmc_receita_mensal` em `manual_inputs.yaml` (+ FRED `DEXTAUS`) para fechar o braço `P2.2` de `F5`.",
    },
)

MAPA_SINAIS_COMPOSTOS: tuple[dict[str, Any], ...] = (
    {
        "id": "S1",
        "nome": "Exaustão de CAPEX",
        "regra_resumo": (
            "Combina pressão de caixa/dívida (`P4.1`/`P4.4`), eficiência defasada (`P4.2`)/RPO (`P3.1`) e "
            "Camada A (`HYPERSCALERS`/`ESTENDIDA_CREDITO`). Exige histórico `>= L + 6` (11 trimestres para `L = 5`), "
            "`>= 2` famílias convergentes, persistência de 2 observações e `cobertura_ok = 1`."
        ),
        "status_mvp": "Aguardando manual_inputs.yaml",
        "badge_color": "orange",
        "dados_ativos_mvp1": "Histórico EDGAR `>= 11` trimestres, Família 1 (`P4.1`/`P4.4`) e Família 3 (Camada A) ativos.",
        "entra_mvp2": "Preencher `receita_nuvem_trimestral` (`P4.2`) e `rpo_backlog_trimestral` (`AMZN`) em `manual_inputs.yaml`.",
    },
    {
        "id": "S2",
        "nome": "Monetização emergente",
        "regra_resumo": (
            "Combina aceleração de `P3.2` (`SW_USAGE_BASED`), tração de RPO/receita em `SW_INCUMBENTES` e "
            "`CIBERSEGURANCA` (`NOW`, `CRM`, `CRWD`, `PANW`) e Camada A (`SW_USAGE_BASED` vs `RSP` em 3M). "
            "Exige `>= 2` famílias convergentes, persistência de 2 observações e `cobertura_ok = 1`."
        ),
        "status_mvp": "Ativo no Motor MVP 2",
        "badge_color": "green",
        "dados_ativos_mvp1": "Todas as 3 famílias (`P3.2`, RPO/receita EDGAR e Camada A 3M) ativas no motor determinístico.",
        "entra_mvp2": "Cobertura integral no motor determinístico (`evaluate-mvp2`), sem dependência de inputs manuais.",
    },
    {
        "id": "S3",
        "nome": "Gargalo físico persistente",
        "regra_resumo": (
            "Combina Camada A de cestas físicas (`ENERGIA_ELETRICA`, `MEMORIA_PACKAGING`, `REDES_OPTICA` vs `RSP` 3M), "
            "`DIO_TTM` apertado (`<= 2/4` crescentes) e `PPI_TRANSFORMADORES_YoY > 0` (`FRED PCU335311335311`). "
            "Exige `>= 2` famílias convergentes, persistência de 2 observações e `cobertura_ok = 1`."
        ),
        "status_mvp": "Ativo no Motor MVP 2",
        "badge_color": "green",
        "dados_ativos_mvp1": "Camada A física, `P2.4 DIO_TTM` (EDGAR) e `PPI_TRANSFORMADORES_YoY` (FRED) ativos.",
        "entra_mvp2": "Cobertura integral no motor determinístico (`evaluate-mvp2`); leilões PJM opcionais em `manual_inputs.yaml`.",
    },
    {
        "id": "S4",
        "nome": "Rotação de captura de valor",
        "regra_resumo": (
            "`Share_jusante` usa obrigatoriamente **Lucro Bruto GAAP (`GrossProfit_TTM`)** — nunca "
            "`OpIncome_TTM` — excluindo hyperscalers. `CANDIDATO_*` + 1 família fundamental = `ALERTA`; "
            "`CANDIDATO_*` + 2 famílias fundamentais = `DISPARADO`."
        ),
        "status_mvp": "Ativo no Motor MVP 2",
        "badge_color": "green",
        "dados_ativos_mvp1": "Spreads Camada A (`3M`/`12M`), `Share_jusante` (`GrossProfit_TTM` universo constante) e `P3.2` ativos.",
        "entra_mvp2": "Cobertura ativa no motor (`evaluate-mvp2`); `TSM`/`ASML`/`ASX` opcionais via `estrangeiros_trimestral` em `manual_inputs.yaml`.",
    },
    {
        "id": "S5",
        "nome": "Desacoplamento tecnológico",
        "regra_resumo": (
            "Variantes `E` (`HYPERSCALERS` vs `SW_USAGE_BASED`) e `S` (`COMPUTE_FOUNDRY` vs `CTRL_SEMIS_EX_CESTA`) "
            "em janela rolante de 1 trimestre vs. 4 trimestres de referência. Estado máximo limitado a `ALERTA` "
            "(nunca `DISPARADO`), exibindo sempre `n` e IC 95% (Fisher)."
        ),
        "status_mvp": "Ativo no Motor MVP 2",
        "badge_color": "green",
        "dados_ativos_mvp1": "Variantes `S5-E` e `S5-S` ativas com cálculo de `n`, IC 95% e trava de teto `ALERTA` no banco e no motor.",
        "entra_mvp2": "Cobertura integral no motor determinístico (`evaluate-mvp2`), sem dependência de inputs manuais.",
    },
)

GLOSSARIO_CATEGORIAS: tuple[str, ...] = (
    "Tudo",
    "Cestas e Controles",
    "Métricas e Contabilidade",
    "Falseabilidade (F1–F5)",
    "Sinais Compostos (S1–S5)",
)


def _normalize_text(text: str) -> str:
    """Remove acentos e normaliza caixa para busca determinística sem dependências externas."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def build_glossary_entries() -> list[dict[str, Any]]:
    """Consolida todos os itens pesquisáveis do glossário em estrutura uniforme."""
    entries: list[dict[str, Any]] = []

    for c in GUIA_CESTAS:
        tickers_str = ", ".join(c["tickers"])
        score_badge = "Score Central" if c["entra_no_score"] else f"Fora do Score ({c['grupo']})"
        entries.append(
            {
                "id": c["codigo"],
                "categoria": "Cestas e Controles",
                "titulo": f"{c['codigo']} — {c['nome']}",
                "subtitulo": f"{c['grupo']} · Pilar {c['pilar']} · {c['cadeia_valor']} · Ativos: {tickers_str}",
                "badge": score_badge,
                "badge_color": "green" if c["entra_no_score"] else "gray",
                "definicao": c["papel_economico"],
                "detalhe": c["observacao_causal"],
                "search_blob": _normalize_text(
                    " ".join(
                        [
                            c["codigo"],
                            c["nome"],
                            c["grupo"],
                            c["pilar"],
                            c["cadeia_valor"],
                            tickers_str,
                            c["papel_economico"],
                            c["observacao_causal"],
                        ]
                    )
                ),
            }
        )

    for m in METRICAS_GLOSSARIO:
        entries.append(
            {
                "id": m["id"],
                "categoria": "Métricas e Contabilidade",
                "titulo": m["termo"],
                "subtitulo": m["subcategoria"],
                "badge": m["subcategoria"],
                "badge_color": "blue",
                "definicao": m["definicao"],
                "detalhe": m["causalidade_uso"],
                "search_blob": _normalize_text(
                    " ".join([m["id"], m["termo"], m["subcategoria"], m["definicao"], m["causalidade_uso"]])
                ),
            }
        )

    for f in MAPA_FALSEABILIDADE:
        kpis_str = ", ".join(f["kpis"])
        entries.append(
            {
                "id": f["id"],
                "categoria": "Falseabilidade (F1–F5)",
                "titulo": f"{f['id']} — {f['nome']}",
                "subtitulo": f"KPIs: {kpis_str}",
                "badge": f["status_mvp"],
                "badge_color": f["badge_color"],
                "definicao": f["regra_fechada"],
                "detalhe": (
                    f"{f['excecoes_alerta']} **Ativo hoje:** {f['dados_ativos_mvp1']} "
                    f"**Status Motor MVP 2:** {f['entra_mvp2']}"
                ),
                "search_blob": _normalize_text(
                    " ".join(
                        [
                            f["id"],
                            f["nome"],
                            kpis_str,
                            f["regra_fechada"],
                            f["excecoes_alerta"],
                            f["status_mvp"],
                            f["dados_ativos_mvp1"],
                            f["entra_mvp2"],
                        ]
                    )
                ),
            }
        )

    for s in MAPA_SINAIS_COMPOSTOS:
        entries.append(
            {
                "id": s["id"],
                "categoria": "Sinais Compostos (S1–S5)",
                "titulo": f"{s['id']} — {s['nome']}",
                "subtitulo": "Exige >= 2 famílias convergentes · persistência 2 obs. · cobertura_ok = 1",
                "badge": s["status_mvp"],
                "badge_color": s["badge_color"],
                "definicao": s["regra_resumo"],
                "detalhe": f"**Ativo hoje:** {s['dados_ativos_mvp1']} **Status Motor MVP 2:** {s['entra_mvp2']}",
                "search_blob": _normalize_text(
                    " ".join(
                        [
                            s["id"],
                            s["nome"],
                            s["regra_resumo"],
                            s["status_mvp"],
                            s["dados_ativos_mvp1"],
                            s["entra_mvp2"],
                        ]
                    )
                ),
            }
        )

    return entries


def filter_glossary_entries(
    *,
    categoria: str = "Tudo",
    query: str = "",
) -> list[dict[str, Any]]:
    """Filtra itens do glossário por categoria e termo de busca (case/acento-insensível)."""
    entries = build_glossary_entries()
    if categoria and categoria != "Tudo":
        entries = [e for e in entries if e["categoria"] == categoria]

    cleaned_query = _normalize_text(query.strip())
    if cleaned_query:
        tokens = [tok for tok in cleaned_query.split() if tok]
        entries = [e for e in entries if all(tok in e["search_blob"] for tok in tokens)]

    return entries
