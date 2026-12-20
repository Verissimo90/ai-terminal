"""AI Terminal — Interface somente leitura (MVP 1 + Motor Determinístico MVP 2 + Camada Quant).

Regra rígida:
- Lê exclusivamente ``data/ai_terminal.db`` (modo read-only, ``PRAGMA query_only = ON``),
  nunca chama APIs externas nem LLM.
- ``FCF_MARGIN`` permanece isolado na aba de Hyperscalers (somente exibição).
- Organizado em 6 abas com guarda ``.open``: Scorecard & Tese, Cestas (Base 100),
  Força Relativa, Hyperscalers (CAPEX & Caixa), Leitura & Glossário e Quant & Regimes.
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
    get_quant_payloads,
    load_audit_diagnostics,
    load_baskets_daily,
    load_baskets_summary_and_rs,
    load_db_status,
    load_hyperscalers_ttm,
    load_mvp2_scorecard,
    load_mvp2_series,
)

st.set_page_config(
    page_title="AI Terminal — Monitoramento de tese (MVP 2)",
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

BASKET_DISPLAY_NAMES: dict[str, str] = {
    "SW_INCUMBENTES": "Software Tradicional",
    "SW_USAGE_BASED": "Software por Consumo",
    "CTRL_SEMIS_EX_CESTA": "Semis (Controle)",
    "CTRL_SP500_EW": "S&P 500 (Pesos Iguais)",
    "COMPUTE_FOUNDRY": "Chips de IA & Fundições",
    "MEMORIA_PACKAGING": "Memória & Empacotamento",
    "REDES_OPTICA": "Redes & Óptica",
    "HYPERSCALERS": "Hyperscalers",
    "ENERGIA_ELETRICA": "Energia Elétrica",
    "CIBERSEGURANCA": "Cibersegurança",
}

QUANT_SERIES_DISPLAY_NAMES: dict[str, str] = {
    "VOL_C": "Volatilidade (21d, anualizada)",
    "CORR_C": "Correlação entre Ativos (63d)",
}


def _display_basket(code: str | None) -> str:
    if code is None:
        return "N/A"
    key = str(code)
    return BASKET_DISPLAY_NAMES.get(key, key)


def _replace_basket_codes(text: str) -> str:
    out = str(text)
    for code, label in BASKET_DISPLAY_NAMES.items():
        out = out.replace(code, label)
    return out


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


@st.cache_data(ttl=60, show_spinner=False)
def cached_mvp2_scorecard(db_str: str, data_ref: str | None = None) -> dict[str, Any]:
    return load_mvp2_scorecard(db_str, data_ref=data_ref)


@st.cache_data(ttl=60, show_spinner=False)
def cached_mvp2_series(db_str: str) -> dict[str, pd.DataFrame]:
    return load_mvp2_series(db_str)


@st.cache_data(ttl=60, show_spinner=False)
def cached_quant_payloads(db_str: str) -> dict[str, Any]:
    return get_quant_payloads(db_str)


def _badge_veredito(estado: str) -> str:
    est = str(estado or "INCOMPLETO").upper()
    if est in ("DE_PE", "SUSTENTADA"):
        return f":green-badge[:material/check_circle: {est}]"
    if est == "ATRASOU":
        return f":orange-badge[:material/schedule: {est}]"
    if est == "FALHOU":
        return f":red-badge[:material/cancel: {est}]"
    return f":gray-badge[:material/help_outline: {est}]"


def _badge_pilar(estado: str) -> str:
    est = str(estado or "INCOMPLETO").upper()
    if est == "VERDE":
        return ":green-badge[:material/check_circle: VERDE]"
    if est == "AMARELO":
        return ":orange-badge[:material/warning: AMARELO]"
    if est == "VERMELHO":
        return ":red-badge[:material/error: VERMELHO]"
    return ":gray-badge[:material/help_outline: INCOMPLETO]"


def _badge_rule_state(estado: str) -> str:
    est = str(estado or "INCOMPLETO").upper()
    if est in ("ATIVADA", "SATISFEITA", "DISPARADO"):
        return f":red-badge[{est}]"
    if est == "ALERTA":
        return f":orange-badge[{est}]"
    if est == "CANDIDATO" or est.startswith("CANDIDATO_"):
        return f":blue-badge[{est}]"
    if est == "NORMAL":
        return ":green-badge[NORMAL]"
    return f":gray-badge[{est}]"


def _badge_in_sample(in_sample: int | None) -> str:
    if in_sample == 0:
        return ":blue-badge[:material/radar: PROSPECTIVO (fora da amostra)]"
    return ":orange-badge[:material/history: IN-SAMPLE (pré-corte thesis-v1)]"


def _badge_quant_regime(regime: str | None) -> str:
    reg = str(regime or "SEM_DADOS").upper()
    if reg == "ESTRESSE":
        return ":red-badge[:material/crisis_alert: ESTRESSE]"
    if reg == "DETERIORACAO":
        return ":red-badge[:material/trending_down: DETERIORACAO]"
    if reg == "ROTACAO_DISPERSAO":
        return ":orange-badge[:material/swap_horiz: ROTACAO_DISPERSAO]"
    if reg == "CONCENTRACAO":
        return ":orange-badge[:material/filter_center_focus: CONCENTRACAO]"
    if reg == "EXPANSAO":
        return ":green-badge[:material/trending_up: EXPANSAO]"
    return f":gray-badge[:material/help_outline: {reg}]"


def _badge_quant_ceiling(ceiling: str | None) -> str:
    c = str(ceiling or "N/A").upper()
    if c == "PLENA":
        return ":green-badge[:material/check_circle: PLENA]"
    if c == "REDUZIDA":
        return ":orange-badge[:material/remove_circle_outline: REDUZIDA]"
    if c == "DEFENSIVA":
        return ":orange-badge[:material/shield: DEFENSIVA]"
    if c == "SUSPENSA":
        return ":red-badge[:material/block: SUSPENSA]"
    return f":gray-badge[{c}]"


def _badge_quant_reliability(status_rel: str | None) -> str:
    st_r = str(status_rel or "PRE_VALIDACAO").upper()
    if st_r == "VALIDADO":
        return ":green-badge[:material/verified: VALIDADO]"
    if st_r == "VALIDACAO_PRELIMINAR":
        return ":blue-badge[:material/pending_actions: VALIDACAO_PRELIMINAR]"
    return ":orange-badge[:material/science: PRE_VALIDACAO]"


def _badge_quant_event_status(status_ev: str | None) -> str:
    st_e = str(status_ev or "AMOSTRA_INSUFICIENTE").upper()
    if st_e == "PASSOU":
        return ":green-badge[PASSOU]"
    if st_e == "NAO_PASSOU":
        return ":red-badge[NAO_PASSOU]"
    if st_e == "EM_ACUMULO":
        return ":blue-badge[EM_ACUMULO]"
    return ":gray-badge[AMOSTRA_INSUFICIENTE]"


def _fmt_num(val: float | None, decimals: int = 3) -> str:
    if val is None or pd.isna(val):
        return "N/A"
    return f"{float(val):.{decimals}f}"


def _fmt_pp(val: float | None) -> str:
    if val is None or pd.isna(val):
        return "N/A"
    return f"{float(val) * 100.0:+.1f} p.p."


def _format_pillar_kpis(pilar: dict[str, Any]) -> list[str]:
    pid = str(pilar.get("pilar_id") or "")
    det = pilar.get("detalhes") or {}
    lines: list[str] = []

    if pid == "P1":
        n_reg = int(det.get("n_registros") or 0)
        k_found = det.get("kpis_encontrados") or []
        lines.append(f"Benchmarks manuais carregados: **{n_reg}** ({', '.join(k_found) if k_found else 'nenhum'}).")
        if det.get("p1_1_subindo") is not None:
            lines.append(f"P1.1 horizonte: **{'em alta' if det['p1_1_subindo'] else 'estagnado'}**")
        if det.get("p1_2_caindo") is not None:
            lines.append(f"P1.2 inferência: **{'em queda' if det['p1_2_caindo'] else 'sem queda'}**")
    elif pid == "P2":
        lines.append(
            f"`P2.1` Big4 CAPEX/Rec: **{_fmt_pct(det.get('p2_1_big4_capex_rev'), signed=False)}** · "
            f"CAPEX YoY: **{_fmt_pct(det.get('p2_1_big4_capex_yoy'))}**"
        )
        ppi_m = det.get("p2_3_ppi_mes") or "N/A"
        lines.append(
            f"`P2.3` PPI Transformadores YoY ({ppi_m}): **{_fmt_pct(det.get('p2_3_ppi_yoy_ultimo'))}**"
        )
        dio_c = det.get("p2_4_dio_crescentes")
        lines.append(f"`P2.4` DIO_TTM crescentes: **{dio_c if dio_c is not None else 'N/A'}/4** · `F5`: **{det.get('f5_estado', 'N/A')}**")
        if det.get("p2_2_tsmc_yoy_ultimo") is not None:
            lines.append(f"`P2.2` TSMC mensal USD YoY: **{_fmt_pct(det.get('p2_2_tsmc_yoy_ultimo'))}**")
    elif pid == "P3":
        lines.append(
            f"`P3.2` Usage-Based YoY: **{_fmt_pct(det.get('p3_2_g_yoy'))}** · "
            f"Aceleração `a(t)`: **{_fmt_pp(det.get('p3_2_a_t'))}**"
        )
        now_d = det.get("p3_4_now") or {}
        crm_d = det.get("p3_4_crm") or {}
        if now_d or crm_d:
            lines.append(
                f"`P3.4` RPO YoY: NOW **{_fmt_pct(now_d.get('yoy'))}** · CRM **{_fmt_pct(crm_d.get('yoy'))}**"
            )
        lines.append(f"`F2`: **{det.get('f2_estado', 'N/A')}** · `F4`: **{det.get('f4_estado', 'N/A')}** (`P3.3` nunca trava)")
    elif pid == "P4":
        lines.append(
            f"`P4.1` Big4 CAPEX/CFO: **{_fmt_ratio_x(det.get('p4_1_big4'))}** · "
            f"`P4.4` Dívida/CAPEX: **{_fmt_pct(det.get('p4_4_big4'))}**"
        )
        lines.append(f"`F1`: **{det.get('f1_estado', 'N/A')}** · `F3`: **{det.get('f3_estado', 'N/A')}**")
        lines.append("Margem de Caixa Livre (FCF) isolada (somente exibição).")
    elif pid == "P5":
        p51 = det.get("p5_1_edgar") or {}
        for tk in ("CRWD", "PANW"):
            rec = p51.get(tk) or {}
            lines.append(
                f"`P5.1` {tk}: RPO YoY **{_fmt_pct(rec.get('rpo_yoy'))}** · "
                f"Rec. YoY **{_fmt_pct(rec.get('rev_yoy'))}**"
            )
    elif pid == "P6":
        if det.get("ifr_yoy") is not None:
            lines.append(
                f"`P6.1` IFR ({det.get('periodo_ultimo', 'N/A')}): **{_fmt_pct(det.get('ifr_yoy'))}**"
            )
        else:
            lines.append(f"`P6.1` registros anuais IFR: **{int(det.get('n_registros_ifr') or 0)}**")
        lines.append("Satélite · Camada A não alimenta pilar · Biotech `P6.3` adiada.")
    else:
        lines.append(str(det.get("motivo") or ""))
    return lines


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
    st.title("AI Terminal — Monitoramento de Tese", anchor=False)
    st.caption(
        f"Base local read-only · Último pregão: **{status.get('ultimo_pregao') or 'N/A'}** · "
        f"Último filing SEC: **{status.get('ultimo_filed_edgar') or 'N/A'}**"
    )

st.caption(
    "100% read-only sobre SQLite local (zero LLM, zero chamadas externas). "
    "Camada A (preço) é contexto descritivo e não alimenta estado de pilares; "
    "Margem de Caixa Livre (FCF) permanece isolada como somente exibição."
)

tab_scorecard, tab_cestas, tab_rs, tab_hyper, tab_leitura, tab_quant = st.tabs(
    [
        ":material/fact_check: Scorecard & Tese",
        ":material/show_chart: Cestas (Base 100)",
        ":material/compare_arrows: Força Relativa",
        ":material/account_balance: Hyperscalers (CAPEX & Caixa)",
        ":material/menu_book: Leitura & Glossário",
        ":material/analytics: Quant & Regimes",
    ],
    on_change="rerun",
    key="mvp1_tabs",
)

# =============================================================================
# ABA 1: SCORECARD & TESE (MOTOR DETERMINÍSTICO MVP 2)
# =============================================================================
with tab_scorecard:
    if tab_scorecard.open:
        scorecard = cached_mvp2_scorecard(db_key)
        available_refs = scorecard.get("available_data_refs") or []

        if len(available_refs) > 1:
            selected_ref = st.selectbox(
                "Data de referência da avaliação (data_ref)",
                options=available_refs,
                index=0,
                key="mvp2_data_ref_selector",
                help="Selecione qual snapshot histórico do motor determinístico MVP 2 auditar.",
            )
            if selected_ref and selected_ref != scorecard.get("data_ref"):
                scorecard = cached_mvp2_scorecard(db_key, str(selected_ref))

        if not scorecard.get("has_data"):
            st.warning(
                "O motor determinístico MVP 2 ainda não possui resultados persistidos nesta base local. "
                "Execute `python -m terminal.cli evaluate-mvp2 --db data/ai_terminal.db` para gerar "
                "os semáforos P1–P6, regras F1–F5, sinais compostos S1–S5 e séries de evidência.",
                title="Scorecard MVP 2 ainda não populado",
            )
        else:
            # -----------------------------------------------------------------
            # 1. TOPO — VEREDITO DA TESE & COBERTURA
            # -----------------------------------------------------------------
            tese_geral = scorecard.get("tese_geral") or {}
            tese_det = tese_geral.get("detalhes") or {}
            veredito_estado = str(tese_geral.get("estado") or "INCOMPLETO")
            periodo_ref = scorecard.get("periodo_referencia") or "N/A"
            data_ref_str = scorecard.get("data_ref") or "N/A"
            in_sample_flag = int(scorecard.get("in_sample", 1))
            in_sample_label = str(scorecard.get("in_sample_label") or "IN-SAMPLE")
            versao_tese = str(scorecard.get("versao_tese") or "thesis-v1")
            counts = scorecard.get("counts") or {}

            with st.container(border=True):
                with st.container(horizontal=True, vertical_alignment="center"):
                    st.subheader("Veredito da Tese & Cobertura", anchor=False)
                    st.markdown(f"{_badge_veredito(veredito_estado)} {_badge_in_sample(in_sample_flag)}")

                st.caption(
                    f"Período de referência: **{periodo_ref}** · `data_ref`: **{data_ref_str}** · "
                    f"Contrato: **`{versao_tese}`** · "
                    + (
                        "Recorte `in_sample = 1` (`data_ref <= 2026-12-19`, pré-corte `thesis-v1`)."
                        if in_sample_flag == 1
                        else "Recorte `in_sample = 0` (`PROSPECTIVO`, fora da amostra)."
                    )
                )
                if tese_det.get("motivo"):
                    st.markdown(f"**Diagnóstico:** {tese_det['motivo']}")

                with st.container(horizontal=True):
                    st.metric(
                        label="TESE_GERAL",
                        value=veredito_estado,
                        delta=in_sample_label,
                        delta_color="off",
                        border=True,
                        help="Veredito agregado de falseabilidade: FALHOU (>=2 entre F1–F3), ATRASOU (F3/F4/F5 isolada), INCOMPLETO ou DE_PE.",
                    )
                    st.metric(
                        label="Pilares completos",
                        value=f"{counts.get('pilares_completos', 0)}/{counts.get('pilares_total', 6)}",
                        delta=f"{counts.get('pilares_incompletos', 0)} aguardando manuais",
                        delta_color="off",
                        border=True,
                        help="Semáforos P1–P6 com cobertura_ok = 1 (trava anti-falso-Verde ativa).",
                    )
                    st.metric(
                        label="Regras F ativas",
                        value=f"{counts.get('regras_f_ativas', 0)}/{counts.get('regras_f_total', 5)}",
                        delta=f"{counts.get('regras_f_completas', 0)}/{counts.get('regras_f_total', 5)} cobertas",
                        delta_color="off",
                        border=True,
                        help="Condições F1–F5 em estado ATIVADA ou ALERTA.",
                    )
                    st.metric(
                        label="Sinais ativos",
                        value=f"{counts.get('sinais_ativos', 0)}/{counts.get('sinais_total', 6)}",
                        delta=f"{counts.get('sinais_disparados', 0)} disparado · {counts.get('sinais_alerta', 0)} alerta",
                        delta_color="off",
                        border=True,
                        help="Sinais compostos S1–S5 (incl. S5-E e S5-S) em DISPARADO, ALERTA ou CANDIDATO.",
                    )

            # -----------------------------------------------------------------
            # 2. GRID DE SEMÁFOROS DOS 6 PILARES (P1 a P6) — 3x2
            # -----------------------------------------------------------------
            st.subheader("Semáforos dos 6 Pilares (P1–P6)", anchor=False)
            st.caption(
                "Camada A nunca alimenta o estado de nenhum pilar. "
                "Trava anti-falso-Verde: pilares com `cobertura_ok = 0` permanecem `INCOMPLETO` com indicação do campo faltante."
            )
            pilares_list = scorecard.get("pilares") or []
            if pilares_list:
                for row_start in range(0, len(pilares_list), 3):
                    row_slice = pilares_list[row_start : row_start + 3]
                    cols = st.columns(3)
                    for idx_col, pilar in enumerate(row_slice):
                        det = pilar.get("detalhes") or {}
                        p_nome = str(det.get("nome") or pilar["pilar_id"])
                        missing_fields = pilar.get("inputs_faltantes") or []
                        with cols[idx_col]:
                            with st.container(border=True, height="stretch"):
                                st.markdown(f"**{pilar['pilar_id']} — {p_nome}**")
                                st.markdown(_badge_pilar(pilar["estado"]))
                                for kpi_line in _format_pillar_kpis(pilar):
                                    st.markdown(f"- {kpi_line}")
                                if int(pilar.get("cobertura_ok", 0)) == 0:
                                    missing_str = ", ".join(f"`{m}`" for m in missing_fields) if missing_fields else "`manual_inputs.yaml`"
                                    st.markdown(
                                        f":orange-badge[Falta em manual_inputs.yaml] {missing_str}"
                                    )

            # -----------------------------------------------------------------
            # 3. PAINEL DE FALSEABILIDADE (F1–F5) E SINAIS COMPOSTOS (S1–S5)
            # -----------------------------------------------------------------
            st.subheader("Falseabilidade (F1–F5) e Sinais Compostos (S1–S5)", anchor=False)

            fals_list = scorecard.get("falseabilidade") or []
            with st.container(border=True):
                st.markdown("**Condições de Falseabilidade (`F1`–`F5`)**")
                st.caption(
                    "Regras congeladas em `thesis_log.md` (`thesis-v1`). "
                    "`cobertura_ok = 0` força estado `INCOMPLETO` sem avaliar como satisfeita ou normal."
                )
                if fals_list:
                    fals_rows = []
                    for f in fals_list:
                        det = f.get("detalhes") or {}
                        trim_val = f.get("trimestres_consecutivos")
                        trim_txt = f"{trim_val} tri" if trim_val is not None else "—"
                        cov_badge = ":green-badge[OK]" if int(f.get("cobertura_ok", 0)) == 1 else ":orange-badge[Incompleto]"
                        extra_note = ""
                        if f["condicao_id"] == "F5":
                            dio_arm = det.get("braco_dio_ttm") or {}
                            if dio_arm.get("estado_braco"):
                                extra_note = f" · Braço DIO_TTM: **{dio_arm['estado_braco']}**"
                        fals_rows.append(
                            {
                                "Regra": f"**{f['condicao_id']}**",
                                "Estado": _badge_rule_state(f["estado"]),
                                "Persistência": trim_txt,
                                "Cobertura": cov_badge,
                                "Diagnóstico atual": f"{det.get('motivo') or ''}{extra_note}",
                            }
                        )
                    st.table(
                        pd.DataFrame(fals_rows),
                        border="horizontal",
                        hide_index=True,
                        alt="Tabela das cinco condições de falseabilidade F1 a F5 com estado, persistência em trimestres, cobertura e diagnóstico atual",
                    )

            sinais_list = scorecard.get("sinais") or []
            with st.container(border=True):
                st.markdown("**Sinais Compostos (`S1`–`S5`, incluindo `S5-E` e `S5-S`)**")
                st.caption(
                    "Exigem `>= 2` famílias convergentes, persistência de 2 observações e `cobertura_ok = 1`. "
                    "`S5-E` e `S5-S` têm teto máximo `ALERTA` e exibem sempre amostra `n` e IC 95% (Fisher). "
                    "Margem de Caixa Livre (FCF) nunca entra."
                )
                if sinais_list:
                    sig_rows = []
                    for s in sinais_list:
                        ev = s.get("evidencias") or {}
                        cov_badge = ":green-badge[OK]" if int(s.get("cobertura_ok", 0)) == 1 else ":orange-badge[Incompleto]"
                        n_amp = s.get("n_amostra")
                        ic_lo = s.get("ic_inferior")
                        ic_hi = s.get("ic_superior")
                        if ic_lo is not None and ic_hi is not None:
                            sample_txt = f"n = {n_amp} · IC 95% [{ic_lo:.3f}, {ic_hi:.3f}]"
                        elif n_amp is not None:
                            sample_txt = f"n = {n_amp}"
                        else:
                            sample_txt = "—"
                        sig_rows.append(
                            {
                                "Sinal": f"**{s['codigo']}** · {ev.get('nome') or s['sinal_id']}",
                                "Estado": _badge_rule_state(s["estado"]),
                                "Famílias": str(s.get("familias_convergentes", 0)),
                                "Persistência": f"{s.get('persistencia_obs', 0)} obs",
                                "Cobertura": cov_badge,
                                "Amostra & IC 95%": sample_txt,
                                "Resumo": str(ev.get("motivo") or ""),
                            }
                        )
                    st.table(
                        pd.DataFrame(sig_rows),
                        border="horizontal",
                        hide_index=True,
                        alt="Tabela dos sinais compostos S1 a S5 incluindo variantes S5-E e S5-S com estado, famílias convergentes, persistência, cobertura, amostra e IC 95%",
                    )

            # Expander: Evidências detalhadas e checklist priorizado de manual_inputs.yaml
            with st.expander(
                "Ver evidências e checklist de `manual_inputs.yaml`",
                expanded=False,
                icon=":material/checklist:",
            ):
                checklist = scorecard.get("manual_inputs_checklist") or []
                st.markdown("**Lista priorizada para destravar cada `INCOMPLETO` em `manual_inputs.yaml`**")
                if checklist:
                    chk_rows = [
                        {
                            "Prioridade": item["prioridade"],
                            "Campo em manual_inputs.yaml": f"`{item['input_key']}`",
                            "Itens destravados": ", ".join(f"`{x}`" for x in item["itens_bloqueados"]),
                            "Ação recomendada": item["descricao"],
                        }
                        for item in checklist
                    ]
                    st.table(
                        pd.DataFrame(chk_rows),
                        border="horizontal",
                        hide_index=True,
                        alt="Checklist priorizado de campos faltantes em manual_inputs.yaml e itens de tese, regras ou pilares destravados por cada campo",
                    )
                else:
                    st.success(
                        "Todos os campos obrigatórios de `manual_inputs.yaml` estão cobertos nesta avaliação.",
                        title="Cobertura manual completa",
                    )

                st.markdown("**Diagnóstico detalhado por regra (`F1`–`F5`)**")
                for f in fals_list:
                    det = f.get("detalhes") or {}
                    cid = f["condicao_id"]
                    st.markdown(f"- **{cid}** ({f['estado']}): {det.get('motivo') or ''}")
                    if cid == "F2":
                        aus = det.get("emissores_rpo_ausentes") or []
                        trim_eval = det.get("trimestres_avaliados") or []
                        quorum_lines = [
                            f"{q.get('periodo')}: desacelerando={q.get('desacelerando') or []}, ausentes={q.get('ausentes') or []}"
                            for q in trim_eval[:3]
                        ]
                        st.caption(
                            f"Quórum `F2` (exige >= 3/4 entre MSFT, AMZN, GOOGL, ORCL; ausentes: {', '.join(aus) or 'nenhum'}): "
                            + " | ".join(quorum_lines)
                        )
                    elif cid == "F5":
                        dio_arm = det.get("braco_dio_ttm") or {}
                        tsmc_arm = det.get("braco_tsmc_mensal") or {}
                        st.caption(
                            f"Braço `DIO_TTM`: **{dio_arm.get('estado_braco', 'N/A')}** "
                            f"({dio_arm.get('trimestres_consecutivos', 0)} tri consecutivos — {dio_arm.get('motivo', '')}) · "
                            f"Braço `TSMC mensal`: **{tsmc_arm.get('estado_braco', 'N/A')}** ({tsmc_arm.get('motivo', '')})"
                        )
                    elif cid == "F3":
                        trim_eval = det.get("trimestres_avaliados") or []
                        if trim_eval:
                            p41_map = trim_eval[0].get("p4_1_por_emissor") or {}
                            p41_fmt = ", ".join(
                                f"{k}: {_fmt_ratio_x(v)}" for k, v in p41_map.items()
                            )
                            st.caption(
                                f"Último trimestre `{trim_eval[0].get('periodo')}`: `P4.1` ({p41_fmt}) · "
                                f"`P4.4 Big4`: {_fmt_pct(trim_eval[0].get('p4_4_big4_atual'))}"
                            )

                st.markdown("**Evidências dos Sinais Compostos (`S1`–`S5`)**")
                for s in sinais_list:
                    ev = s.get("evidencias") or {}
                    extra = ""
                    if s["codigo"] == "S4" and ev.get("nota_estrangeiros_share_jusante"):
                        extra = f" · _{ev['nota_estrangeiros_share_jusante']}_"
                    elif s["sinal_id"] == "S5" and ev.get("observacao_atual"):
                        obs = ev["observacao_atual"]
                        extra = (
                            f" · `r_1T={obs.get('corr_1t')}`, `r_4T={obs.get('corr_4t_ref')}`, "
                            f"`z_spread={obs.get('z_spread')}`, `n={obs.get('n')}`, `IC95%={obs.get('ic_95')}`"
                        )
                    st.markdown(f"- **{s['codigo']}** ({s['estado']}): {ev.get('motivo') or ''}{extra}")

            # -----------------------------------------------------------------
            # 4. GRÁFICOS DE EVIDÊNCIA DO MVP 2 (ECHARTS)
            # -----------------------------------------------------------------
            st.subheader("Gráficos de Evidência do MVP 2", anchor=False)
            mvp2_series = cached_mvp2_series(db_key)
            dio_df = mvp2_series["dio"]
            ppi_df = mvp2_series["ppi"]
            p44_df = mvp2_series["p4_4"]
            share_df = mvp2_series["share_jusante"]
            p32_df = mvp2_series["p3_2"]

            # Bloco 4.1: Gargalos & Estoques (DIO_TTM + PPI Transformadores YoY)
            col_dio, col_ppi = st.columns(2)
            with col_dio:
                with st.container(border=True):
                    st.markdown("**Gargalos & Estoques — `DIO_TTM` dos 4 Semis (`P2.4`)**")
                    dio_mode = st.segmented_control(
                        "Métrica de estoque (P2.4)",
                        options=["DIO (dias)", "DIO YoY (%)"],
                        default="DIO (dias)",
                        required=True,
                        key="mvp2_dio_mode",
                    )
                    if dio_df.empty:
                        st.info("Sem série histórica de `DIO_TTM` carregada em `kpi_valores`.")
                    else:
                        val_col = "dio_ttm" if dio_mode == "DIO (dias)" else "dio_ttm_yoy"
                        dio_piv = (
                            dio_df.pivot(index="periodo", columns="entidade", values=val_col)
                            .reset_index()
                        )
                        dio_piv["_sk"] = dio_piv["periodo"].map(
                            lambda p: (int(p[:4]), int(p[5])) if len(str(p)) == 6 else (0, 0)
                        )
                        dio_piv = dio_piv.sort_values("_sk").drop(columns=["_sk"]).reset_index(drop=True)
                        dio_tickers = [t for t in ("NVDA", "AMD", "MU", "AVGO") if t in dio_piv.columns]
                        if dio_mode == "DIO (dias)":
                            dio_piv[dio_tickers] = dio_piv[dio_tickers].round(1)
                            v_fmt = "%.1f dias"
                            y_fmt = "%.0f"
                        else:
                            dio_piv[dio_tickers] = dio_piv[dio_tickers].round(4)
                            v_fmt = "percent"
                            y_fmt = "percent"

                        dio_series_cfg = []
                        for idx_t, tk in enumerate(dio_tickers):
                            s_item: dict[str, Any] = {
                                "type": "line",
                                "name": tk,
                                "showSymbol": True,
                                "symbolSize": 5,
                                "encode": {"x": "periodo", "y": tk},
                            }
                            if idx_t == 0 and dio_mode == "DIO YoY (%)":
                                s_item["markLine"] = {
                                    "silent": True,
                                    "symbol": "none",
                                    "label": {"formatter": "0%"},
                                    "data": [{"yAxis": 0.0}],
                                }
                            dio_series_cfg.append(s_item)

                        st.echarts_chart(
                            {
                                "legend": {"top": 0},
                                "tooltip": {"trigger": "axis", "valueFormatter": v_fmt},
                                "grid": {"left": 54, "right": 20, "top": 36, "bottom": 36},
                                "dataset": {"source": dio_piv[["periodo", *dio_tickers]]},
                                "xAxis": {"type": "category"},
                                "yAxis": {"type": "value", "scale": True, "axisLabel": {"formatter": y_fmt}},
                                "series": dio_series_cfg,
                            },
                            height=330,
                            key="mvp2_dio_chart",
                            alt=f"Evolução trimestral de {dio_mode} para NVDA, AMD, MU e AVGO no braço de estoques de F5",
                        )

            with col_ppi:
                with st.container(border=True):
                    st.markdown("**Gargalo Elétrico — `PPI_TRANSFORMADORES` (`PCU335311335311`)**")
                    st.caption("Variação YoY (%) no eixo esquerdo e nível do índice BLS/FRED no eixo direito.")
                    if ppi_df.empty:
                        st.info("Sem observações de `PPI_TRANSFORMADORES` em `macro_series` / `kpi_valores`.")
                    else:
                        ppi_plot = ppi_df[["mes", "yoy", "nivel"]].copy()
                        ppi_plot["yoy"] = ppi_plot["yoy"].round(4)
                        ppi_plot["nivel"] = ppi_plot["nivel"].round(2)
                        st.echarts_chart(
                            {
                                "legend": {"top": 0},
                                "tooltip": {"trigger": "axis"},
                                "grid": {"left": 54, "right": 56, "top": 36, "bottom": 52},
                                "dataset": {"source": ppi_plot},
                                "xAxis": {"type": "category"},
                                "yAxis": [
                                    {"type": "value", "name": "YoY", "axisLabel": {"formatter": "percent"}},
                                    {"type": "value", "name": "Nível", "scale": True, "splitLine": {"show": False}},
                                ],
                                "dataZoom": [
                                    {"type": "inside"},
                                    {"type": "slider", "height": 18, "bottom": 8},
                                ],
                                "series": [
                                    {
                                        "type": "bar",
                                        "name": "PPI YoY (%)",
                                        "yAxisIndex": 0,
                                        "tooltip": {"valueFormatter": "percent"},
                                        "encode": {"x": "mes", "y": "yoy"},
                                        "markLine": {
                                            "silent": True,
                                            "symbol": "none",
                                            "label": {"formatter": "0%"},
                                            "data": [{"yAxis": 0.0}],
                                        },
                                    },
                                    {
                                        "type": "line",
                                        "name": "Nível PPI",
                                        "yAxisIndex": 1,
                                        "showSymbol": False,
                                        "lineStyle": {"type": "dashed", "width": 2},
                                        "tooltip": {"valueFormatter": "%.1f"},
                                        "encode": {"x": "mes", "y": "nivel"},
                                    },
                                ],
                            },
                            height=330,
                            key="mvp2_ppi_chart",
                            alt="Evolução mensal do PPI de transformadores PCU335311335311 em variação YoY percentual e nível do índice",
                        )

            # Bloco 4.2: Dívida vs. CAPEX (P4.4)
            with st.container(border=True):
                st.markdown("**Dívida vs. CAPEX — `P4.4` (Emissão Líquida de Dívida / `CAPEX_total_TTM`)**")
                st.caption(
                    "Braço de financiamento externo de `F3`: valores positivos e crescentes indicam maior dependência "
                    "de emissão líquida de dívida para financiar o ciclo de CAPEX dos Big4."
                )
                if p44_df.empty:
                    st.info("Sem série histórica de `P4.4` em `kpi_valores`.")
                else:
                    p44_piv = p44_df.pivot(index="periodo", columns="entidade", values="p4_4").reset_index()
                    p44_piv["_sk"] = p44_piv["periodo"].map(
                        lambda p: (int(p[:4]), int(p[5])) if len(str(p)) == 6 else (0, 0)
                    )
                    p44_piv = p44_piv.sort_values("_sk").drop(columns=["_sk"]).reset_index(drop=True)
                    p44_ents = [e for e in ("BIG4", "MSFT", "AMZN", "GOOGL", "META") if e in p44_piv.columns]
                    p44_piv[p44_ents] = p44_piv[p44_ents].round(4)

                    p44_series_cfg = []
                    for idx_e, ent in enumerate(p44_ents):
                        is_big4 = ent == "BIG4"
                        s_cfg: dict[str, Any] = {
                            "type": "line",
                            "name": "Big4 Consolidado" if is_big4 else ent,
                            "showSymbol": is_big4,
                            "symbolSize": 6 if is_big4 else 4,
                            "lineStyle": {"width": 3.0 if is_big4 else 1.6, "type": "solid" if is_big4 else "dashed"},
                            "encode": {"x": "periodo", "y": ent},
                        }
                        if idx_e == 0:
                            s_cfg["markLine"] = {
                                "silent": True,
                                "symbol": "none",
                                "label": {"formatter": "0% (neutro)"},
                                "data": [{"yAxis": 0.0}],
                            }
                        p44_series_cfg.append(s_cfg)

                    st.echarts_chart(
                        {
                            "legend": {"top": 0},
                            "tooltip": {"trigger": "axis", "valueFormatter": "percent"},
                            "grid": {"left": 56, "right": 24, "top": 36, "bottom": 36},
                            "dataset": {"source": p44_piv[["periodo", *p44_ents]]},
                            "xAxis": {"type": "category"},
                            "yAxis": {"type": "value", "axisLabel": {"formatter": "percent"}},
                            "series": p44_series_cfg,
                        },
                        height=320,
                        key="mvp2_p44_chart",
                        alt="Evolução trimestral de P4.4 emissão líquida de dívida sobre CAPEX total TTM para Big4 consolidado e emissores individuais",
                    )

            # Bloco 4.3: Rotação de Valor (S4 Share_jusante / P3.2)
            col_sh, col_p32 = st.columns(2)
            with col_sh:
                with st.container(border=True):
                    st.markdown("**Rotação de Valor (`S4`) — `SHARE_JUSANTE` (`GrossProfit_TTM`)**")
                    if share_df.empty:
                        st.info("Sem série histórica de `SHARE_JUSANTE` em `kpi_valores`.")
                    else:
                        last_note = str(share_df["nota_estrangeiros"].iloc[-1] or "")
                        st.caption(
                            "Participação de jusante no Lucro Bruto GAAP TTM (excluindo hyperscalers, Estendida e VST). "
                            + last_note
                        )
                        sh_plot = share_df[["periodo", "share_jusante", "share_jusante_constante_t"]].copy()
                        sh_plot["share_jusante"] = sh_plot["share_jusante"].round(4)
                        sh_plot["share_jusante_constante_t"] = sh_plot["share_jusante_constante_t"].round(4)
                        st.echarts_chart(
                            {
                                "legend": {"top": 0},
                                "tooltip": {"trigger": "axis", "valueFormatter": "percent"},
                                "grid": {"left": 54, "right": 20, "top": 36, "bottom": 36},
                                "dataset": {"source": sh_plot},
                                "xAxis": {"type": "category"},
                                "yAxis": {"type": "value", "scale": True, "axisLabel": {"formatter": "percent"}},
                                "series": [
                                    {
                                        "type": "line",
                                        "name": "Share Jusante (GrossProfit TTM)",
                                        "showSymbol": True,
                                        "symbolSize": 5,
                                        "areaStyle": {"opacity": 0.12},
                                        "encode": {"x": "periodo", "y": "share_jusante"},
                                    },
                                    {
                                        "type": "line",
                                        "name": "Universo constante (t vs t-1)",
                                        "showSymbol": False,
                                        "lineStyle": {"type": "dashed", "width": 1.6},
                                        "encode": {"x": "periodo", "y": "share_jusante_constante_t"},
                                    },
                                ],
                            },
                            height=320,
                            key="mvp2_share_jusante_chart",
                            alt="Evolução trimestral da participação de jusante no Lucro Bruto GAAP TTM excluindo hyperscalers",
                        )

            with col_p32:
                with st.container(border=True):
                    st.markdown("**Consumo Usage-Based (`P3.2`) — Mediana YoY e Aceleração `a(t)`**")
                    st.caption(
                        "Mediana YoY de receita (`SNOW`, `DDOG`, `MDB`, `NET`) e aceleração `a(t) = g(t) − g(t−1)` em pontos percentuais."
                    )
                    if p32_df.empty:
                        st.info("Sem série histórica de `P3.2` em `kpi_valores`.")
                    else:
                        p32_plot = p32_df[["periodo", "g_yoy_mediana", "aceleracao_a_t"]].copy()
                        p32_plot["g_yoy_mediana"] = p32_plot["g_yoy_mediana"].round(4)
                        p32_plot["aceleracao_a_t"] = p32_plot["aceleracao_a_t"].round(4)
                        st.echarts_chart(
                            {
                                "legend": {"top": 0},
                                "tooltip": {"trigger": "axis", "valueFormatter": "percent"},
                                "grid": {"left": 54, "right": 54, "top": 36, "bottom": 36},
                                "dataset": {"source": p32_plot},
                                "xAxis": {"type": "category"},
                                "yAxis": [
                                    {"type": "value", "name": "YoY", "axisLabel": {"formatter": "percent"}},
                                    {"type": "value", "name": "a(t)", "axisLabel": {"formatter": "percent"}, "splitLine": {"show": False}},
                                ],
                                "series": [
                                    {
                                        "type": "line",
                                        "name": "Mediana YoY (P3.2)",
                                        "yAxisIndex": 0,
                                        "showSymbol": True,
                                        "symbolSize": 5,
                                        "encode": {"x": "periodo", "y": "g_yoy_mediana"},
                                    },
                                    {
                                        "type": "bar",
                                        "name": "Aceleração a(t)",
                                        "yAxisIndex": 1,
                                        "encode": {"x": "periodo", "y": "aceleracao_a_t"},
                                        "markLine": {
                                            "silent": True,
                                            "symbol": "none",
                                            "label": {"formatter": "0 p.p."},
                                            "data": [{"yAxis": 0.0}],
                                        },
                                    },
                                ],
                            },
                            height=320,
                            key="mvp2_p32_chart",
                            alt="Evolução trimestral da mediana YoY e aceleração a(t) do software usage-based SNOW, DDOG, MDB e NET",
                        )

# =============================================================================
# ABA 2: CESTAS (BASE 100)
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
                            "name": _display_basket(code),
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
                            f"nos grupos {', '.join(GROUP_LABELS.get(g, g) for g in active_groups)}"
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
                    table_cestas["cesta_codigo"] = table_cestas["cesta_codigo"].map(_display_basket)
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
# ABA 3: FORÇA RELATIVA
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
            sw_usage_lbl = _display_basket("SW_USAGE_BASED")
            compute_lbl = _display_basket("COMPUTE_FOUNDRY")
            sw_incumb_lbl = _display_basket("SW_INCUMBENTES")
            ctrl_sp500_lbl = _display_basket("CTRL_SP500_EW")
            ctrl_semis_lbl = _display_basket("CTRL_SEMIS_EX_CESTA")
            with st.container(horizontal=True):
                s_uc_df = compute_basket_spread_series(series_df, "SW_USAGE_BASED", "COMPUTE_FOUNDRY")
                if sp_usage_compute is not None:
                    uc_dir = "Jusante à frente" if sp_usage_compute["spread"] >= 0 else "Montante à frente"
                    st.metric(
                        label=f"{sw_usage_lbl} vs. {compute_lbl} ({window_sel})",
                        value=_fmt_pct(sp_usage_compute["spread"]),
                        delta=f"RS {sp_usage_compute['rs_ratio']:.2f}x · {uc_dir}",
                        delta_color="normal" if sp_usage_compute["spread"] >= 0 else "inverse",
                        chart_data=s_uc_df["ratio_base100"].tolist() if not s_uc_df.empty else None,
                        chart_type="line",
                        border=True,
                        help=(
                            f"Excesso de retorno da cesta {sw_usage_lbl} sobre {compute_lbl}. "
                            "Sinaliza rotação de captura de valor de montante para jusante."
                        ),
                    )
                else:
                    st.metric(
                        label=f"{sw_usage_lbl} vs. {compute_lbl} ({window_sel})",
                        value="N/A",
                        border=True,
                    )

                s_ui_df = compute_basket_spread_series(series_df, "SW_USAGE_BASED", "SW_INCUMBENTES")
                if sp_usage_incumb is not None:
                    ui_dir = (
                        f"{sw_usage_lbl} à frente"
                        if sp_usage_incumb["spread"] >= 0
                        else f"{sw_incumb_lbl} à frente"
                    )
                    st.metric(
                        label=f"{sw_usage_lbl} vs. {sw_incumb_lbl} ({window_sel})",
                        value=_fmt_pct(sp_usage_incumb["spread"]),
                        delta=f"RS {sp_usage_incumb['rs_ratio']:.2f}x · {ui_dir}",
                        delta_color="normal" if sp_usage_incumb["spread"] >= 0 else "inverse",
                        chart_data=s_ui_df["ratio_base100"].tolist() if not s_ui_df.empty else None,
                        chart_type="line",
                        border=True,
                        help=(
                            f"Excesso de retorno de {sw_usage_lbl} (SNOW, DDOG, MDB, NET) "
                            f"sobre {sw_incumb_lbl} (NOW, CRM)."
                        ),
                    )
                else:
                    st.metric(
                        label=f"{sw_usage_lbl} vs. {sw_incumb_lbl} ({window_sel})",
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
            bar_df["cesta_label"] = bar_df["cesta_codigo"].map(_display_basket)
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
                            "grid": {"left": 180, "right": 24, "top": 36, "bottom": 32},
                            "dataset": {
                                "source": bar_df[["cesta_label", "vs_CTRL_SP500_EW", "vs_CTRL_SEMIS_EX_CESTA"]]
                            },
                            "xAxis": {"type": "value", "axisLabel": {"formatter": "percent"}},
                            "yAxis": {"type": "category"},
                            "series": [
                                {
                                    "type": "bar",
                                    "name": f"vs. {ctrl_sp500_lbl}",
                                    "encode": {"x": "vs_CTRL_SP500_EW", "y": "cesta_label"},
                                },
                                {
                                    "type": "bar",
                                    "name": f"vs. {ctrl_semis_lbl}",
                                    "encode": {"x": "vs_CTRL_SEMIS_EX_CESTA", "y": "cesta_label"},
                                },
                            ],
                        },
                        height=chart_h,
                        key="rs_bar_controls_chart",
                        alt=(
                            f"Excesso de retorno em {window_sel} das cestas contra {ctrl_sp500_lbl} e "
                            f"{ctrl_semis_lbl}"
                        ),
                    )

            with col_right:
                with st.container(border=True):
                    st.subheader("Trajetória dos spreads de causalidade (Base 100)", anchor=False)
                    st.caption(
                        f"Razão diária relativa normalizada em 100 no início da série "
                        f"(acima de 100 favorece {sw_usage_lbl})."
                    )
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
                                        "name": f"{sw_usage_lbl} / {compute_lbl}",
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
                                        "name": f"{sw_usage_lbl} / {sw_incumb_lbl}",
                                        "showSymbol": False,
                                        "encode": {"x": "data_pregao", "y": "Usage_vs_Incumbentes"},
                                    },
                                ],
                            },
                            height=chart_h,
                            key="rs_spreads_line_chart",
                            alt=(
                                f"Evolução relativa em base 100 de {sw_usage_lbl} contra {compute_lbl} "
                                f"e contra {sw_incumb_lbl}"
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
                rs_table["cesta_codigo"] = rs_table["cesta_codigo"].map(_display_basket)
                st.dataframe(
                    rs_table,
                    hide_index=True,
                    column_config={
                        "cesta_codigo": st.column_config.TextColumn("Cesta", pinned=True),
                        "grupo": st.column_config.TextColumn("Grupo"),
                        "ret_1m": st.column_config.NumberColumn("Ret 1M", format="percent"),
                        "spread_sp500_1m": st.column_config.NumberColumn("vs S&P 500 1M", format="percent"),
                        "spread_semis_1m": st.column_config.NumberColumn("vs Semis 1M", format="percent"),
                        "ret_3m": st.column_config.NumberColumn("Ret 3M", format="percent"),
                        "spread_sp500_3m": st.column_config.NumberColumn("vs S&P 500 3M", format="percent"),
                        "spread_semis_3m": st.column_config.NumberColumn("vs Semis 3M", format="percent"),
                        "ret_12m": st.column_config.NumberColumn("Ret 12M", format="percent"),
                        "spread_sp500_12m": st.column_config.NumberColumn("vs S&P 500 12M", format="percent"),
                        "spread_semis_12m": st.column_config.NumberColumn("vs Semis 12M", format="percent"),
                    },
                    alt=f"Matriz de retornos e excessos de retorno contra {ctrl_sp500_lbl} e {ctrl_semis_lbl} em 1M, 3M e 12M",
                )

# =============================================================================
# ABA 4: HYPERSCALERS (CAPEX & CAIXA)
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
                    else "Abaixo de 1.0x (coberto pelo caixa)"
                )

                capex_delta_txt = None
                if prev_row is not None and prev_row["CAPEX_total_TTM"] and latest["CAPEX_total_TTM"]:
                    qoq = (latest["CAPEX_total_TTM"] / prev_row["CAPEX_total_TTM"]) - 1.0
                    capex_delta_txt = f"{qoq:+.1%} QoQ"

                with st.container(horizontal=True):
                    st.metric(
                        label="Investimento (CAPEX 12m)",
                        value=_fmt_usd_bi(latest["CAPEX_total_TTM"]),
                        delta=capex_delta_txt,
                        delta_color="off",
                        chart_data=(valid_core["CAPEX_total_TTM"] / 1e9).dropna().tolist(),
                        chart_type="line",
                        border=True,
                        help="Soma móvel de 4 trimestres calendário de CAPEX de caixa + arrendamento financeiro (Classe B).",
                    )
                    st.metric(
                        label="CAPEX / Caixa Operacional (12m)",
                        value=_fmt_ratio_x(capex_cfo_val),
                        delta=capex_cfo_status,
                        delta_color="inverse" if (capex_cfo_val is not None and not pd.isna(capex_cfo_val) and capex_cfo_val > 1.0) else "normal",
                        chart_data=valid_core["CAPEX_sobre_CFO"].dropna().tolist(),
                        chart_type="line",
                        border=True,
                        help="P4.1: Razão CAPEX / Caixa Operacional (12m). Valor > 1.0x indica gasto acima da geração operacional de caixa.",
                    )
                    st.metric(
                        label="Depreciação / Receita (12m)",
                        value=_fmt_pct(latest["DA_sobre_Receita"], signed=False),
                        delta="P4.3 (Classe B)",
                        delta_color="off",
                        chart_data=sub["DA_sobre_Receita"].dropna().tolist(),
                        chart_type="line",
                        border=True,
                        help="P4.3: Depreciação & Amortização / Receita (12m). Reflete o impacto defasado do ciclo de CAPEX sobre a DRE.",
                    )
                    st.metric(
                        label="Margem de Caixa Livre (FCF)",
                        value=_fmt_pct(latest["FCF_Margin_Exibicao"], signed=False),
                        delta="Somente exibição · Não entra em sinais",
                        delta_color="off",
                        chart_data=valid_core["FCF_Margin_Exibicao"].dropna().tolist(),
                        chart_type="line",
                        border=True,
                        help=(
                            "Métrica estritamente de exibição: (Caixa Operacional − CAPEX) / Receita (últimos 12 meses). "
                            "Excluída dos sinais compostos para evitar dupla contagem com CAPEX / Caixa Operacional."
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
                        st.subheader("Investimento (CAPEX 12m) vs. Caixa Operacional (US$ Bi)", anchor=False)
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
                                        "name": "Investimento (CAPEX 12m)",
                                        "encode": {"x": "periodo", "y": "CAPEX_total_TTM_B"},
                                    },
                                    {
                                        "type": "line",
                                        "name": "Caixa Operacional (12m)",
                                        "showSymbol": True,
                                        "symbolSize": 5,
                                        "encode": {"x": "periodo", "y": "CFO_TTM_B"},
                                    },
                                    {
                                        "type": "line",
                                        "name": "CAPEX Arrend. Fin. (12m)",
                                        "showSymbol": False,
                                        "lineStyle": {"type": "dashed", "width": 1.6},
                                        "encode": {"x": "periodo", "y": "CAPEX_arrend_TTM_B"},
                                    },
                                ],
                            },
                            height=340,
                            key=f"hyper_capex_cfo_abs_{ent_code}",
                            alt=f"Evolução trimestral (12m) de Investimento (CAPEX 12m) e Caixa Operacional em bilhões de dólares para {scope_choice}",
                        )

                with c2:
                    with st.container(border=True):
                        st.subheader("CAPEX / Caixa Operacional (12m) (linha de referência em 1.0x)", anchor=False)
                        st.caption("Acima de 1.0x indica que o investimento total excede o fluxo de caixa operacional.")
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
                                        "name": "CAPEX / Caixa Operacional (12m)",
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
                            alt=f"Evolução da razão CAPEX / Caixa Operacional (12m) de {scope_choice} com linha de referência em 1.0x",
                        )

                with st.container(border=True):
                    st.subheader("Depreciação / Receita (12m) e Margem de Caixa Livre (FCF)", anchor=False)
                    da_missing = int(sub["DA_sobre_Receita"].isna().sum())
                    da_note = (
                        f" Nota: {da_missing} trimestres iniciais sem D&A padrão na base da SEC "
                        "(MSFT pré-2024Q3 e GOOGL pré-2023Q1 usavam tags próprias)."
                        if da_missing > 0
                        else ""
                    )
                    st.caption(
                        "Margem de Caixa Livre = (Caixa Operacional − CAPEX) / Receita (últimos 12 meses), "
                        "exibida apenas como contexto."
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
                                    "name": "Depreciação / Receita (12m)",
                                    "showSymbol": True,
                                    "symbolSize": 5,
                                    "encode": {"x": "periodo", "y": "DA_sobre_Receita"},
                                },
                                {
                                    "type": "line",
                                    "name": "Margem de Caixa Livre (FCF · somente exibição)",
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
                        alt=f"Evolução trimestral (12m) de Depreciação / Receita (12m) e Margem de Caixa Livre (FCF, somente exibição) de {scope_choice}",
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
                            "Revenue_TTM_B": st.column_config.NumberColumn("Receita 12m ($B)", format="$%.1fB"),
                            "CFO_TTM_B": st.column_config.NumberColumn("Caixa Operacional 12m ($B)", format="$%.1fB"),
                            "CAPEX_total_TTM_B": st.column_config.NumberColumn("Investimento (CAPEX 12m) ($B)", format="$%.1fB"),
                            "CAPEX_arrend_B": st.column_config.NumberColumn("Arrend. Fin. Q ($B)", format="$%.2fB"),
                            "CAPEX_sobre_CFO": st.column_config.NumberColumn("CAPEX / Caixa Operacional (12m)", format="%.2fx"),
                            "DA_sobre_Receita": st.column_config.NumberColumn("Depreciação / Receita (12m)", format="percent"),
                            "FCF_Margin_Exibicao": st.column_config.NumberColumn("Margem de Caixa Livre (FCF · exib.)", format="percent"),
                            "GrossProfit_TTM_B": st.column_config.NumberColumn("Lucro Bruto 12m ($B)", format="$%.1fB"),
                            "OpIncome_TTM_B": st.column_config.NumberColumn("Lucro Operacional 12m ($B)", format="$%.1fB"),
                            "notas_derivacao": st.column_config.TextColumn("Notas de derivação"),
                        },
                        alt=f"Tabela trimestral auditável de métricas 12m, datas de publicação e flags de derivação para {scope_choice}",
                    )

# =============================================================================
# ABA 5: LEITURA & GLOSSÁRIO
# =============================================================================
with tab_leitura:
    if tab_leitura.open:
        _meta_df, series_df = cached_baskets_daily(db_key)
        summary_df = cached_baskets_summary(db_key)
        ttm_all = cached_hyperscalers_ttm(db_key)
        audit_info = cached_audit_diagnostics(db_key)
        mvp2_sc = cached_mvp2_scorecard(db_key)

        readings = build_terminal_readings(
            {
                "status": status,
                "meta_cestas": _meta_df,
                "series_diarias": series_df,
                "baskets_summary": summary_df,
                "hyperscalers_ttm": ttm_all,
                "audit": audit_info,
                "mvp2_scorecard": mvp2_sc,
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

        mvp2_exec = readings["motor_mvp2"]
        with st.container(border=True):
            if mvp2_exec.get("disponivel"):
                with st.container(horizontal=True, vertical_alignment="center"):
                    st.markdown("**Resumo executivo do Motor MVP 2**")
                    st.markdown(
                        f"{_badge_veredito(mvp2_exec['veredito'])} "
                        f"{_badge_in_sample(mvp2_exec['in_sample'])}"
                    )
                st.caption(
                    f"Período: **{mvp2_exec['periodo_referencia']}** · "
                    f"`data_ref`: **{mvp2_exec['data_ref']}** · "
                    "Estados reais de `TESE_GERAL`, `F1`–`F5`, `S1`–`S5` e top 3 pendências manuais."
                )
                for bullet in mvp2_exec["bullets"]:
                    st.markdown(f"- {bullet}")
            else:
                st.markdown("**Resumo executivo do Motor MVP 2**")
                st.info(
                    mvp2_exec["bullets"][0],
                    title="Motor MVP 2 ainda não executado",
                )

        row1_left, row1_right = st.columns(2)

        with row1_left:
            with st.container(border=True, height="stretch"):
                st.markdown("**Liderança e atraso da cadeia (1M · 3M · 12M)**")
                st.caption("Top 2 e bottom 2 entre as 8 cestas centrais em retorno absoluto e relativo a S&P 500 (Pesos Iguais).")
                for bullet in readings["lideranca_cadeia"]["bullets"]:
                    st.markdown(f"- {_replace_basket_codes(bullet)}")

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
                        f"- **{_replace_basket_codes(par['rotulo'])}** {dir_badge} ({vals_txt}) — "
                        f"{_replace_basket_codes(par['direcao_label'])}."
                    )
                st.info(
                    readings["spreads_chave"]["regra_r4_aviso"],
                    icon=":material/gavel:",
                )

        row2_left, row2_right = st.columns(2)

        with row2_left:
            with st.container(border=True, height="stretch"):
                st.markdown("**Raio-X de caixa Big4 (12m)**")
                big4_data = readings["raio_x_big4"]
                big4_summary = big4_data.get("big4")
                if big4_summary is not None:
                    st.caption(
                        f"Último 12m válido: **{big4_summary['periodo']}** · "
                        f"Último `filed` SEC: **{big4_summary['filed_at'] or 'N/A'}** · "
                        "Margem de Caixa Livre (FCF) é apenas exibição (não entra em sinais)."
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
                            flags_txt.append(":green-badge[Coberto pelo caixa]")
                        em_rows.append(
                            {
                                "Emissor": f"**{tk}** ({info['periodo']})",
                                "Investimento (CAPEX 12m)": _fmt_usd_bi(info["capex_total_ttm"]),
                                "CAPEX / Caixa Operacional (12m)": _fmt_ratio_x(info["capex_sobre_cfo"]),
                                "Arrend. Fin.": _fmt_pct(info["peso_arrend_fin"], signed=False),
                                "Depreciação / Receita (12m)": _fmt_pct(info["da_sobre_receita"], signed=False),
                                "Sinalização": " ".join(flags_txt),
                            }
                        )
                    st.table(
                        pd.DataFrame(em_rows),
                        border="horizontal",
                        hide_index=True,
                        alt="Resumo dos últimos 12m de Investimento (CAPEX 12m), CAPEX / Caixa Operacional (12m), arrendamento financeiro e Depreciação / Receita (12m) dos quatro hyperscalers",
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
                    st.markdown(f"- {_replace_basket_codes(bullet)}")
                st.markdown("**Lacunas documentadas (v1.1)**")
                for lacuna in aud["lacunas_documentadas"]:
                    st.markdown(f"- {_replace_basket_codes(lacuna)}")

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
                        "Notas, Camada B e cobertura atual": item["detalhe"],
                    }
                    for item in filtered_items
                ]
                st.table(
                    pd.DataFrame(glossary_rows),
                    border="horizontal",
                    hide_index=True,
                    alt="Glossário interativo filtrado por categoria e busca cobrindo cestas, controles, métricas contábeis, falseabilidade F1 a F5 e sinais compostos S1 a S5",
                )

# =============================================================================
# ABA 6: QUANT & REGIMES (100% READ-ONLY SOBRE PAYLOADS PRÉ-COMPUTADOS)
# =============================================================================
with tab_quant:
    if tab_quant.open:
        quant_bundle = cached_quant_payloads(db_key)
        if not quant_bundle.get("has_data"):
            st.warning(
                "A camada quantitativa ainda não possui snapshots pré-computados em `quant_viz_payload`. "
                "Execute `python -m terminal.cli quant snapshot --asof <YYYY-MM-DD> --db data/ai_terminal.db` "
                "para gerar as 4 visualizações (V1–V4) em cache.",
                title="Camada Quantitativa ainda não populada",
            )
        else:
            payloads = quant_bundle.get("payloads") or {}
            v1 = payloads.get("V1_REGIME_TETO") or {}
            v2 = payloads.get("V2_MATRIZ_CESTAS") or {}
            v3 = payloads.get("V3_ATRIBUICAO") or {}
            v4 = payloads.get("V4_VALIDACAO") or {}
            ks_active_runtime = bool(quant_bundle.get("ks_active", False))
            ks_triggers_runtime = quant_bundle.get("ks_active_triggers") or []

            # -----------------------------------------------------------------
            # V1 — PAINEL DE REGIME, TETO OPERACIONAL E SÉRIE 252 PREGÕES
            # -----------------------------------------------------------------
            reg_card = v1.get("regime_card") or {}
            ceil_card = v1.get("ceiling_card") or {}
            thresholds = v1.get("thresholds") or {}
            signals_mvp2 = v1.get("signals_mvp2") or {}

            ks_badge = (
                f":red-badge[:material/gpp_bad: KILL-SWITCH ATIVO ({', '.join(ks_triggers_runtime)})]"
                if ks_active_runtime
                else ":green-badge[:material/verified_user: KILL-SWITCH INATIVO]"
            )
            in_sample_q = int(reg_card.get("in_sample", 1))
            in_sample_q_badge = (
                ":blue-badge[:material/radar: PROSPECTIVO (in_sample = 0)]"
                if in_sample_q == 0
                else ":orange-badge[:material/history: IN-SAMPLE (in_sample = 1)]"
            )

            with st.container(border=True):
                with st.container(horizontal=True, vertical_alignment="center"):
                    st.subheader("V1 · Regime Atual & Teto Operacional", anchor=False)
                    st.markdown(
                        f"{_badge_quant_regime(reg_card.get('regime'))} "
                        f"{_badge_quant_ceiling(ceil_card.get('ceiling_final'))} "
                        f"{_badge_quant_reliability(reg_card.get('reliability_status'))} "
                        f"{ks_badge} {in_sample_q_badge}"
                    )

                st.caption(
                    f"Data de referência (`asof`): **{quant_bundle.get('asof_date') or 'N/A'}** · "
                    f"Versão de regime: **`{quant_bundle.get('regime_version') or 'regime-v1'}`** · "
                    f"Escopo: **{reg_card.get('history_scope') or 'VALIDATED'}** · "
                    f"Confirmação positiva (`EXPANSAO`): **{'Sim' if int(reg_card.get('positive_confirmation') or 0) == 1 else 'Não'}**"
                )

                st.info(
                    str(
                        v1.get("costs_notice")
                        or "Custos não modelados (costs_modeled = 0): camada qualitativa de teto operacional, sem sizing ou ordens."
                    ),
                    title="Aviso obrigatório — Custos não modelados",
                )

                pending_cand = reg_card.get("pending_candidate")
                pending_cnt = int(reg_card.get("pending_count") or 0)
                with st.container(horizontal=True):
                    st.metric(
                        label="Regime atual",
                        value=str(reg_card.get("regime") or "SEM_DADOS"),
                        delta=f"Desde {reg_card.get('regime_since') or 'N/A'} ({reg_card.get('regime_status') or 'N/A'})",
                        delta_color="off",
                        border=True,
                    )
                    st.metric(
                        label="Candidato pendente",
                        value=str(pending_cand or "Nenhum"),
                        delta=f"{pending_cnt} pregão(ões) consecutivo(s)" if pending_cand else "Estável no regime atual",
                        delta_color="off",
                        border=True,
                    )
                    st.metric(
                        label="Teto final",
                        value=str(ceil_card.get("ceiling_final") or "N/A"),
                        delta=str(ceil_card.get("mode") or "DIAGNOSTICO_COM_TETO"),
                        delta_color="off",
                        border=True,
                    )
                    st.metric(
                        label="Camada B (TESE_GERAL)",
                        value=str(ceil_card.get("tese_geral") or "Sem snapshot"),
                        delta=(
                            f"data_ref {ceil_card.get('b_data_ref')} ({'obsoleto' if ceil_card.get('b_stale') else 'em dia'})"
                            if ceil_card.get("b_data_ref")
                            else "Sem snapshot <= asof"
                        ),
                        delta_color="off",
                        border=True,
                    )

                # Componentes do teto + justificativa + invalidação
                comp_col, sig_col = st.columns([3, 2])
                with comp_col:
                    st.markdown("**Composição do Teto (`min(regime, Camada B, dados, kill-switch)`)**")
                    comp_rows = [
                        {
                            "Componente": "`ceiling_regime` (Camada 2)",
                            "Faixa": _badge_quant_ceiling(ceil_card.get("ceiling_regime")),
                            "Detalhe": f"Regime {reg_card.get('regime') or 'N/A'}",
                        },
                        {
                            "Componente": "`ceiling_b` (Camada B — regra soberana)",
                            "Faixa": _badge_quant_ceiling(ceil_card.get("ceiling_b")),
                            "Detalhe": (
                                f"Regra {ceil_card.get('b_rule') or 'N/A'} · "
                                f"P2–P4 sem cob.: {ceil_card.get('n_pilares_sem_cob', 'N/A')}/3 · "
                                f"F1–F3 sem cob.: {ceil_card.get('n_regras_sem_cob', 'N/A')}/3"
                            ),
                        },
                        {
                            "Componente": "`ceiling_data` (cobertura S1–S7)",
                            "Faixa": _badge_quant_ceiling(ceil_card.get("ceiling_data")),
                            "Detalhe": f"regime_status = {reg_card.get('regime_status') or 'N/A'}",
                        },
                        {
                            "Componente": "`ceiling_killswitch` (KS1–KS6)",
                            "Faixa": _badge_quant_ceiling(ceil_card.get("ceiling_killswitch")),
                            "Detalhe": (
                                f"Ativos: {', '.join(ks_triggers_runtime)}"
                                if ks_active_runtime
                                else "Nenhum gatilho ativo"
                            ),
                        },
                    ]
                    st.table(
                        pd.DataFrame(comp_rows),
                        border="horizontal",
                        hide_index=True,
                        alt="Decomposição do teto operacional final nos quatro componentes regime, Camada B, dados e kill-switch",
                    )

                    restrictions = ceil_card.get("active_restrictions") or []
                    binding = ceil_card.get("binding_components") or []
                    st.markdown(
                        f"**Restrições ativas:** {', '.join(f'`{r}`' for r in restrictions) if restrictions else 'Nenhuma'} "
                        f"· **Limitante(s):** {', '.join(f'`{b}`' for b in binding) if binding else 'N/A'}"
                    )
                    st.markdown(
                        f"**Condição de invalidação:** {ceil_card.get('invalidation_condition') or 'N/A'}"
                    )

                with sig_col:
                    st.markdown("**Sinais Compostos `S1–S5` do MVP 2 (informativo)**")
                    st.caption("Exibição informativa na `quant-v1`; não altera `ceiling_b`.")
                    if signals_mvp2:
                        sig_q_rows = [
                            {
                                "Sinal": f"**{k}**",
                                "Estado": _badge_rule_state(info.get("estado")),
                                "Cobertura": ":green-badge[OK]" if int(info.get("cobertura_ok", 0)) == 1 else ":orange-badge[Incompleto]",
                                "Período": str(info.get("periodo_referencia") or "N/A"),
                            }
                            for k, info in signals_mvp2.items()
                        ]
                        st.table(
                            pd.DataFrame(sig_q_rows),
                            border="horizontal",
                            hide_index=True,
                            alt="Snapshot informativo dos sinais compostos S1 a S5 do motor MVP 2 exibidos junto ao painel de teto",
                        )
                    else:
                        st.info(
                            "Nenhum snapshot de sinais compostos S1–S5 disponível até `asof`.",
                            title="Sinais S1–S5 indisponíveis",
                        )

                # Gráfico dos últimos 252 pregões: VOL_C, CORR_C e faixas de regime vs limiares congelados
                series_252 = v1.get("series_252") or []
                if series_252:
                    st.markdown("**Últimos 252 pregões (1 ano) — Volatilidade, Correlação e Limites de Regime**")
                    st.caption(
                        "Linhas horizontais indicam percentis históricos congelados: Vol. p90 e Vol. p70 (volatilidade) "
                        "e Corr. p80 e Corr. p50 (correlação). Faixas sombreadas: verde = normal (expansão) · "
                        "âmbar/roxo = rotação ou concentração · laranja/vermelho = defensiva (deterioração ou estresse)."
                    )
                    s252_df = pd.DataFrame(series_252)
                    # Constrói intervalos contíguos de regime para sombreamento (markArea) sem cálculo estatístico
                    regime_colors = {
                        "ESTRESSE": "rgba(220, 38, 38, 0.14)",
                        "DETERIORACAO": "rgba(234, 88, 12, 0.13)",
                        "ROTACAO_DISPERSAO": "rgba(217, 119, 6, 0.09)",
                        "CONCENTRACAO": "rgba(124, 58, 237, 0.09)",
                        "EXPANSAO": "rgba(22, 163, 74, 0.08)",
                    }
                    mark_areas: list[list[dict[str, Any]]] = []
                    cur_reg: str | None = None
                    span_start: str | None = None
                    last_d: str | None = None
                    for item in series_252:
                        dt_i = str(item["d"])
                        rg_i = item.get("regime")
                        if rg_i != cur_reg:
                            if cur_reg is not None and span_start is not None and last_d is not None:
                                mark_areas.append(
                                    [
                                        {
                                            "name": cur_reg,
                                            "xAxis": span_start,
                                            "itemStyle": {"color": regime_colors.get(cur_reg, "rgba(148,163,184,0.08)")},
                                        },
                                        {"xAxis": last_d},
                                    ]
                                )
                            cur_reg = rg_i
                            span_start = dt_i
                        last_d = dt_i
                    if cur_reg is not None and span_start is not None and last_d is not None:
                        mark_areas.append(
                            [
                                {
                                    "name": cur_reg,
                                    "xAxis": span_start,
                                    "itemStyle": {"color": regime_colors.get(cur_reg, "rgba(148,163,184,0.08)")},
                                },
                                {"xAxis": last_d},
                            ]
                        )

                    vol_mark_lines: list[dict[str, Any]] = []
                    if thresholds.get("VOL_C.q90") is not None:
                        vol_mark_lines.append({"yAxis": thresholds["VOL_C.q90"], "name": "Vol. p90", "label": {"formatter": "Vol. p90"}})
                    if thresholds.get("VOL_C.q70") is not None:
                        vol_mark_lines.append({"yAxis": thresholds["VOL_C.q70"], "name": "Vol. p70", "label": {"formatter": "Vol. p70"}})

                    corr_mark_lines: list[dict[str, Any]] = []
                    if thresholds.get("CORR_C.q80") is not None:
                        corr_mark_lines.append({"yAxis": thresholds["CORR_C.q80"], "name": "Corr. p80", "label": {"formatter": "Corr. p80"}})
                    if thresholds.get("CORR_C.q50") is not None:
                        corr_mark_lines.append({"yAxis": thresholds["CORR_C.q50"], "name": "Corr. p50", "label": {"formatter": "Corr. p50"}})

                    st.echarts_chart(
                        {
                            "legend": {"top": 0},
                            "tooltip": {"trigger": "axis"},
                            "grid": {"left": 60, "right": 60, "top": 48, "bottom": 54},
                            "dataset": {"source": s252_df[["d", "vol_c", "corr_c", "regime"]]},
                            "xAxis": {"type": "category"},
                            "yAxis": [
                                {"type": "value", "name": "Volatilidade (21d, anualizada)", "axisLabel": {"formatter": "percent"}},
                                {"type": "value", "name": "Correlação entre Ativos (63d)", "min": -0.2, "max": 1.0, "splitLine": {"show": False}},
                            ],
                            "dataZoom": [
                                {"type": "inside"},
                                {"type": "slider", "height": 18, "bottom": 8},
                            ],
                            "series": [
                                {
                                    "type": "line",
                                    "name": "Volatilidade (21d, anualizada)",
                                    "yAxisIndex": 0,
                                    "showSymbol": False,
                                    "encode": {"x": "d", "y": "vol_c", "tooltip": ["vol_c", "regime"]},
                                    "tooltip": {"valueFormatter": "percent"},
                                    "markLine": {"silent": True, "symbol": "none", "data": vol_mark_lines},
                                    "markArea": {"silent": True, "label": {"show": False}, "data": mark_areas},
                                },
                                {
                                    "type": "line",
                                    "name": "Correlação entre Ativos (63d)",
                                    "yAxisIndex": 1,
                                    "showSymbol": False,
                                    "lineStyle": {"type": "dashed", "width": 2},
                                    "encode": {"x": "d", "y": "corr_c"},
                                    "tooltip": {"valueFormatter": "%.3f"},
                                    "markLine": {"silent": True, "symbol": "none", "data": corr_mark_lines},
                                },
                            ],
                        },
                        height=360,
                        key="quant_v1_regime_series_chart",
                        alt="Últimos 252 pregões (1 ano) de Volatilidade (21d, anualizada) e Correlação entre Ativos (63d) com faixas de regime e percentis históricos congelados",
                    )

            # -----------------------------------------------------------------
            # V2 — MATRIZ DAS 12 CESTAS (M1–M5)
            # -----------------------------------------------------------------
            with st.container(border=True):
                st.subheader("V2 · Matriz das 12 Cestas (Diagnóstico Camada 1)", anchor=False)
                st.caption(
                    f"Escopo: **{v2.get('history_scope') or 'VALIDATED'}** · `asof`: **{v2.get('asof_date') or 'N/A'}** · "
                    "Métricas pré-computadas sob universo constante `t ∩ (t-1)`, sem interpolação."
                )

                cross = v2.get("cross_cards") or {}
                with st.container(horizontal=True):
                    d21_s = (cross.get("DISP_STD_21") or {}).get("value")
                    d21_i = (cross.get("DISP_IQR_21") or {}).get("value")
                    d63_s = (cross.get("DISP_STD_63") or {}).get("value")
                    d63_i = (cross.get("DISP_IQR_63") or {}).get("value")
                    cp63 = (cross.get("CORR_PEARSON_63") or {}).get("value")
                    cs63 = (cross.get("CORR_SPEARMAN_63") or {}).get("value")
                    st.metric(
                        label="Dispersão 21d (Std)",
                        value=_fmt_pct(d21_s, signed=False),
                        delta=f"IQR: {_fmt_pct(d21_i, signed=False)}",
                        delta_color="off",
                        border=True,
                    )
                    st.metric(
                        label="Dispersão 63d (Std)",
                        value=_fmt_pct(d63_s, signed=False),
                        delta=f"IQR: {_fmt_pct(d63_i, signed=False)}",
                        delta_color="off",
                        border=True,
                    )
                    st.metric(
                        label="Correlação Central 63d (Pearson)",
                        value=_fmt_num(cp63, 3),
                        delta=f"{(cross.get('CORR_PEARSON_63') or {}).get('n_baskets', 0)} cestas centrais",
                        delta_color="off",
                        border=True,
                    )
                    st.metric(
                        label="Correlação Central 63d (Spearman)",
                        value=_fmt_num(cs63, 3),
                        delta=f"{(cross.get('CORR_SPEARMAN_63') or {}).get('n_baskets', 0)} cestas centrais",
                        delta_color="off",
                        border=True,
                    )

                baskets_v2 = v2.get("baskets") or []
                if baskets_v2:
                    v2_rows = []
                    for b in baskets_v2:
                        m = b.get("metrics") or {}
                        v2_rows.append(
                            {
                                "Cesta": _display_basket(b["basket_id"]),
                                "Nome": b["nome"],
                                "Grupo": b["grupo"],
                                "RET_21": (m.get("RET_21") or {}).get("value"),
                                "RET_63": (m.get("RET_63") or {}).get("value"),
                                "VOL_21": (m.get("VOL_21") or {}).get("value"),
                                "VOL_63": (m.get("VOL_63") or {}).get("value"),
                                "DD_CUR_126": (m.get("DD_CUR_126") or {}).get("value"),
                                "BR_MA63": (m.get("BR_MA63") or {}).get("value"),
                                "BR_MA200": (m.get("BR_MA200") or {}).get("value"),
                                "IR_63_SPX": (m.get("IR_63_SPX") or {}).get("value"),
                                "IR_63_RSP": (m.get("IR_63_RSP") or {}).get("value"),
                            }
                        )
                    v2_df = pd.DataFrame(v2_rows)
                    st.dataframe(
                        v2_df,
                        hide_index=True,
                        column_config={
                            "Cesta": st.column_config.TextColumn("Cesta", pinned=True),
                            "RET_21": st.column_config.NumberColumn("RET 21d", format="percent"),
                            "RET_63": st.column_config.NumberColumn("RET 63d", format="percent"),
                            "VOL_21": st.column_config.NumberColumn("VOL 21d", format="percent"),
                            "VOL_63": st.column_config.NumberColumn("VOL 63d", format="percent"),
                            "DD_CUR_126": st.column_config.NumberColumn("DD 126d", format="percent"),
                            "BR_MA63": st.column_config.NumberColumn("Breadth MM63", format="percent"),
                            "BR_MA200": st.column_config.NumberColumn("Breadth MM200", format="percent"),
                            "IR_63_SPX": st.column_config.NumberColumn("IR 63d vs SPX", format="%.2f"),
                            "IR_63_RSP": st.column_config.NumberColumn("IR 63d vs RSP", format="%.2f"),
                        },
                        alt="Matriz diagnóstica das 12 cestas com retornos 21d e 63d, volatilidade, drawdown 126d, breadth MM63 e MM200 e Information Ratio contra SPX e RSP",
                    )

                    # Heatmap ECharts comparável das métricas percentuais em [-1, 1] (RET_21, RET_63, DD_CUR_126, BR_MA63, BR_MA200)
                    hm_metrics = ["RET_21", "RET_63", "DD_CUR_126", "BR_MA63", "BR_MA200"]
                    hm_records = []
                    for b in baskets_v2:
                        m = b.get("metrics") or {}
                        for mc in hm_metrics:
                            v_raw = (m.get(mc) or {}).get("value")
                            hm_records.append(
                                {
                                    "metrica": mc,
                                    "cesta": _display_basket(b["basket_id"]),
                                    "valor": round(float(v_raw), 4) if v_raw is not None else None,
                                }
                            )
                    hm_df = pd.DataFrame(hm_records)
                    st.echarts_chart(
                        {
                            "tooltip": {"position": "top", "valueFormatter": "percent"},
                            "grid": {"left": 190, "right": 40, "top": 24, "bottom": 64},
                            "dataset": {"source": hm_df},
                            "xAxis": {"type": "category", "splitArea": {"show": True}},
                            "yAxis": {"type": "category", "inverse": True, "splitArea": {"show": True}},
                            "visualMap": {
                                "min": -0.5,
                                "max": 1.0,
                                "calculable": False,
                                "orient": "horizontal",
                                "left": "center",
                                "bottom": 6,
                            },
                            "series": [
                                {
                                    "type": "heatmap",
                                    "name": "Métrica",
                                    "encode": {"x": "metrica", "y": "cesta", "value": "valor"},
                                    "label": {"show": True, "formatter": "percent"},
                                }
                            ],
                        },
                        height=420,
                        key="quant_v2_heatmap_chart",
                        alt="Mapa de calor das 12 cestas para retornos 21d e 63d, drawdown 126d e breadth acima das médias móveis de 63 e 200 pregões",
                    )

            # -----------------------------------------------------------------
            # V3 — ATRIBUIÇÃO DE FATORES ORTOGONAIS (126d) + VIF
            # -----------------------------------------------------------------
            with st.container(border=True):
                st.subheader(
                    f"V3 · Atribuição de Fatores Ortogonais (Janela {v3.get('window_len') or 126}d)",
                    anchor=False,
                )
                st.caption(
                    f"Escopo: **{v3.get('history_scope') or 'VALIDATED'}** · Ordem fixa Gram-Schmidt: "
                    "`F1` (SPX) → `F2` (NDX−SPX) → `F3` (RSP−SPX) → `F4` (Semis−NDX) + `RESID`. "
                    + str(v3.get("t_hac_notice") or "")
                )

                baskets_v3 = v3.get("baskets") or []
                if baskets_v3:
                    v3_plot = pd.DataFrame(
                        [
                            {
                                "cesta": _display_basket(b["basket_id"]),
                                "F1": b.get("r2_F1") or 0.0,
                                "F2": b.get("r2_F2") or 0.0,
                                "F3": b.get("r2_F3") or 0.0,
                                "F4": b.get("r2_F4") or 0.0,
                                "RESID": b.get("r2_RESID") or 0.0,
                            }
                            for b in baskets_v3
                        ]
                    )
                    st.echarts_chart(
                        {
                            "legend": {"top": 0},
                            "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}, "valueFormatter": "percent"},
                            "grid": {"left": 190, "right": 24, "top": 36, "bottom": 28},
                            "dataset": {"source": v3_plot},
                            "xAxis": {"type": "value", "min": 0, "max": 1, "axisLabel": {"formatter": "percent"}},
                            "yAxis": {"type": "category", "inverse": True},
                            "series": [
                                {"type": "bar", "stack": "r2", "name": "F1 (SPX)", "encode": {"x": "F1", "y": "cesta"}},
                                {"type": "bar", "stack": "r2", "name": "F2 (NDX−SPX)", "encode": {"x": "F2", "y": "cesta"}},
                                {"type": "bar", "stack": "r2", "name": "F3 (RSP−SPX)", "encode": {"x": "F3", "y": "cesta"}},
                                {"type": "bar", "stack": "r2", "name": "F4 (Semis−NDX)", "encode": {"x": "F4", "y": "cesta"}},
                                {"type": "bar", "stack": "r2", "name": "Resíduo idiossincrático", "encode": {"x": "RESID", "y": "cesta"}},
                            ],
                        },
                        height=60 + 28 * len(v3_plot),
                        key="quant_v3_r2_stacked_chart",
                        alt="Decomposição empilhada de R² incremental dos fatores ortogonais F1 a F4 e resíduo para cada uma das 12 cestas",
                    )

                ortho_vif = v3.get("ortho_vif") or []
                if ortho_vif:
                    st.markdown("**Diagnóstico de Ortogonalidade (VIF Antes vs. Depois e Número de Condição `cond`)**")
                    vif_rows = [
                        {
                            "Ordem": int(o["order_idx"]),
                            "Fator": f"**{o['factor_code']}**",
                            "Obs (`n`)": int(o["n_obs"]),
                            "VIF Antes": _fmt_num(o.get("vif_before"), 4),
                            "VIF Depois": _fmt_num(o.get("vif_after"), 6),
                            "`cond` Antes": _fmt_num(o.get("cond_before"), 4),
                            "`cond` Depois": _fmt_num(o.get("cond_after"), 4),
                            "Máx |offdiag|": f"{float(o.get('max_abs_offdiag_after') or 0.0):.2e}",
                        }
                        for o in ortho_vif
                    ]
                    st.table(
                        pd.DataFrame(vif_rows),
                        border="horizontal",
                        hide_index=True,
                        alt="Tabela de verificação de ortogonalização Gram-Schmidt com VIF antes e depois, número de condição e máxima correlação fora da diagonal",
                    )

            # -----------------------------------------------------------------
            # V4 — VALIDAÇÃO PROSPECTIVA (in_sample = 0, IC WILSON 95%)
            # -----------------------------------------------------------------
            with st.container(border=True):
                oos_cnt = v4.get("oos_counters") or {}
                with st.container(horizontal=True, vertical_alignment="center"):
                    st.subheader("V4 · Validação Prospectiva (`in_sample = 0`)", anchor=False)
                    st.markdown(_badge_quant_reliability(v4.get("reliability_status")))

                st.caption(
                    f"Método de IC: **`{v4.get('ci_method') or 'WILSON_95'}`** · "
                    "Apenas eventos pós-deploy (`in_sample = 0`) e não-sobrepostos entram nas estatísticas abaixo."
                )

                with st.container(horizontal=True):
                    st.metric(
                        label="Confiabilidade",
                        value=str(v4.get("reliability_status") or "PRE_VALIDACAO"),
                        delta="VALIDADO nunca é automático",
                        delta_color="off",
                        border=True,
                    )
                    st.metric(
                        label="Pregões OOS (in_sample = 0)",
                        value=str(int(oos_cnt.get("n_pregoes_oos") or 0)),
                        delta="Meta preliminar: >= 252",
                        delta_color="off",
                        border=True,
                    )
                    st.metric(
                        label="Trimestres completos OOS",
                        value=str(int(oos_cnt.get("n_trimestres_oos") or 0)),
                        delta="Meta preliminar: >= 4",
                        delta_color="off",
                        border=True,
                    )
                    st.metric(
                        label="Marco DEPLOY",
                        value=str(oos_cnt.get("deploy_date") or "Não implantado"),
                        delta=str(oos_cnt.get("deploy_tag") or "Pré-deploy (in_sample = 1)"),
                        delta_color="off",
                        border=True,
                    )

                ev_table = v4.get("events_table") or []
                if ev_table:
                    st.markdown("**Eventos Prospectivos `E1–E5` (IC Wilson 95% sobre `n_nonoverlap`)**")
                    ev_rows_ui = []
                    for ev in ev_table:
                        ci_lo = ev.get("ci_low")
                        ci_hi = ev.get("ci_high")
                        ci_txt = (
                            f"[{float(ci_lo):.1%}, {float(ci_hi):.1%}]"
                            if ci_lo is not None and ci_hi is not None
                            else "— (`n_nonoverlap < 5`)"
                        )
                        ev_rows_ui.append(
                            {
                                "Evento": f"**{ev['event_type']}**",
                                "Horizonte": f"{int(ev['horizon_h'])}d",
                                "`n_total`": int(ev["n_total"]),
                                "`n_closed`": int(ev["n_closed"]),
                                "`n_nonoverlap`": int(ev["n_nonoverlap"]),
                                "Hit-rate": _fmt_pct(ev.get("hit_rate"), signed=False),
                                "IC Wilson 95%": ci_txt,
                                "Base-rate": _fmt_pct(ev.get("base_rate"), signed=False),
                                "Status": _badge_quant_event_status(ev.get("status")),
                            }
                        )
                    st.table(
                        pd.DataFrame(ev_rows_ui),
                        border="horizontal",
                        hide_index=True,
                        alt="Tabela de validação prospectiva dos eventos E1 a E5 com contagens totais, fechadas, não-sobrepostas, hit-rate, intervalo de Wilson 95%, base-rate e status",
                    )

                chk_col, neff_col = st.columns([3, 2])
                with chk_col:
                    st.markdown("**Checklist de saída de `PRE_VALIDACAO` → `VALIDACAO_PRELIMINAR`**")
                    chk_list = v4.get("criteria_checklist") or []
                    if chk_list:
                        chk_rows_ui = [
                            {
                                "Critério": f"**({c['id']})** {c['label']}",
                                "Progresso": str(c["current"]),
                                "Situação": (
                                    ":green-badge[:material/check_circle: ATENDIDO]"
                                    if c.get("passed")
                                    else ":orange-badge[:material/hourglass_empty: PENDENTE]"
                                ),
                            }
                            for c in chk_list
                        ]
                        st.table(
                            pd.DataFrame(chk_rows_ui),
                            border="horizontal",
                            hide_index=True,
                            alt="Checklist dos cinco critérios obrigatórios para promoção de PRE_VALIDACAO para VALIDACAO_PRELIMINAR",
                        )
                    vgate = v4.get("validado_gate") or {}
                    st.caption(
                        str(
                            vgate.get("notice")
                            or "VALIDADO nunca é automático; exige registro manual PROMOTE em preregistration_log."
                        )
                    )

                with neff_col:
                    st.markdown("**Tamanho Amostral Efetivo `n_eff` (Newey-West / Bartlett)**")
                    neff_list = v4.get("neff_daily") or []
                    if neff_list:
                        neff_ui = [
                            {
                                "Série": QUANT_SERIES_DISPLAY_NAMES.get(
                                    str(item.get("series_code") or ""),
                                    f"`{item['series_code']}`",
                                ),
                                "`n`": int(item.get("n") or 0),
                                "`K` lags": int(item.get("k_lags") or 0),
                                "`n_eff`": _fmt_num(item.get("n_eff"), 2),
                            }
                            for item in neff_list
                        ]
                        st.table(
                            pd.DataFrame(neff_ui),
                            border="horizontal",
                            hide_index=True,
                            alt="Tamanho amostral efetivo n_eff calculado por Newey-West Bartlett para as séries diárias CENTRAL_EW_RET, Volatilidade (21d, anualizada) e Correlação entre Ativos (63d)",
                        )
                    in_aud = v4.get("insample_audit") or {}
                    if in_aud:
                        st.caption(
                            f"Auditoria `in_sample = 1` (fora da validação): "
                            f"**{in_aud.get('n_events_recorded', 0)}** evento(s) registrado(s), "
                            f"**{in_aud.get('n_events_closed', 0)}** encerrado(s). "
                            f"{in_aud.get('notice') or ''}"
                        )
