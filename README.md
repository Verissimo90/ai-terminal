# AI Terminal — Monitoramento de Tese

Terminal pessoal para acompanhar, com disciplina de falseabilidade, a tese de
que a aceleração econômica da IA se sustenta até 2027 porque o capital
implantado é recuperado por receita contratada e consumo real — sem depender
de financiamento externo crescente.

A ideia central do projeto não é prever preços, e sim **impedir que a tese
seja reinterpretada depois que os dados chegam**: universo, KPIs e condições
de falseamento foram congelados antes da avaliação prospectiva, e cada
resultado é lido contra esse contrato.

> Projeto pessoal de pesquisa. Nada aqui é recomendação de investimento.

## Princípios

- **Contrato antes dos dados.** A tese, o universo de ativos e as condições
  de falseabilidade F1–F5 estão registrados no
  [`thesis_log.md`](thesis_log.md) (append-only) e nas specs
  [`SPEC.md`](SPEC.md) e [`SPEC_QUANT.md`](SPEC_QUANT.md).
- **Preço é contexto, não veredito.** A Camada A (cestas de preços) nunca
  alimenta o estado de nenhum pilar — ela descreve, não confirma a tese.
- **Cobertura incompleta não vira sinal.** Condição sem cobertura suficiente
  permanece `INCOMPLETO`; com menos de 12 observações, os KPIs exibem apenas
  nível e tendência, marcados como `PENDENTE_CALIBRACAO`.
- **Point-in-time.** Avaliações respeitam a data de corte: nada de usar dado
  que só ficou conhecido depois.
- **Controles explícitos.** Além das cestas centrais, há cestas-controle
  (S&P 500 equal-weight e semicondutores fora da cesta) para não confundir
  beta de mercado com confirmação da tese.

## O que é monitorado

O universo congelado tem **12 cestas e 40 ativos**: 8 cestas centrais
(compute/foundry, memória/packaging, redes/óptica, energia elétrica,
hyperscalers, software incumbente, software usage-based e cibersegurança),
1 satélite (robótica), 2 controles e 1 cesta estendida de crédito
(`ORCL`, `CRWV`, fora do score central). A configuração canônica vive em
[`config/universo.yaml`](config/universo.yaml).

Sobre esse universo, o motor determinístico calcula KPIs por pilar
(capacidade e custo de inferência, intensidade de CAPEX, demanda contratada
via RPO/backlog, retorno sobre capital, gargalos físicos etc.) e avalia as
cinco condições de falseabilidade:

| ID | Condição |
|---|---|
| F1 | Retorno sobre capital em deterioração |
| F2 | Demanda contratada não sustenta a oferta |
| F3 | Dependência de financiamento externo |
| F4 | Agentes não chegaram à produção |
| F5 | Gargalo virou ciclo de estoque |

A leitura agregada classifica a tese como `FALHOU`, `ATRASOU` ou
`INCOMPLETO` segundo regras fechadas no thesis log — sem cortes numéricos
inventados depois do fato.

Uma **camada quantitativa** (`quant-v1`) adiciona diagnóstico estatístico,
regimes determinísticos, teto operacional com kill-switch e validação
prospectiva out-of-sample, conforme o [`SPEC_QUANT.md`](SPEC_QUANT.md).

## Fontes de dados

- **SEC EDGAR** — fundamentos dos emissores (10-K/10-Q, XBRL), com tratamento
  de Q4 derivado, tags por emissor e emissores estrangeiros (20-F/6-K).
- **FRED** — câmbio (DEXTAUS, DEXUSEU) e séries macro, como o PPI de
  transformadores.
- **yfinance** — preços diários das cestas, com validação cruzada via Stooq.
- **Entradas manuais versionadas** — [`manual_inputs.yaml`](manual_inputs.yaml)
  guarda o que não existe em fonte estruturada (RPO divulgado em release,
  ARR de empresas privadas, flags de circularidade etc.), sempre com fonte
  e data.

Tudo é persistido em um banco **SQLite** local (`data/ai_terminal.db`, fora
do git), com schema versionado em [`db/migrations/`](db/migrations/).

## Como rodar

Requer Python 3.11+.

```bash
git clone https://github.com/Verissimo90/ai-terminal.git
cd ai-terminal
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
```

Configure as credenciais das fontes (nunca commite chaves):

```bash
export FRED_API_KEY="sua-chave-do-fred"
export SEC_EDGAR_USER_AGENT="Seu Nome seu-email@exemplo.com"
```

