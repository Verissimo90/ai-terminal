"""AI Terminal — Interface minimalista do MVP 1 (somente leitura do SQLite local).

Regra rígida:
- Lê exclusivamente ``data/ai_terminal.db`` (modo read-only) e nunca chama APIs externas ou LLM.
- Organizado em 4 abas: Cestas (Base 100), Força Relativa, Hyperscalers (CAPEX & Caixa)
  e Leitura & Glossário.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from terminal.explanations import build_terminal_readings  # noqa: E402
from terminal.glossario import (  # noqa: E402
    ENUNCIADO_TESE,
    GLOSSARIO_CATEGORIAS,
    MATRIZ_CENARIOS_CAUSAIS,
    NOTAS_ARQUITETURA_UNIVERSO,
    REGRAS_LEITURA_TESE,
    filter_glossary_entries,
)
from terminal.read_model import (  # noqa: E402
    DEFAULT_DB_PATH,
    compute_basket_spread_series,
    compute_window_spread,
    load_audit_diagnostics,
    load_baskets_daily,
    load_baskets_summary_and_rs,
    load_db_status,
    load_hyperscalers_ttm,
)

st.set_page_config(
    page_title="AI Terminal — Monitoramento de tese (MVP 1)",
    layout="wide",
)

DB_PATH = Path(os.environ.get("TERMINAL_DB_PATH") or DEFAULT_DB_PATH)

GROUP_LABELS = {
    "CENTRAL": "Central",
    "SATELITE": "Satélite",
    "ESTENDIDA": "Estendida",
    "CONTROLE": "Controles",
}
LABEL_TO_GROUP = {v: k for k, v in GROUP_LABELS.items()}
WINDOW_MONTHS = {"1M": 1, "3M": 3, "12M": 12}


@st.cache_data(ttl=60, show_spinner=False)
def cached_status(db_str: str) -> dict[str, Any]:
    return load_db_status(db_str)


@st.cache_data(ttl=60, show_spinner=False)
def cached_baskets_daily(db_str: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    return load_baskets_daily(db_str)


@st.cache_data(ttl=60, show_spinner=False)
def cached_baskets_summary(db_str: str) -> pd.DataFrame:
    return load_baskets_summary_and_rs(db_str)


@st.cache_data(ttl=60, show_spinner=False)
def cached_hyperscalers_ttm(db_str: str) -> pd.DataFrame:
    return load_hyperscalers_ttm(db_str, min_periodo="2021Q1")


@st.cache_data(ttl=60, show_spinner=False)
def cached_audit_diagnostics(db_str: str) -> dict[str, Any]:
    return load_audit_diagnostics(db_str)


def _fmt_pct(val: float | None, *, signed: bool = True) -> str:
    if val is None or pd.isna(val):
        return "N/A"
    return f"{val:+.1%}" if signed else f"{val:.1%}"


def _fmt_usd_bi(val: float | None) -> str:
    if val is None or pd.isna(val):
        return "N/A"
    return f"US$ {val / 1e9:,.1f}B"


def _fmt_ratio_x(val: float | None) -> str:
    if val is None or pd.isna(val):
        return "N/A"
    return f"{val:.2f}x"


if not DB_PATH.exists():
    st.error(
        f"Base local não encontrada em `{DB_PATH}`. Execute "
        "`python -m terminal.cli update-mvp1 --db data/ai_terminal.db` para popular o banco.",
        title="Base SQLite ausente",
    )
    st.stop()

db_key = str(DB_PATH.resolve())
status = cached_status(db_key)

# Cabeçalho compacto com metadados de atualização local
with st.container(horizontal=True, vertical_alignment="center"):
    st.title("AI Terminal — MVP 1", anchor=False)
    st.caption(
        f"Base local read-only · Último pregão: **{status.get('ultimo_pregao') or 'N/A'}** · "
        f"Último filing SEC: **{status.get('ultimo_filed_edgar') or 'N/A'}**"
    )

st.caption(
    "Camada A (preço) é contexto descritivo e não alimenta estado de pilares. "
    "Camada B (SEC EDGAR) usa trimestres calendarizados e TTM de 4 trimestres consecutivos."
)

tab_cestas, tab_rs, tab_hyper, tab_leitura = st.tabs(
    [
        ":material/show_chart: Cestas (Base 100)",
        ":material/compare_arrows: Força Relativa",
        ":material/account_balance: Hyperscalers (CAPEX & Caixa)",
        ":material/menu_book: Leitura & Glossário",
    ],
    on_change="rerun",
    key="mvp1_tabs",
)

# =============================================================================
# ABA 1: CESTAS (BASE 100)
# =============================================================================
with tab_cestas:
    if tab_cestas.open:
        _meta_df, series_df = cached_baskets_daily(db_key)
        summary_df = cached_baskets_summary(db_key)

        if series_df.empty or summary_df.empty:
            st.warning(
                "Ainda não há séries de cestas calculadas na base local.",
                title="Sem dados de cestas",
            )
        else:
            selected_labels = st.pills(
                "Filtrar grupos de cestas",
                options=list(GROUP_LABELS.values()),
                default=["Central", "Controles"],
                selection_mode="multi",
                key="cestas_group_filter",
            )
            active_groups = (
                [LABEL_TO_GROUP[lbl] for lbl in selected_labels]
                if selected_labels
                else list(GROUP_LABELS.keys())
            )

            filt_series = series_df[series_df["grupo"].isin(active_groups)].copy()
            filt_summary = summary_df[summary_df["grupo"].isin(active_groups)].copy()

            if filt_series.empty:
                st.info("Selecione ao menos um grupo para visualizar as cestas.")
            else:
                wide = (
                    filt_series.pivot(index="data_pregao", columns="cesta_codigo", values="indice_base100")
                    .sort_index()
                    .round(2)
                    .reset_index()
                )
                basket_cols = [c for c in wide.columns if c != "data_pregao"]
                ordered_cols = [
                    c for c in filt_summary["cesta_codigo"].tolist() if c in basket_cols
                ]

                with st.container(border=True):
                    st.subheader("Evolução diária EW_DIARIO_V1 (Base 100)", anchor=False)
                    st.caption(
                        "Média aritmética dos retornos diários simples com rebalanceamento diário. "
                        "Use o controle inferior para ajustar o zoom temporal."
                    )
                    echarts_series = []
                    for idx_c, code in enumerate(ordered_cols):
                        is_ctrl = code.startswith("CTRL_")
                        s_cfg: dict[str, Any] = {
                            "type": "line",
                            "name": code,
                            "showSymbol": False,
                            "encode": {"x": "data_pregao", "y": code},
                            "lineStyle": {
                                "width": 2.0 if not is_ctrl else 1.8,
                                "type": "dashed" if is_ctrl else "solid",
                            },
                        }
                        if idx_c == 0:
                            s_cfg["markLine"] = {
                                "silent": True,
                                "symbol": "none",
                                "label": {"formatter": "Base 100"},
                                "data": [{"yAxis": 100}],
                            }
                        echarts_series.append(s_cfg)

                    st.echarts_chart(
                        {
                            "legend": {"top": 0, "type": "scroll"},
                            "tooltip": {"trigger": "axis", "valueFormatter": "%.1f"},
                            "grid": {"left": 56, "right": 24, "top": 42, "bottom": 68},
                            "dataset": {"source": wide[["data_pregao", *ordered_cols]]},
                            "xAxis": {"type": "time"},
                            "yAxis": {"type": "value", "scale": True},
                            "dataZoom": [
                                {"type": "inside"},
                                {"type": "slider", "height": 22, "bottom": 12},
                            ],
                            "series": echarts_series,
                        },
                        height=420,
                        key="cestas_base100_chart",
                        alt=(
                            f"Evolução diária em base 100 das {len(ordered_cols)} cestas selecionadas "
                            f"nos grupos {', '.join(active_groups)}"
                        ),
                    )

                with st.container(border=True):
                    st.subheader("Retornos acumulados e cobertura por cesta", anchor=False)
                    table_cestas = filt_summary[
                        [
                            "cesta_codigo",
                            "grupo",
                            "pilar",
                            "indice_base100",
                            "ret_1m",
                            "ret_3m",
                            "ret_12m",
                            "ativos_cobertura",
                            "cobertura_ok_pct",
                            "violacoes_gap",
                            "status_cobertura",
                        ]
                    ].copy()
                    st.dataframe(
                        table_cestas,
                        hide_index=True,
                        column_config={
                            "cesta_codigo": st.column_config.TextColumn("Cesta", pinned=True),
                            "grupo": st.column_config.TextColumn("Grupo"),
                            "pilar": st.column_config.TextColumn("Pilar"),
                            "indice_base100": st.column_config.NumberColumn("Base 100", format="%.1f"),
                            "ret_1m": st.column_config.NumberColumn("Ret. 1M", format="percent"),
                            "ret_3m": st.column_config.NumberColumn("Ret. 3M", format="percent"),
                            "ret_12m": st.column_config.NumberColumn("Ret. 12M", format="percent"),
                            "ativos_cobertura": st.column_config.TextColumn("Ativos"),
                            "cobertura_ok_pct": st.column_config.NumberColumn("Pregões OK", format="percent"),
                            "violacoes_gap": st.column_config.NumberColumn("Gaps", format="%d"),
                            "status_cobertura": st.column_config.TextColumn("Cobertura"),
                        },
                        alt="Tabela de retornos em 1M, 3M e 12M e cobertura das cestas selecionadas",
                    )

# =============================================================================
# ABA 2: FORÇA RELATIVA
# =============================================================================
with tab_rs:
    if tab_rs.open:
        _meta_df, series_df = cached_baskets_daily(db_key)
        summary_df = cached_baskets_summary(db_key)

        if series_df.empty or summary_df.empty:
            st.warning(
                "Ainda não há séries de força relativa disponíveis na base local.",
                title="Sem dados de força relativa",
            )
        else:
            window_sel = st.segmented_control(
                "Janela de comparação",
                options=["1M", "3M", "12M"],
                default="3M",
                required=True,
                key="rs_window_selector",
            )
            w_key = str(window_sel).lower()
            w_months = WINDOW_MONTHS[str(window_sel)]

            # Spreads-chave de causalidade
            sp_usage_compute = compute_window_spread(series_df, "SW_USAGE_BASED", "COMPUTE_FOUNDRY", w_months)
            sp_usage_incumb = compute_window_spread(series_df, "SW_USAGE_BASED", "SW_INCUMBENTES", w_months)

            st.subheader("Spreads-chave de rotação de valor", anchor=False)
            with st.container(horizontal=True):
                s_uc_df = compute_basket_spread_series(series_df, "SW_USAGE_BASED", "COMPUTE_FOUNDRY")
                if sp_usage_compute is not None:
                    uc_dir = "Jusante à frente" if sp_usage_compute["spread"] >= 0 else "Montante à frente"
                    st.metric(
                        label=f"SW_USAGE_BASED vs. COMPUTE_FOUNDRY ({window_sel})",
                        value=_fmt_pct(sp_usage_compute["spread"]),
                        delta=f"RS {sp_usage_compute['rs_ratio']:.2f}x · {uc_dir}",
                        delta_color="normal" if sp_usage_compute["spread"] >= 0 else "inverse",
                        chart_data=s_uc_df["ratio_base100"].tolist() if not s_uc_df.empty else None,
                        chart_type="line",
                        border=True,
                        help=(
                            "Excesso de retorno da cesta de software usage-based sobre compute/foundry. "
                            "Sinaliza rotação de captura de valor de montante para jusante."
                        ),
                    )
                else:
                    st.metric(
                        label=f"SW_USAGE_BASED vs. COMPUTE_FOUNDRY ({window_sel})",
                        value="N/A",
                        border=True,
                    )

                s_ui_df = compute_basket_spread_series(series_df, "SW_USAGE_BASED", "SW_INCUMBENTES")
                if sp_usage_incumb is not None:
                    ui_dir = "Usage-based à frente" if sp_usage_incumb["spread"] >= 0 else "Incumbentes à frente"
                    st.metric(
                        label=f"SW_USAGE_BASED vs. SW_INCUMBENTES ({window_sel})",
                        value=_fmt_pct(sp_usage_incumb["spread"]),
                        delta=f"RS {sp_usage_incumb['rs_ratio']:.2f}x · {ui_dir}",
                        delta_color="normal" if sp_usage_incumb["spread"] >= 0 else "inverse",
                        chart_data=s_ui_df["ratio_base100"].tolist() if not s_ui_df.empty else None,
                        chart_type="line",
                        border=True,
                        help=(
                            "Excesso de retorno de plataformas usage-based (SNOW, DDOG, MDB, NET) "
                            "sobre software corporativo incumbente (NOW, CRM)."
                        ),
                    )
                else:
                    st.metric(
                        label=f"SW_USAGE_BASED vs. SW_INCUMBENTES ({window_sel})",
                        value="N/A",
                        border=True,
                    )

            # Gráfico de barras: excesso de retorno das cestas vs os dois controles na janela selecionada
            non_ctrl = summary_df[summary_df["grupo"] != "CONTROLE"].copy()
            bar_df = non_ctrl[
                ["cesta_codigo", f"spread_sp500_{w_key}", f"spread_semis_{w_key}"]
            ].rename(
                columns={
                    f"spread_sp500_{w_key}": "vs_CTRL_SP500_EW",
                    f"spread_semis_{w_key}": "vs_CTRL_SEMIS_EX_CESTA",
                }
            )
            bar_df = bar_df.sort_values("vs_CTRL_SP500_EW", ascending=True).reset_index(drop=True)

            col_left, col_right = st.columns(2)
            with col_left:
                with st.container(border=True):
                    st.subheader(f"Excesso de retorno vs. Controles ({window_sel})", anchor=False)
                    st.caption("Diferença em pontos percentuais: retorno da cesta menos retorno do controle.")
                    chart_h = max(340, 60 + 28 * len(bar_df))
                    st.echarts_chart(
                        {
                            "legend": {"top": 0},
                            "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}, "valueFormatter": "percent"},
                            "grid": {"left": 148, "right": 24, "top": 36, "bottom": 32},
                            "dataset": {"source": bar_df},
                            "xAxis": {"type": "value", "axisLabel": {"formatter": "percent"}},
                            "yAxis": {"type": "category"},
                            "series": [
                                {
                                    "type": "bar",
                                    "name": "vs. CTRL_SP500_EW (RSP)",
                                    "encode": {"x": "vs_CTRL_SP500_EW", "y": "cesta_codigo"},
                                },
                                {
                                    "type": "bar",
                                    "name": "vs. CTRL_SEMIS_EX_CESTA",
                                    "encode": {"x": "vs_CTRL_SEMIS_EX_CESTA", "y": "cesta_codigo"},
                                },
                            ],
                        },
                        height=chart_h,
                        key="rs_bar_controls_chart",
                        alt=(
                            f"Excesso de retorno em {window_sel} das cestas contra CTRL_SP500_EW e "
                            "CTRL_SEMIS_EX_CESTA"
                        ),
                    )

            with col_right:
                with st.container(border=True):
                    st.subheader("Trajetória dos spreads de causalidade (Base 100)", anchor=False)
                    st.caption("Razão diária relativa normalizada em 100 no início da série (acima de 100 favorece SW_USAGE_BASED).")
                    if not s_uc_df.empty and not s_ui_df.empty:
                        sp_merged = pd.merge(
                            s_uc_df[["data_pregao", "ratio_base100"]].rename(
                                columns={"ratio_base100": "Usage_vs_Compute"}
                            ),
                            s_ui_df[["data_pregao", "ratio_base100"]].rename(
                                columns={"ratio_base100": "Usage_vs_Incumbentes"}
                            ),
                            on="data_pregao",
                            how="outer",
                        ).sort_values("data_pregao")
                        st.echarts_chart(
                            {
                                "legend": {"top": 0},
                                "tooltip": {"trigger": "axis", "valueFormatter": "%.1f"},
                                "grid": {"left": 52, "right": 20, "top": 36, "bottom": 56},
                                "dataset": {"source": sp_merged},
                                "xAxis": {"type": "time"},
                                "yAxis": {"type": "value", "scale": True},
                                "dataZoom": [
                                    {"type": "inside"},
                                    {"type": "slider", "height": 20, "bottom": 8},
                                ],
                                "series": [
                                    {
                                        "type": "line",
                                        "name": "SW_USAGE_BASED / COMPUTE_FOUNDRY",
                                        "showSymbol": False,
                                        "encode": {"x": "data_pregao", "y": "Usage_vs_Compute"},
                                        "markLine": {
                                            "silent": True,
                                            "symbol": "none",
                                            "label": {"formatter": "Paridade (100)"},
                                            "data": [{"yAxis": 100}],
                                        },
                                    },
                                    {
                                        "type": "line",
                                        "name": "SW_USAGE_BASED / SW_INCUMBENTES",
                                        "showSymbol": False,
                                        "encode": {"x": "data_pregao", "y": "Usage_vs_Incumbentes"},
                                    },
                                ],
                            },
                            height=chart_h,
                            key="rs_spreads_line_chart",
                            alt=(
                                "Evolução relativa em base 100 de SW_USAGE_BASED contra COMPUTE_FOUNDRY "
                                "e contra SW_INCUMBENTES"
                            ),
                        )

            with st.container(border=True):
                st.subheader("Matriz completa de força relativa (1M, 3M e 12M)", anchor=False)
                rs_table = summary_df[
                    [
                        "cesta_codigo",
                        "grupo",
                        "ret_1m",
                        "spread_sp500_1m",
                        "spread_semis_1m",
                        "ret_3m",
                        "spread_sp500_3m",
                        "spread_semis_3m",
                        "ret_12m",
                        "spread_sp500_12m",
                        "spread_semis_12m",
                    ]
                ].copy()
                st.dataframe(
                    rs_table,
                    hide_index=True,
                    column_config={
                        "cesta_codigo": st.column_config.TextColumn("Cesta", pinned=True),
                        "grupo": st.column_config.TextColumn("Grupo"),
                        "ret_1m": st.column_config.NumberColumn("Ret 1M", format="percent"),
                        "spread_sp500_1m": st.column_config.NumberColumn("vs RSP 1M", format="percent"),
                        "spread_semis_1m": st.column_config.NumberColumn("vs Semis 1M", format="percent"),
                        "ret_3m": st.column_config.NumberColumn("Ret 3M", format="percent"),
                        "spread_sp500_3m": st.column_config.NumberColumn("vs RSP 3M", format="percent"),
                        "spread_semis_3m": st.column_config.NumberColumn("vs Semis 3M", format="percent"),
                        "ret_12m": st.column_config.NumberColumn("Ret 12M", format="percent"),
                        "spread_sp500_12m": st.column_config.NumberColumn("vs RSP 12M", format="percent"),
                        "spread_semis_12m": st.column_config.NumberColumn("vs Semis 12M", format="percent"),
                    },
                    alt="Matriz de retornos e excessos de retorno contra RSP e Semis ex-cesta em 1M, 3M e 12M",
                )

# =============================================================================
# ABA 3: HYPERSCALERS (CAPEX & CAIXA)
# =============================================================================
with tab_hyper:
    if tab_hyper.open:
        ttm_all = cached_hyperscalers_ttm(db_key)

        if ttm_all.empty:
            st.warning(
                "Ainda não há fatos SEC EDGAR carregados na base local. "
                "Execute `python -m terminal.cli update-mvp1 --db data/ai_terminal.db`.",
                title="Sem dados SEC EDGAR",
            )
        else:
            scope_choice = st.segmented_control(
                "Escopo de hyperscalers",
                options=["Big4 Consolidado", "MSFT", "AMZN", "GOOGL", "META"],
                default="Big4 Consolidado",
                required=True,
                key="hyper_scope_selector",
            )
            ent_code = "BIG4" if scope_choice == "Big4 Consolidado" else str(scope_choice)
            sub = (
                ttm_all[ttm_all["entidade"] == ent_code]
                .sort_values(["ano_calendario", "trimestre_calendario"])
                .reset_index(drop=True)
            )

            if sub.empty:
                st.info(f"Sem observações TTM disponíveis para {scope_choice}.")
            else:
                valid_core = sub[sub["cobertura_ok"] == 1]
                latest = valid_core.iloc[-1] if not valid_core.empty else sub.iloc[-1]
                prev_row = valid_core.iloc[-2] if len(valid_core) >= 2 else None

                n_derived_q = int(sub["tem_derivado_trimestre"].sum())
                st.caption(
                    f"**{scope_choice}** · Período: **{sub['periodo'].iloc[0]}–{latest['periodo']}** "
                    f"({len(valid_core)} trimestres TTM válidos) · "
                    f"Última publicação SEC (`filed`): **{latest['filed_at'] or 'N/A'}** · "
                    f"Trimestres com flag `derivado = 1` (Classe B): **{n_derived_q}/{len(sub)}** "
                    "(inclui Q4 = FY − 9M, desacumulação YTD e CAPEX_total = caixa + arrend. fin.)"
                )

                # Cartões KPI no topo
                capex_cfo_val = latest["CAPEX_sobre_CFO"]
                capex_cfo_status = (
                    "Acima de 1.0x (gasto > caixa)"
                    if (capex_cfo_val is not None and not pd.isna(capex_cfo_val) and capex_cfo_val > 1.0)
                    else "Abaixo de 1.0x (coberto por CFO)"
                )

                capex_delta_txt = None
                if prev_row is not None and prev_row["CAPEX_total_TTM"] and latest["CAPEX_total_TTM"]:
                    qoq = (latest["CAPEX_total_TTM"] / prev_row["CAPEX_total_TTM"]) - 1.0
                    capex_delta_txt = f"{qoq:+.1%} QoQ"

                with st.container(horizontal=True):
                    st.metric(
                        label="CAPEX total TTM",
                        value=_fmt_usd_bi(latest["CAPEX_total_TTM"]),
                        delta=capex_delta_txt,
                        delta_color="off",
                        chart_data=(valid_core["CAPEX_total_TTM"] / 1e9).dropna().tolist(),
                        chart_type="line",
                        border=True,
                        help="Soma móvel de 4 trimestres calendário de CAPEX de caixa + arrendamento financeiro (Classe B).",
                    )
                    st.metric(
                        label="CAPEX / CFO (TTM)",
                        value=_fmt_ratio_x(capex_cfo_val),
                        delta=capex_cfo_status,
                        delta_color="inverse" if (capex_cfo_val is not None and not pd.isna(capex_cfo_val) and capex_cfo_val > 1.0) else "normal",
                        chart_data=valid_core["CAPEX_sobre_CFO"].dropna().tolist(),
                        chart_type="line",
                        border=True,
                        help="P4.1: Razão CAPEX_total_TTM / CFO_TTM. Valor > 1.0x indica gasto acima da geração operacional de caixa.",
                    )
                    st.metric(
                        label="D&A / Receita (TTM)",
                        value=_fmt_pct(latest["DA_sobre_Receita"], signed=False),
                        delta="P4.3 (Classe B)",
                        delta_color="off",
                        chart_data=sub["DA_sobre_Receita"].dropna().tolist(),
                        chart_type="line",
                        border=True,
                        help="P4.3: D&A_TTM / Revenue_TTM. Reflete o impacto defasado do ciclo de CAPEX sobre a DRE.",
                    )
                    st.metric(
                        label="FCF Margin (somente exibição)",
                        value=_fmt_pct(latest["FCF_Margin_Exibicao"], signed=False),
                        delta="Não entra em sinais",
                        delta_color="off",
                        chart_data=valid_core["FCF_Margin_Exibicao"].dropna().tolist(),
                        chart_type="line",
                        border=True,
                        help=(
                            "Métrica estritamente de exibição: (CFO_TTM - CAPEX_total_TTM) / Revenue_TTM. "
                            "Excluída dos sinais compostos para evitar dupla contagem com CAPEX / CFO."
                        ),
                    )

                # Prepara DataFrame para ECharts (valores em US$ Bi e razões)
                chart_df = pd.DataFrame(
                    {
                        "periodo": sub["periodo"].astype(str),
                        "CAPEX_total_TTM_B": (sub["CAPEX_total_TTM"] / 1e9).round(2),
                        "CAPEX_caixa_TTM_B": (sub["CAPEX_caixa_TTM"] / 1e9).round(2),
                        "CAPEX_arrend_TTM_B": (sub["CAPEX_arrend_fin_TTM"] / 1e9).round(2),
                        "CFO_TTM_B": (sub["CFO_TTM"] / 1e9).round(2),
                        "CAPEX_sobre_CFO": sub["CAPEX_sobre_CFO"].round(4),
                        "DA_sobre_Receita": sub["DA_sobre_Receita"].round(4),
                        "FCF_Margin_Exibicao": sub["FCF_Margin_Exibicao"].round(4),
                    }
                )

                c1, c2 = st.columns(2)
                with c1:
                    with st.container(border=True):
                        st.subheader("CAPEX total TTM vs. CFO TTM (US$ Bi)", anchor=False)
                        st.caption("Soma móvel de 4 trimestres calendário desde 2021Q1.")
                        st.echarts_chart(
                            {
                                "legend": {"top": 0},
                                "tooltip": {"trigger": "axis", "valueFormatter": "$%.1fB"},
                                "grid": {"left": 56, "right": 20, "top": 38, "bottom": 36},
                                "dataset": {"source": chart_df[["periodo", "CAPEX_total_TTM_B", "CFO_TTM_B", "CAPEX_arrend_TTM_B"]]},
                                "xAxis": {"type": "category"},
                                "yAxis": {"type": "value", "axisLabel": {"formatter": "$%.0fB"}},
                                "series": [
                                    {
                                        "type": "bar",
                                        "name": "CAPEX total TTM",
                                        "encode": {"x": "periodo", "y": "CAPEX_total_TTM_B"},
                                    },
                                    {
                                        "type": "line",
                                        "name": "CFO TTM",
                                        "showSymbol": True,
                                        "symbolSize": 5,
                                        "encode": {"x": "periodo", "y": "CFO_TTM_B"},
                                    },
                                    {
                                        "type": "line",
                                        "name": "CAPEX Arrend. Fin. TTM",
                                        "showSymbol": False,
                                        "lineStyle": {"type": "dashed", "width": 1.6},
                                        "encode": {"x": "periodo", "y": "CAPEX_arrend_TTM_B"},
                                    },
                                ],
                            },
                            height=340,
                            key=f"hyper_capex_cfo_abs_{ent_code}",
                            alt=f"Evolução trimestral TTM de CAPEX total e CFO em bilhões de dólares para {scope_choice}",
                        )

                with c2:
                    with st.container(border=True):
                        st.subheader("CAPEX / CFO TTM (linha de referência em 1.0x)", anchor=False)
                        st.caption("Acima de 1.0x indica que o CAPEX total excede o fluxo de caixa operacional.")
                        st.echarts_chart(
                            {
                                "legend": {"top": 0},
                                "tooltip": {"trigger": "axis", "valueFormatter": "%.2fx"},
                                "grid": {"left": 52, "right": 24, "top": 38, "bottom": 36},
                                "dataset": {"source": chart_df[["periodo", "CAPEX_sobre_CFO"]]},
                                "xAxis": {"type": "category"},
                                "yAxis": {"type": "value", "min": 0, "axisLabel": {"formatter": "%.2fx"}},
                                "series": [
                                    {
                                        "type": "line",
                                        "name": "CAPEX / CFO (TTM)",
                                        "showSymbol": True,
                                        "symbolSize": 6,
                                        "areaStyle": {"opacity": 0.14},
                                        "encode": {"x": "periodo", "y": "CAPEX_sobre_CFO"},
                                        "markLine": {
                                            "silent": True,
                                            "symbol": "none",
                                            "lineStyle": {"type": "dashed", "width": 2},
                                            "itemStyle": {"color": "#F87171"},
                                            "label": {"formatter": "Referência 1.0x", "position": "insideEndTop"},
                                            "data": [{"yAxis": 1.0}],
                                        },
                                    }
                                ],
                            },
                            height=340,
                            key=f"hyper_capex_over_cfo_{ent_code}",
                            alt=f"Evolução da razão CAPEX sobre CFO TTM de {scope_choice} com linha de referência em 1.0x",
                        )

                with st.container(border=True):
                    st.subheader("D&A / Receita (TTM) e FCF Margin (somente exibição)", anchor=False)
                    da_missing = int(sub["DA_sobre_Receita"].isna().sum())
                    da_note = (
                        f" Nota: {da_missing} trimestres iniciais sem D&A trimestral padrão us-gaap no companyfacts da SEC "
                        "(MSFT pré-2024Q3 e GOOGL pré-2023Q1 usavam tags de extensão privada)."
                        if da_missing > 0
                        else ""
                    )
                    st.caption(
                        "FCF Margin = (CFO_TTM − CAPEX_total_TTM) / Revenue_TTM, mantida apenas para exibição."
                        + da_note
                    )
                    st.echarts_chart(
                        {
                            "legend": {"top": 0},
                            "tooltip": {"trigger": "axis", "valueFormatter": "percent"},
                            "grid": {"left": 56, "right": 24, "top": 38, "bottom": 36},
                            "dataset": {
                                "source": chart_df[["periodo", "DA_sobre_Receita", "FCF_Margin_Exibicao"]]
                            },
                            "xAxis": {"type": "category"},
                            "yAxis": {"type": "value", "axisLabel": {"formatter": "percent"}},
                            "series": [
                                {
                                    "type": "line",
                                    "name": "D&A / Receita (TTM)",
                                    "showSymbol": True,
                                    "symbolSize": 5,
                                    "encode": {"x": "periodo", "y": "DA_sobre_Receita"},
                                },
                                {
                                    "type": "line",
                                    "name": "FCF Margin (somente exibição)",
                                    "showSymbol": True,
                                    "symbolSize": 5,
                                    "lineStyle": {"type": "dashed", "width": 2},
                                    "encode": {"x": "periodo", "y": "FCF_Margin_Exibicao"},
                                    "markLine": {
                                        "silent": True,
                                        "symbol": "none",
                                        "label": {"formatter": "0%"},
                                        "data": [{"yAxis": 0.0}],
                                    },
                                },
                            ],
                        },
                        height=310,
                        key=f"hyper_da_fcf_{ent_code}",
                        alt=f"Evolução trimestral TTM de D&A sobre Receita e FCF Margin (exibição) de {scope_choice}",
                    )

                with st.container(border=True):
                    st.subheader("Tabela trimestral auditável (SEC EDGAR)", anchor=False)
                    audit_df = sub.sort_values(
                        ["ano_calendario", "trimestre_calendario"], ascending=False
                    ).copy()
                    audit_df["Revenue_TTM_B"] = (audit_df["Revenue_TTM"] / 1e9).round(2)
                    audit_df["CFO_TTM_B"] = (audit_df["CFO_TTM"] / 1e9).round(2)
                    audit_df["CAPEX_total_TTM_B"] = (audit_df["CAPEX_total_TTM"] / 1e9).round(2)
                    audit_df["CAPEX_arrend_B"] = (audit_df["CAPEX_arrend_fin"] / 1e9).round(2)
                    audit_df["GrossProfit_TTM_B"] = (audit_df["GrossProfit_TTM"] / 1e9).round(2)
                    audit_df["OpIncome_TTM_B"] = (audit_df["OpIncome_TTM"] / 1e9).round(2)
                    audit_df["flag_derivado"] = audit_df["tem_derivado_trimestre"].map(
                        lambda x: "Sim (Classe B)" if bool(x) else "Reportado (Classe A)"
                    )

                    st.dataframe(
                        audit_df[
                            [
                                "periodo",
                                "filed_at",
                                "flag_derivado",
                                "Revenue_TTM_B",
                                "CFO_TTM_B",
                                "CAPEX_total_TTM_B",
                                "CAPEX_arrend_B",
                                "CAPEX_sobre_CFO",
                                "DA_sobre_Receita",
                                "FCF_Margin_Exibicao",
                                "GrossProfit_TTM_B",
                                "OpIncome_TTM_B",
                                "notas_derivacao",
                            ]
                        ],
                        hide_index=True,
                        column_config={
                            "periodo": st.column_config.TextColumn("Trimestre", pinned=True),
                            "filed_at": st.column_config.TextColumn("Publicado (filed)"),
                            "flag_derivado": st.column_config.TextColumn("Derivado"),
                            "Revenue_TTM_B": st.column_config.NumberColumn("Receita TTM ($B)", format="$%.1fB"),
                            "CFO_TTM_B": st.column_config.NumberColumn("CFO TTM ($B)", format="$%.1fB"),
                            "CAPEX_total_TTM_B": st.column_config.NumberColumn("CAPEX Total TTM ($B)", format="$%.1fB"),
                            "CAPEX_arrend_B": st.column_config.NumberColumn("Arrend. Fin. Q ($B)", format="$%.2fB"),
                            "CAPEX_sobre_CFO": st.column_config.NumberColumn("CAPEX / CFO", format="%.2fx"),
                            "DA_sobre_Receita": st.column_config.NumberColumn("D&A / Receita", format="percent"),
                            "FCF_Margin_Exibicao": st.column_config.NumberColumn("FCF Margin (exib.)", format="percent"),
                            "GrossProfit_TTM_B": st.column_config.NumberColumn("Lucro Bruto TTM ($B)", format="$%.1fB"),
                            "OpIncome_TTM_B": st.column_config.NumberColumn("OpIncome TTM ($B)", format="$%.1fB"),
                            "notas_derivacao": st.column_config.TextColumn("Notas de derivação"),
                        },
                        alt=f"Tabela trimestral auditável de métricas TTM, datas de publicação e flags de derivação para {scope_choice}",
                    )

# =============================================================================
# ABA 4: LEITURA & GLOSSÁRIO
# =============================================================================
with tab_leitura:
    if tab_leitura.open:
        _meta_df, series_df = cached_baskets_daily(db_key)
        summary_df = cached_baskets_summary(db_key)
        ttm_all = cached_hyperscalers_ttm(db_key)
        audit_info = cached_audit_diagnostics(db_key)

        readings = build_terminal_readings(
            {
                "status": status,
                "meta_cestas": _meta_df,
                "series_diarias": series_df,
                "baskets_summary": summary_df,
                "hyperscalers_ttm": ttm_all,
                "audit": audit_info,
            }
        )

        # ---------------------------------------------------------------------
        # TOPO: LEITURA ATUAL DO TERMINAL
        # ---------------------------------------------------------------------
        st.subheader("Leitura atual do terminal", anchor=False)
        st.caption(
            "Diagnóstico determinístico gerado diretamente da base SQLite local (sem LLM). "
            + readings["regra_r4_aviso"]
        )

        row1_left, row1_right = st.columns(2)

        with row1_left:
            with st.container(border=True, height="stretch"):
                st.markdown("**Liderança e atraso da cadeia (1M · 3M · 12M)**")
                st.caption("Top 2 e bottom 2 entre as 8 cestas centrais em retorno absoluto e relativo a RSP.")
                for bullet in readings["lideranca_cadeia"]["bullets"]:
                    st.markdown(f"- {bullet}")

        with row1_right:
            with st.container(border=True, height="stretch"):
                st.markdown("**Diagnóstico dos spreads-chave**")
                st.caption("Rotação de precificação entre elos da cadeia (janela principal: 3M).")
                for par in readings["spreads_chave"]["pares"]:
                    janelas = par["janelas"]
                    vals_txt = " · ".join(
                        f"{w}: {(janelas[w]['spread'] * 100.0):+.1f} p.p."
                        if (janelas.get(w) is not None and janelas[w].get("spread") is not None)
                        else f"{w}: N/A"
                        for w in ("1M", "3M", "12M")
                    )
                    if par["direcao"] == "positivo":
                        dir_badge = ":green-badge[Spread positivo]"
                    elif par["direcao"] == "negativo":
                        dir_badge = ":orange-badge[Spread negativo]"
                    else:
                        dir_badge = ":gray-badge[Sem direção]"
                    st.markdown(
                        f"- **{par['rotulo']}** {dir_badge} ({vals_txt}) — {par['direcao_label']}."
                    )
                st.info(
                    readings["spreads_chave"]["regra_r4_aviso"],
                    icon=":material/gavel:",
                )

        row2_left, row2_right = st.columns(2)

        with row2_left:
            with st.container(border=True, height="stretch"):
                st.markdown("**Raio-X de caixa Big4 (TTM)**")
                big4_data = readings["raio_x_big4"]
                big4_summary = big4_data.get("big4")
                if big4_summary is not None:
                    st.caption(
                        f"Último TTM válido: **{big4_summary['periodo']}** · "
                        f"Último `filed` SEC: **{big4_summary['filed_at'] or 'N/A'}** · "
                        "FCF Margin é apenas exibição (não entra em sinais)."
                    )
                for bullet in big4_data["bullets"]:
                    st.markdown(f"- {bullet}")

                emissores_map = big4_data.get("emissores") or {}
                if emissores_map:
                    em_rows = []
                    for tk, info in emissores_map.items():
                        flags_txt = []
                        if info["acima_1x"]:
                            flags_txt.append(":red-badge[>= 1.0x]")
                        if info["acelerando_capex_cfo"]:
                            flags_txt.append(":orange-badge[Acelerando]")
                        if not flags_txt:
                            flags_txt.append(":green-badge[Coberto por CFO]")
                        em_rows.append(
                            {
                                "Emissor": f"**{tk}** ({info['periodo']})",
                                "CAPEX TTM": _fmt_usd_bi(info["capex_total_ttm"]),
                                "CAPEX / CFO": _fmt_ratio_x(info["capex_sobre_cfo"]),
                                "Arrend. Fin.": _fmt_pct(info["peso_arrend_fin"], signed=False),
                                "D&A / Rec.": _fmt_pct(info["da_sobre_receita"], signed=False),
                                "Sinalização": " ".join(flags_txt),
                            }
                        )
                    st.table(
                        pd.DataFrame(em_rows),
                        border="horizontal",
                        hide_index=True,
                        alt="Resumo do último TTM de CAPEX, CAPEX sobre CFO, arrendamento financeiro e D&A sobre receita dos quatro hyperscalers",
                    )

                if big4_data["avisos"]:
                    st.warning(
                        "\n".join(f"- {aviso}" for aviso in big4_data["avisos"]),
                        title="Alertas de caixa e notas contábeis",
                    )

        with row2_right:
            with st.container(border=True, height="stretch"):
                st.markdown("**Auditoria e limitações visíveis**")
                st.caption("Estado da última coleta, cobertura de cestas, ABBNY, Stooq e lacunas conhecidas.")
                aud = readings["auditoria_limitacoes"]
                for bullet in aud["bullets"]:
                    st.markdown(f"- {bullet}")
                st.markdown("**Lacunas documentadas (v1.1)**")
                for lacuna in aud["lacunas_documentadas"]:
                    st.markdown(f"- {lacuna}")

        # ---------------------------------------------------------------------
        # MEIO: COMO INTERPRETAR CRUZAMENTOS (MATRIZ DE CENÁRIOS CAUSAIS)
        # ---------------------------------------------------------------------
        with st.container(border=True):
            st.subheader("Como interpretar cruzamentos", anchor=False)
            st.caption(
                "Guia prático de causalidade: todo padrão de preço (Camada A) exige confirmação "
                "na Camada B antes de sustentar ou falsear a tese."
            )
            scenarios_df = pd.DataFrame(
                [
                    {
                        "Padrão observado no terminal": f"**{row['id']}** · {row['padrao_observado']}",
                        "Leitura econômica provável": row["leitura_economica"],
                        "Armadilha / o que NÃO conclui sozinho": row["armadilha_nao_conclui"],
                        "O que confirmar na Camada B": row["confirmar_camada_b"],
                    }
                    for row in MATRIZ_CENARIOS_CAUSAIS
                ]
            )
            st.table(
                scenarios_df,
                border="horizontal",
                hide_index=True,
                alt="Matriz de seis cenários causais ligando padrões observados no terminal à leitura econômica, armadilhas e confirmações na Camada B",
            )

        # ---------------------------------------------------------------------
        # BASE: GLOSSÁRIO INTERATIVO
        # ---------------------------------------------------------------------
        with st.container(border=True):
            st.subheader("Glossário interativo", anchor=False)
            st.caption(
                "Consulte qualquer uma das 12 cestas, regras contábeis/métricas ou critérios "
                "F1–F5 e S1–S5 congelados no contrato v1.1."
            )

            selected_cat = st.segmented_control(
                "Filtrar categoria do glossário",
                options=list(GLOSSARIO_CATEGORIAS),
                default="Tudo",
                required=True,
                key="glossario_categoria",
            )
            search_query = st.text_input(
                "Buscar termo, cesta, métrica ou critério",
                placeholder="Ex.: CAPEX/CFO, RSP, F3, Q4 derivado, ORCL, vida útil...",
                key="glossario_busca",
            )

            cat_str = str(selected_cat or "Tudo")
            q_str = str(search_query or "")

            # Notas estruturais de contexto (tese e arquitetura de controles)
            if cat_str in ("Tudo", "Falseabilidade (F1–F5)") and not q_str.strip():
                regras_txt = " · ".join(
                    f"**{r['estado']}:** {r['regra']}" for r in REGRAS_LEITURA_TESE
                )
                st.info(
                    f"**Tese T (`thesis-v1`):** {ENUNCIADO_TESE}\n\n{regras_txt}",
                    title="Mapa da tese e regra de leitura agregada",
                )
            elif cat_str == "Cestas e Controles" and not q_str.strip():
                notas_txt = "\n".join(
                    f"- **{n['titulo']}:** {n['resumo']}" for n in NOTAS_ARQUITETURA_UNIVERSO
                )
                st.info(
                    notas_txt,
                    title="Arquitetura de controles, exclusões e Regra R4",
                )

            filtered_items = filter_glossary_entries(categoria=cat_str, query=q_str)
            st.caption(f"Exibindo **{len(filtered_items)}** item(ns) no glossário.")

            if not filtered_items:
                st.info(
                    "Nenhum termo corresponde ao filtro atual. Limpe a busca ou selecione `Tudo`.",
                    title="Sem resultados no glossário",
                )
            else:
                glossary_rows = [
                    {
                        "Item": f"**{item['titulo']}**\n\n`{item['subtitulo']}`",
                        "Status / Grupo": f":{item['badge_color']}-badge[{item['badge']}]",
                        "Definição e papel causal": item["definicao"],
                        "Notas, Camada B e MVP 1 vs. MVP 2": item["detalhe"],
                    }
                    for item in filtered_items
                ]
                st.table(
                    pd.DataFrame(glossary_rows),
                    border="horizontal",
                    hide_index=True,
                    alt="Glossário interativo filtrado por categoria e busca cobrindo cestas, controles, métricas contábeis, falseabilidade F1 a F5 e sinais compostos S1 a S5",
                )