Atualize os dados e avalie a tese:

```bash
# Pipeline completo: preços/cestas + FRED/EDGAR/manuais + motor de avaliação
PYTHONPATH=src python -m terminal.cli update-mvp2

# Ou por etapas:
PYTHONPATH=src python -m terminal.cli update-mvp1        # preços, cestas e EDGAR dos hyperscalers
PYTHONPATH=src python -m terminal.cli update-mvp2-data   # FRED, EDGAR da cadeia completa e manuais
PYTHONPATH=src python -m terminal.cli evaluate-mvp2      # motor determinístico (offline)
```

Abra o dashboard:

```bash
streamlit run app/streamlit_app.py
```

Para apontar o dashboard para outro banco, defina `TERMINAL_DB_PATH`.

## CLI

| Comando | O que faz |
|---|---|
| `update-mvp1` | Migrações, sync de configs, preços/cestas e EDGAR dos hyperscalers |
| `update-mvp2-data` | Ingestão FRED, EDGAR da cadeia completa e `manual_inputs.yaml` |
| `evaluate-mvp2` | Motor determinístico: KPIs, F1–F5, sinais e semáforos por pilar |
| `update-mvp2` | Pipeline completo (dados + avaliação) |
| `quant …` | Camada quantitativa: `collect`, `coverage`, `factors`, `metrics`, `verify`, `status` e demais subcomandos de regime, kill-switch e validação |

Use `python -m terminal.cli <comando> --help` para as opções de cada um
(`--db`, `--skip-*`, `--data-ref` para corte point-in-time etc.).

## Automação diária e nuvem

- **GitHub Actions** ([`daily_oos.yml`](.github/workflows/daily_oos.yml)):
  em dias úteis, às 22:30 UTC, baixa o snapshot do banco da release
  `db-latest`, valida a integridade, roda o pipeline out-of-sample do dia e
  publica o banco atualizado de volta na release. Execuções manuais aceitam
  data de referência, dry-run e force.
- **Streamlit Community Cloud** ([`cloud_app.py`](cloud_app.py)): baixa o
  snapshot mais recente da release, valida o SQLite e renderiza o mesmo
  dashboard de `app/streamlit_app.py` em modo de leitura.

## Testes

```bash
pytest
```

A suíte cobre ingestão e normalização (EDGAR, preços, cestas), o motor de
KPIs e sinais, a camada quant (estatística, regimes, kill-switch, validação)
e a UI, com golden files em `tests/quant/golden/` protegendo o schema e os
contratos contra regressões silenciosas.

## Estrutura do repositório

```text
app/                  Dashboard Streamlit
cloud_app.py          Entrypoint do Streamlit Community Cloud
config/               Universo, limiares, FX, tags XBRL e pré-registro
db/migrations/        Schema SQLite versionado
manual_inputs.yaml    Entradas manuais com fonte e data
scripts/              Runner diário OOS e utilitários
src/terminal/
  cli.py              CLI principal
  ingest/             EDGAR, FRED, preços e manuais
  normalize/          Cestas, calendário e fundamentos
  engine/             KPIs, sinais e falseabilidade
  quant/              Camada quantitativa (regimes, validação, kill-switch)
  read_model.py       Leitura para o dashboard
tests/                Testes e golden files
SPEC.md               Especificação do terminal (MVP 1 e 2)
SPEC_QUANT.md         Especificação da camada quantitativa
thesis_log.md         Tese, universo congelado e condições F1–F5
```

## Governança e limitações

- O [`thesis_log.md`](thesis_log.md) é **append-only**: mudanças de critério
  entram como revisão datada e justificada, nunca como edição silenciosa.
- Backfill anterior ao congelamento é marcado `in_sample = 1` e serve só
  para percentis descritivos — a validação que conta é a prospectiva.
- Limitações conhecidas estão documentadas nas specs, incluindo a seção de
  limitações da camada quant no `SPEC_QUANT.md`. Vários KPIs seguem
  `PENDENTE_CALIBRACAO` até acumularem observações suficientes.
- Fontes gratuitas têm fragilidades assumidas: o yfinance é um scraper não
  oficial (daí a validação cruzada com Stooq) e parte dos dados de RPO/ARR
  depende de entrada manual a partir de releases.

## Licença

Projeto pessoal, sem licença de uso definida. O código está público para
leitura e referência; para qualquer outro uso, fale com o autor.
