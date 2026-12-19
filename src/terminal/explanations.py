"""Gerador determinístico de leituras do momento para o AI Terminal (MVP 1 + MVP 2).

Disciplina:
- 100% Python puro sobre os dados de ``read_model.py`` (sem LLM, sem rede, sem mutação do SQLite).
- Resiliente a valores ``NULL`` / ``NaN``, DataFrames parciais/vazios e bancos sem ``evaluate-mvp2``.
- Toda leitura de Camada A (preço/spreads) anexa explicitamente a trava da Regra R4.
- ``FCF_MARGIN`` permanece exclusivamente para exibição (nunca entra em semáforo/F1–F5/S1–S5).
"""

from __future__ import annotations

import math
from typing import Any, Mapping

import pandas as pd

from terminal.read_model import (
    CTRL_SP500_EW,
    compute_window_spread,
)

REGRA_R4_AVISO: str = (
    "Regra R4 (Camada A): preço e spreads são contexto descritivo de precificação — "
    "não comprovam monetização, demanda contratada nem deterioração fundamental isoladamente."
)

WINDOWS: tuple[tuple[str, int], ...] = (("1M", 1), ("3M", 3), ("12M", 12))
BIG4_ISSUERS: tuple[str, ...] = ("MSFT", "AMZN", "GOOGL", "META")

KEY_SPREAD_SPECS: tuple[dict[str, str], ...] = (
    {
        "id": "usage_vs_compute",
        "rotulo": "SW_USAGE_BASED vs. COMPUTE_FOUNDRY",
        "numerador": "SW_USAGE_BASED",
        "denominador": "COMPUTE_FOUNDRY",
        "label_pos": "Jusante (usage-based) à frente de montante (compute/foundry)",
        "label_neg": "Montante (compute/foundry) à frente de jusante (usage-based)",
        "leitura_pos": (
            "Sinaliza rotação de precificação a favor do consumo de software/dados em relação "
            "ao silício de treino/foundry; confirmar na Camada B via Sinal 4 (`GrossProfit_TTM`) e `P3.2`."
        ),
        "leitura_neg": (
            "Captura de valor precificada permanece concentrada no gargalo de silício/foundry "
            "frente ao software usage-based; monitorar `P2.2`/`P2.4` para testar se há ciclo de estoque."
        ),
    },
    {
        "id": "usage_vs_incumbentes",
        "rotulo": "SW_USAGE_BASED vs. SW_INCUMBENTES",
        "numerador": "SW_USAGE_BASED",
        "denominador": "SW_INCUMBENTES",
        "label_pos": "Usage-based à frente de incumbentes corporativos",
        "label_neg": "Incumbentes corporativos à frente de usage-based",
        "leitura_pos": (
            "Mercado prefere plataformas elásticas de consumo (`SNOW`, `DDOG`, `MDB`, `NET`) sobre "
            "modelos por assento (`NOW`, `CRM`); validar na Camada B com `P3.2` vs. `cRPO` (`P3.4`)."
        ),
        "leitura_neg": (
            "Software incumbente corporativo (`NOW`, `CRM`) lidera sobre consumo elástico no preço; "
            "verificar se `cRPO`/`RPO` (`P3.4`) sustenta a leitura sem desaceleração de `P3.2`."
        ),
    },
    {
        "id": "credito_vs_hyperscalers",
        "rotulo": "ESTENDIDA_CREDITO vs. HYPERSCALERS",
        "numerador": "ESTENDIDA_CREDITO",
        "denominador": "HYPERSCALERS",
        "label_pos": "Compradores marginais/crédito à frente dos Big4",
        "label_neg": "Estendida/crédito sob pressão relativa frente aos Big4",
        "leitura_pos": (
            "Apetite de risco favorece compradores marginais (`ORCL`, `CRWV`) frente aos balanços "
            "dos Big4; acompanhar alavancagem, `flag_circularidade` e RPO de `ORCL` (`F2`)."
        ),
        "leitura_neg": (
            "`ESTENDIDA_CREDITO` (`ORCL`, `CRWV`) performa abaixo dos `HYPERSCALERS`, sugerindo "
            "maior seletividade no canal marginal de crédito; cruzar com `CAPEX/CFO` (`P4.1`) e `P4.4`."
        ),
    },
)


def _to_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        if pd.isna(val):
            return None
    except (TypeError, ValueError):
        pass
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _to_bool(val: Any) -> bool:
    if val is None:
        return False
    try:
        if pd.isna(val):
            return False
    except (TypeError, ValueError):
        pass
    return bool(val)


def _fmt_pct(val: float | None, *, signed: bool = True) -> str:
    if val is None:
        return "N/A"
    return f"{val:+.1%}" if signed else f"{val:.1%}"


def _fmt_pp(val: float | None) -> str:
    if val is None:
        return "N/A"
    return f"{val * 100.0:+.1f} p.p."


def _fmt_usd_bi(val: float | None) -> str:
    if val is None:
        return "N/A"
    return f"US$ {val / 1e9:,.1f}B"


def _fmt_ratio_x(val: float | None) -> str:
    if val is None:
        return "N/A"
    return f"{val:.2f}x"


def _as_dataframe(obj: Any) -> pd.DataFrame:
    if isinstance(obj, pd.DataFrame):
        return obj
    if isinstance(obj, list) and obj:
        return pd.DataFrame(obj)
    return pd.DataFrame()


def _build_chain_leadership(summary_df: pd.DataFrame) -> dict[str, Any]:
    """Top 2 e Bottom 2 das cestas centrais em 1M, 3M e 12M (absoluto e vs. CTRL_SP500_EW)."""
    janelas_out: dict[str, dict[str, Any]] = {}
    bullets: list[str] = []

    if summary_df.empty or "cesta_codigo" not in summary_df.columns:
        for w_label, _ in WINDOWS:
            janelas_out[w_label] = {
                "top_abs": [],
                "bottom_abs": [],
                "top_vs_rsp": [],
                "bottom_vs_rsp": [],
                "ret_rsp": None,
                "resumo": f"{w_label}: sem séries de cestas centrais disponíveis.",
            }
        bullets.append("Sem dados de cestas centrais suficientes para ranqueamento de liderança.")
        return {"janelas": janelas_out, "bullets": bullets}

    if "grupo" in summary_df.columns:
        central = summary_df[summary_df["grupo"] == "CENTRAL"].copy()
        rsp_rows = summary_df[summary_df["cesta_codigo"] == CTRL_SP500_EW]
    else:
        central = summary_df.copy()
        rsp_rows = pd.DataFrame()

    for w_label, _ in WINDOWS:
        wk = w_label.lower()
        ret_col = f"ret_{wk}"
        sp_col = f"spread_sp500_{wk}"

        ret_rsp = (
            _to_float(rsp_rows.iloc[0][ret_col])
            if (not rsp_rows.empty and ret_col in rsp_rows.columns)
            else None
        )

        abs_items: list[dict[str, Any]] = []
        rel_items: list[dict[str, Any]] = []
        for _, row in central.iterrows():
            code = str(row["cesta_codigo"])
            nome = str(row.get("nome") or code)
            r_val = _to_float(row.get(ret_col)) if ret_col in central.columns else None
            sp_val = _to_float(row.get(sp_col)) if sp_col in central.columns else None
            if sp_val is None and r_val is not None and ret_rsp is not None:
                sp_val = r_val - ret_rsp

            item = {
                "cesta_codigo": code,
                "nome": nome,
                "ret": r_val,
                "spread_sp500": sp_val,
            }
            if r_val is not None:
                abs_items.append(item)
            if sp_val is not None:
                rel_items.append(item)

        abs_desc = sorted(abs_items, key=lambda x: (-x["ret"], x["cesta_codigo"]))
        abs_asc = sorted(abs_items, key=lambda x: (x["ret"], x["cesta_codigo"]))
        rel_desc = sorted(rel_items, key=lambda x: (-x["spread_sp500"], x["cesta_codigo"]))
        rel_asc = sorted(rel_items, key=lambda x: (x["spread_sp500"], x["cesta_codigo"]))

        top_abs = abs_desc[:2]
        bottom_abs = abs_asc[:2]
        top_vs_rsp = rel_desc[:2]
        bottom_vs_rsp = rel_asc[:2]

        if top_abs:
            top_txt = ", ".join(
                f"**{x['cesta_codigo']}** ({_fmt_pct(x['ret'])} abs | {_fmt_pp(x['spread_sp500'])} vs RSP)"
                for x in top_abs
            )
            bot_txt = ", ".join(
                f"**{x['cesta_codigo']}** ({_fmt_pct(x['ret'])} abs | {_fmt_pp(x['spread_sp500'])} vs RSP)"
                for x in bottom_abs
            )
            rsp_note = f" · RSP: {_fmt_pct(ret_rsp)}" if ret_rsp is not None else ""
            resumo = f"**{w_label}**{rsp_note} — Líderes: {top_txt}. Atraso: {bot_txt}."
        else:
            resumo = f"**{w_label}** — Dados insuficientes para ranqueamento de cestas centrais."

        janelas_out[w_label] = {
            "top_abs": top_abs,
            "bottom_abs": bottom_abs,
            "top_vs_rsp": top_vs_rsp,
            "bottom_vs_rsp": bottom_vs_rsp,
            "ret_rsp": ret_rsp,
            "resumo": resumo,
        }
        bullets.append(resumo)

    return {"janelas": janelas_out, "bullets": bullets}


def _compute_pair_window_with_fallback(
    series_df: pd.DataFrame,
    summary_df: pd.DataFrame,
    numerator: str,
    denominator: str,
    w_label: str,
    months: int,
) -> dict[str, Any] | None:
    """Usa séries diárias alinhadas quando disponíveis; cai para ``baskets_summary`` se ausentes."""
    if not series_df.empty and {"data_pregao", "cesta_codigo", "indice_base100"}.issubset(
        series_df.columns
    ):
        res = compute_window_spread(series_df, numerator, denominator, months)
        if res is not None:
            return res

    wk = w_label.lower()
    ret_col = f"ret_{wk}"
    if summary_df.empty or "cesta_codigo" not in summary_df.columns or ret_col not in summary_df.columns:
        return None
    row_num = summary_df[summary_df["cesta_codigo"] == numerator]
    row_den = summary_df[summary_df["cesta_codigo"] == denominator]
    if row_num.empty or row_den.empty:
        return None
    ret_num = _to_float(row_num.iloc[0][ret_col])
    ret_den = _to_float(row_den.iloc[0][ret_col])
    if ret_num is None or ret_den is None:
        return None
    rs_ratio = ((1.0 + ret_num) / (1.0 + ret_den)) if (1.0 + ret_den) > 0 else None
    return {
        "data_inicio": None,
        "data_fim": None,
        "ret_num": ret_num,
        "ret_den": ret_den,
        "spread": ret_num - ret_den,
        "rs_ratio": rs_ratio,
    }


def _build_key_spreads(
    series_df: pd.DataFrame,
    summary_df: pd.DataFrame,
    *,
    primary_window: str = "3M",
) -> dict[str, Any]:
    """Diagnóstico objetivo dos 3 spreads-chave com trava obrigatória da Regra R4."""
    pares: list[dict[str, Any]] = []
    bullets: list[str] = []

    for spec in KEY_SPREAD_SPECS:
        win_map: dict[str, dict[str, Any] | None] = {}
        for w_label, months in WINDOWS:
            win_map[w_label] = _compute_pair_window_with_fallback(
                series_df,
                summary_df,
                spec["numerador"],
                spec["denominador"],
                w_label,
                months,
            )

        primary = win_map.get(primary_window)
        if primary is None:
            # Fallback para 1M ou 12M se 3M estiver indisponível
            primary = next((v for v in win_map.values() if v is not None), None)

        sp_val = _to_float(primary["spread"]) if primary else None
        if sp_val is None:
            direcao = "indisponivel"
            direcao_label = "Sem janela comum suficiente"
            leitura = (
                f"Dados insuficientes para calcular `{spec['rotulo']}` na janela atual. "
                f"{REGRA_R4_AVISO}"
            )
        elif sp_val > 1e-9:
            direcao = "positivo"
            direcao_label = spec["label_pos"]
            leitura = f"{spec['leitura_pos']} {REGRA_R4_AVISO}"
        elif sp_val < -1e-9:
            direcao = "negativo"
            direcao_label = spec["label_neg"]
            leitura = f"{spec['leitura_neg']} {REGRA_R4_AVISO}"
        else:
            direcao = "neutro"
            direcao_label = "Paridade entre pontas"
            leitura = (
                f"Sem vantagem direcional clara em `{spec['rotulo']}` na janela principal. "
                f"{REGRA_R4_AVISO}"
            )

        win_parts = [
            f"{w}: {_fmt_pp(_to_float(win_map[w]['spread']))}" if win_map[w] else f"{w}: N/A"
            for w, _ in WINDOWS
        ]
        bullet = f"**{spec['rotulo']}** ({' · '.join(win_parts)}) — {direcao_label}."
        bullets.append(bullet)

        pares.append(
            {
                "id": spec["id"],
                "rotulo": spec["rotulo"],
                "numerador": spec["numerador"],
                "denominador": spec["denominador"],
                "janelas": win_map,
                "spread_principal": sp_val,
                "direcao": direcao,
                "direcao_label": direcao_label,
                "leitura": leitura,
                "aviso_r4": REGRA_R4_AVISO,
            }
        )

    return {
        "regra_r4_aviso": REGRA_R4_AVISO,
        "janela_principal": primary_window,
        "pares": pares,
        "bullets": bullets,
    }


def _summarize_ttm_entity(ent_df: pd.DataFrame) -> dict[str, Any] | None:
    if ent_df.empty:
        return None
    work = ent_df.copy()
    sort_cols = [c for c in ("ano_calendario", "trimestre_calendario", "periodo") if c in work.columns]
    if sort_cols:
        work = work.sort_values(sort_cols).reset_index(drop=True)

    if "cobertura_ok" in work.columns:
        valid = work[work["cobertura_ok"] == 1]
        base = valid if not valid.empty else work
    else:
        base = work

    latest = base.iloc[-1]
    prev = base.iloc[-2] if len(base) >= 2 else None

    capex_total = _to_float(latest.get("CAPEX_total_TTM"))
    capex_arrend = _to_float(latest.get("CAPEX_arrend_fin_TTM"))
    cfo_ttm = _to_float(latest.get("CFO_TTM"))
    capex_cfo = _to_float(latest.get("CAPEX_sobre_CFO"))
    prev_capex_cfo = _to_float(prev.get("CAPEX_sobre_CFO")) if prev is not None else None
    da_rec = _to_float(latest.get("DA_sobre_Receita"))
    prev_da_rec = _to_float(prev.get("DA_sobre_Receita")) if prev is not None else None
    fcf_margin = _to_float(latest.get("FCF_Margin_Exibicao"))

    peso_arrend = (
        (capex_arrend / capex_total)
        if (capex_arrend is not None and capex_total is not None and capex_total > 0)
        else None
    )
    capex_cfo_delta = (
        (capex_cfo - prev_capex_cfo)
        if (capex_cfo is not None and prev_capex_cfo is not None)
        else None
    )
    da_rec_delta = (
        (da_rec - prev_da_rec)
        if (da_rec is not None and prev_da_rec is not None)
        else None
    )

    if "DA_sobre_Receita" in work.columns:
        da_null_count = int(work["DA_sobre_Receita"].isna().sum())
    elif "DA" in work.columns:
        da_null_count = int(work["DA"].isna().sum())
    else:
        da_null_count = 0

    return {
        "entidade": str(latest.get("entidade") or ""),
        "periodo": str(latest.get("periodo") or "N/A"),
        "periodo_anterior": str(prev.get("periodo")) if prev is not None else None,
        "filed_at": str(latest.get("filed_at")) if pd.notna(latest.get("filed_at")) else None,
        "capex_total_ttm": capex_total,
        "capex_arrend_fin_ttm": capex_arrend,
        "peso_arrend_fin": peso_arrend,
        "cfo_ttm": cfo_ttm,
        "capex_sobre_cfo": capex_cfo,
        "capex_cfo_delta_qoq": capex_cfo_delta,
        "da_sobre_receita": da_rec,
        "da_rec_delta_qoq": da_rec_delta,
        "fcf_margin_exibicao": fcf_margin,
        "acima_1x": bool(capex_cfo is not None and capex_cfo >= 1.0),
        "acelerando_capex_cfo": bool(capex_cfo_delta is not None and capex_cfo_delta > 0.0),
        "ultimo_trimestre_derivado": _to_bool(latest.get("tem_derivado_trimestre")),
        "da_historico_nulos": da_null_count,
        "da_ultimo_nulo": da_rec is None,
        "n_trimestres": int(len(work)),
        "notas_derivacao": str(latest.get("notas_derivacao") or "")
        if pd.notna(latest.get("notas_derivacao"))
        else "",
    }


def _build_big4_xray(ttm_df: pd.DataFrame) -> dict[str, Any]:
    """Raio-X de Caixa Big4: último TTM, CAPEX/CFO >= 1.0x, aceleração, arrendamento, derivado e D&A nulo."""
    if ttm_df.empty or "entidade" not in ttm_df.columns:
        return {
            "big4": None,
            "emissores": {},
            "emissores_capex_cfo_ge_1x": [],
            "emissores_acelerando": [],
            "emissores_derivado_ultimo": [],
            "emissores_da_nulo_historico": {},
            "avisos": ["Sem fatos SEC EDGAR carregados para os hyperscalers Big4."],
            "bullets": ["Sem dados TTM de hyperscalers disponíveis na base local."],
        }

    big4_info = _summarize_ttm_entity(ttm_df[ttm_df["entidade"] == "BIG4"])
    emissores: dict[str, dict[str, Any]] = {}
    emissores_ge_1x: list[str] = []
    emissores_acelerando: list[str] = []
    emissores_derivado: list[str] = []
    emissores_da_nulo: dict[str, int] = {}

    for tk in BIG4_ISSUERS:
        info = _summarize_ttm_entity(ttm_df[ttm_df["entidade"] == tk])
        if info is None:
            continue
        emissores[tk] = info
        if info["acima_1x"]:
            emissores_ge_1x.append(tk)
        if info["acelerando_capex_cfo"]:
            emissores_acelerando.append(tk)
        if info["ultimo_trimestre_derivado"]:
            emissores_derivado.append(tk)
        if info["da_historico_nulos"] > 0:
            emissores_da_nulo[tk] = info["da_historico_nulos"]

    avisos: list[str] = []
    bullets: list[str] = []

    if big4_info is not None:
        delta_txt = (
            f" ({big4_info['capex_cfo_delta_qoq']:+.2f}x QoQ)"
            if big4_info["capex_cfo_delta_qoq"] is not None
            else ""
        )
        bullets.append(
            f"**Big4 Consolidado ({big4_info['periodo']})**: CAPEX total TTM de "
            f"**{_fmt_usd_bi(big4_info['capex_total_ttm'])}** (arrendamento financeiro: "
            f"{_fmt_usd_bi(big4_info['capex_arrend_fin_ttm'])}, peso "
            f"{_fmt_pct(big4_info['peso_arrend_fin'], signed=False)}), "
            f"`CAPEX/CFO` em **{_fmt_ratio_x(big4_info['capex_sobre_cfo'])}**{delta_txt} e "
            f"`D&A/Receita` em **{_fmt_pct(big4_info['da_sobre_receita'], signed=False)}**."
        )
        if big4_info["acima_1x"]:
            avisos.append(
                f"Alerta aritmético: `Big4 Consolidado` em {big4_info['periodo']} está com "
                f"`CAPEX/CFO = {_fmt_ratio_x(big4_info['capex_sobre_cfo'])}` (>= 1.0x — gasto total supera CFO)."
            )

    if emissores_ge_1x:
        det = ", ".join(
            f"{tk} ({_fmt_ratio_x(emissores[tk]['capex_sobre_cfo'])})" for tk in emissores_ge_1x
        )
        avisos.append(
            f"`CAPEX/CFO >= 1.0x` detectado em **{len(emissores_ge_1x)}/{len(emissores)}** emissor(es): "
            f"{det}. Aritmeticamente o CAPEX total supera o caixa operacional (componente P4.1 de `F3`)."
        )
        bullets.append(f"**Pressão >= 1.0x (`P4.1`):** {det}.")
    else:
        bullets.append("**Pressão >= 1.0x (`P4.1`):** nenhum emissor individual acima de 1.0x no último TTM.")

    if emissores_acelerando:
        det_acel = ", ".join(
            f"{tk} ({emissores[tk]['capex_cfo_delta_qoq']:+.2f}x QoQ)"
            for tk in emissores_acelerando
        )
        bullets.append(f"**Acelerando `CAPEX/CFO` acima do trimestre anterior:** {det_acel}.")

    # Destaques de arrendamento financeiro relevante
    arrend_parts = [
        f"{tk}: {_fmt_pct(info['peso_arrend_fin'], signed=False)} ({_fmt_usd_bi(info['capex_arrend_fin_ttm'])})"
        for tk, info in emissores.items()
        if info["peso_arrend_fin"] is not None
    ]
    if arrend_parts:
        bullets.append(f"**Peso de `CAPEX_arrend_fin` no CAPEX total TTM:** {' · '.join(arrend_parts)}.")

    # Aviso obrigatório quando último trimestre tem derivado = 1
    if emissores_derivado or (big4_info and big4_info["ultimo_trimestre_derivado"]):
        derived_targets = emissores_derivado if emissores_derivado else ["BIG4"]
        avisos.append(
            f"Último trimestre contém flag `derivado = 1` (Classe B: desacumulação YTD, Q4 = FY − 9M "
            f"e/ou `CAPEX_total`) em: {', '.join(derived_targets)}."
        )

    # Aviso obrigatório quando há D&A histórico nulo (ou último D&A nulo)
    da_ultimo_nulo_list = [tk for tk, info in emissores.items() if info["da_ultimo_nulo"]]
    if emissores_da_nulo or da_ultimo_nulo_list or (big4_info and big4_info["da_historico_nulos"] > 0):
        parts_da = [f"{tk} ({n} trimestres)" for tk, n in emissores_da_nulo.items()]
        if not parts_da and big4_info and big4_info["da_historico_nulos"] > 0:
            parts_da.append(f"BIG4 ({big4_info['da_historico_nulos']} trimestres)")
        suffix_latest = (
            f" Último trimestre também está sem `D&A` em: {', '.join(da_ultimo_nulo_list)}."
            if da_ultimo_nulo_list
            else ""
        )
        avisos.append(
            f"`D&A` histórico contém valores nulos em {', '.join(parts_da) if parts_da else 'série histórica'} "
            "(tags privadas fora do padrão `us-gaap` no `companyfacts` da SEC)." + suffix_latest
        )

    return {
        "big4": big4_info,
        "emissores": emissores,
        "emissores_capex_cfo_ge_1x": emissores_ge_1x,
        "emissores_acelerando": emissores_acelerando,
        "emissores_derivado_ultimo": emissores_derivado,
        "emissores_da_nulo_historico": emissores_da_nulo,
        "avisos": avisos,
        "bullets": bullets,
    }


def _build_mvp2_executive_summary(scorecard: Mapping[str, Any] | None) -> dict[str, Any]:
    """Gera resumo executivo determinístico do Motor MVP 2 (TESE_GERAL, F1–F5, S1–S5 e top 3 manuais)."""
    if not isinstance(scorecard, Mapping) or not scorecard.get("has_data"):
        return {
            "disponivel": False,
            "veredito": "NAO_EXECUTADO",
            "periodo_referencia": None,
            "data_ref": None,
            "in_sample": None,
            "in_sample_label": None,
            "motivo_tese": "Motor determinístico MVP 2 ainda não executado nesta base local.",
            "counts": {},
            "resumo_f": {},
            "resumo_sinais": {},
            "top_3_inputs_pendentes": [],
            "bullets": [
                "Motor determinístico MVP 2 ainda não executado nesta base local. "
                "Execute `python -m terminal.cli evaluate-mvp2 --db data/ai_terminal.db` para popular `Scorecard & Tese`."
            ],
        }

    tese = scorecard.get("tese_geral") or {}
    tese_det = tese.get("detalhes") or {}
    veredito = str(tese.get("estado") or "INCOMPLETO")
    motivo_tese = str(tese_det.get("motivo") or f"Veredito consolidado: {veredito}.")
    periodo_ref = scorecard.get("periodo_referencia") or tese.get("periodo_referencia") or "N/A"
    data_ref = scorecard.get("data_ref") or tese.get("data_ref") or "N/A"
    in_sample_val = int(scorecard.get("in_sample", 1))
    in_sample_label = str(scorecard.get("in_sample_label") or ("IN-SAMPLE" if in_sample_val == 1 else "PROSPECTIVO"))
    counts = dict(scorecard.get("counts") or {})

    fals_list = list(scorecard.get("falseabilidade") or [])
    sinais_list = list(scorecard.get("sinais") or [])
    checklist = list(scorecard.get("manual_inputs_checklist") or [])
    top_3 = checklist[:3]

    resumo_f: dict[str, dict[str, Any]] = {}
    f_tokens: list[str] = []
    f5_dio_note = ""
    for f in fals_list:
        cid = str(f.get("condicao_id") or "")
        st_f = str(f.get("estado") or "INCOMPLETO")
        det = f.get("detalhes") or {}
        resumo_f[cid] = {
            "estado": st_f,
            "cobertura_ok": int(f.get("cobertura_ok", 0)),
            "trimestres_consecutivos": f.get("trimestres_consecutivos"),
            "motivo": str(det.get("motivo") or ""),
        }
        f_tokens.append(f"`{cid}`: **{st_f}**")
        if cid == "F5":
            dio_arm = det.get("braco_dio_ttm") or {}
            if dio_arm.get("ativo"):
                f5_dio_note = (
                    f" (braço `DIO_TTM` de `F5` **ATIVO** há "
                    f"{dio_arm.get('trimestres_consecutivos', 0)} trimestres)"
                )

    resumo_sinais: dict[str, dict[str, Any]] = {}
    s_tokens: list[str] = []
    ativos_destaque: list[str] = []
    for s in sinais_list:
        code = str(s.get("codigo") or s.get("sinal_id") or "")
        st_s = str(s.get("estado") or "INCOMPLETO")
        ev = s.get("evidencias") or {}
        resumo_sinais[code] = {
            "estado": st_s,
            "cobertura_ok": int(s.get("cobertura_ok", 0)),
            "familias_convergentes": int(s.get("familias_convergentes") or 0),
            "persistencia_obs": int(s.get("persistencia_obs") or 0),
            "n_amostra": s.get("n_amostra"),
            "ic_inferior": s.get("ic_inferior"),
            "ic_superior": s.get("ic_superior"),
            "motivo": str(ev.get("motivo") or ""),
        }
        s_tokens.append(f"`{code}`: **{st_s}**")
        if st_s in ("DISPARADO", "ALERTA", "CANDIDATO") or st_s.startswith("CANDIDATO_"):
            ativos_destaque.append(f"`{code}` ({st_s})")

    bullets: list[str] = [
        (
            f"**Veredito da Tese (`TESE_GERAL`)**: **{veredito}** · "
            f"Período **{periodo_ref}** · `data_ref` **{data_ref}** · Recorte **{in_sample_label}**. "
            f"{motivo_tese}"
        ),
        (
            f"**Falseabilidade (`F1`–`F5`)**: {' · '.join(f_tokens) if f_tokens else 'sem registros'}"
            f"{f5_dio_note}."
        ),
        (
            f"**Sinais Compostos (`S1`–`S5`)**: {' · '.join(s_tokens) if s_tokens else 'sem registros'}"
            + (f" — Ativos: {', '.join(ativos_destaque)}." if ativos_destaque else ".")
        ),
    ]

    if top_3:
        top3_txt = "; ".join(
            f"`{item['input_key']}` (destrava {', '.join(item['itens_bloqueados'])})"
            for item in top_3
        )
        bullets.append(f"**Top 3 pendências em `manual_inputs.yaml`**: {top3_txt}.")
    else:
        bullets.append("**Cobertura de `manual_inputs.yaml`**: sem pendências bloqueando pilares, `F1`–`F5` ou `S1`–`S5`.")

    return {
        "disponivel": True,
        "veredito": veredito,
        "periodo_referencia": periodo_ref,
        "data_ref": data_ref,
        "in_sample": in_sample_val,
        "in_sample_label": in_sample_label,
        "motivo_tese": motivo_tese,
        "counts": counts,
        "resumo_f": resumo_f,
        "resumo_sinais": resumo_sinais,
        "top_3_inputs_pendentes": top_3,
        "bullets": bullets,
    }


def _build_audit_and_limitations(
    status: Mapping[str, Any],
    summary_df: pd.DataFrame,
    ttm_df: pd.DataFrame,
    audit: Mapping[str, Any],
    mvp2_available: bool = False,
) -> dict[str, Any]:
    """Resumo auditável da última coleta, cobertura das 12 cestas, ABBNY, Stooq e lacunas documentadas."""
    ultimo_pregao = status.get("ultimo_pregao") or "N/A"
    ultimo_filed = status.get("ultimo_filed_edgar") or "N/A"
    execucoes = status.get("ultimas_execucoes") or {}

    # Cobertura das 12 cestas
    cestas_esperadas = int(audit.get("cestas_esperadas") or 12)
    if not summary_df.empty and "cesta_codigo" in summary_df.columns:
        total_presente = int(summary_df["cesta_codigo"].nunique())
        status_col = summary_df["status_cobertura"] if "status_cobertura" in summary_df.columns else pd.Series(dtype=str)
        n_ok = int((status_col == "OK").sum()) if not status_col.empty else 0
        n_parcial = int((status_col == "Parcial (IPO)").sum()) if not status_col.empty else 0
        n_incomp = int((status_col == "Incompleto").sum()) if not status_col.empty else 0
        total_gaps = (
            int(summary_df["violacoes_gap"].fillna(0).sum())
            if "violacoes_gap" in summary_df.columns
            else 0
        )
    else:
        total_presente, n_ok, n_parcial, n_incomp, total_gaps = 0, 0, 0, 0, 0

    cobertura_status = (
        f"{total_presente}/{cestas_esperadas} cestas ativas "
        f"({n_ok} OK · {n_parcial} Parcial IPO · {n_incomp} Incompleto · {total_gaps} violações de gap)"
    )

    # Status ABBNY
    abb_raw = audit.get("abb") or {}
    abb_simbolo = abb_raw.get("simbolo_validado") or abb_raw.get("ticker_fonte_preco") or "ABBNY"
    abb_pregoes = int(abb_raw.get("pregoes_coletados") or 0)
    abb_gap_max = abb_raw.get("gap_max_dias_uteis") or 3
    abb_val_status = abb_raw.get("validacao_status")
    if abb_pregoes > 0:
        abb_texto = (
            f"`ABB` validada via **`{abb_simbolo}`** (ADR OTC · tolerância `gap_max = {abb_gap_max}` dias úteis · "
            f"{abb_pregoes} pregões coletados até {abb_raw.get('ultimo_pregao') or ultimo_pregao}"
            + (f" · status `{abb_val_status}`" if abb_val_status else "")
            + ")."
        )
    else:
        abb_texto = (
            f"`ABB` configurada para `{abb_simbolo}` (OTC, `gap_max = {abb_gap_max}` dias úteis), "
            "sem pregões registrados na amostra atual."
        )

    # Status Stooq
    stooq_raw = audit.get("stooq") or {}
    cb_on = bool(stooq_raw.get("circuit_breaker_ativado", False))
    n_falhas = int(stooq_raw.get("falhas_coleta") or 0)
    n_stooq_rows = int(stooq_raw.get("n_precos_stooq") or 0)
    n_pares = int(stooq_raw.get("total_pares_validacao") or 0)
    if cb_on:
        stooq_texto = (
            f"Verificação cruzada **Stooq** interrompida por `STOOQ_CIRCUIT_BREAKER` no `qualidade_dados_log` "
            f"({n_falhas} falhas de coleta; {n_pares} pares comparados), sem afetar a ingestão principal `yfinance`. "
            "Tolerância de desvio permanece `PENDENTE_CALIBRACAO`."
        )
    elif n_pares > 0 or n_stooq_rows > 0:
        stooq_texto = (
            f"Verificação cruzada **Stooq** ativa ({n_stooq_rows} registros · {n_pares} pares auditados; "
            "tolerância `PENDENTE_CALIBRACAO`)."
        )
    else:
        stooq_texto = (
            "Sem pares de verificação cruzada **Stooq** gravados na última coleta "
            "(tolerância `PENDENTE_CALIBRACAO`)."
        )

    # Lacunas documentadas (combinando catálogo conhecido com observação real do TTM)
    msft_da_null = 0
    googl_da_null = 0
    if not ttm_df.empty and {"entidade", "DA_sobre_Receita"}.issubset(ttm_df.columns):
        msft_da_null = int(ttm_df[ttm_df["entidade"] == "MSFT"]["DA_sobre_Receita"].isna().sum())
        googl_da_null = int(ttm_df[ttm_df["entidade"] == "GOOGL"]["DA_sobre_Receita"].isna().sum())

    lacunas: list[str] = [
        (
            f"**D&A histórico incompleto no XBRL padrão:** `MSFT` anterior a `2024Q3` "
            f"({msft_da_null} trimestres TTM nulos) e `GOOGL` anterior a `2023Q1` "
            f"({googl_da_null} trimestres TTM nulos) usavam tags de extensão privada fora do `us-gaap` padrão."
        ),
        (
            "**`GOOGL` `CAPEX_arrend_fin = 0` (2020Q1–2023Q4):** ausência de divulgação em tag XBRL "
            "registrada explicitamente como `0` derivado (Classe B) no `qualidade_dados_log`."
        ),
        (
            "**Cobertura parcial por desenho no MVP 1:** `CRWV` tem histórico pós-IPO curto; "
            "`TSM`, `ASML` e `ASX` (IFRS) e `ABB`/`FANUY` (OTC) operam apenas em Camada A até entrada "
            "dos 3 campos manuais/FX no MVP 2."
        ),
        (
            "**Calibração estatística (`PENDENTE_CALIBRACAO`):** com `N < 12` observações fora da "
            "amostra, o terminal mantém calibração conservadora em nível/tendência; "
            + (
                "o motor determinístico MVP 2 (`P1`–`P6`, `F1`–`F5`, `S1`–`S5`) está ativo e exibe "
                "`INCOMPLETO` para qualquer regra sem cobertura completa em `manual_inputs.yaml`."
                if mvp2_available
                else "motor determinístico `F1`–`F5` e `S1`–`S5` entra ao executar `evaluate-mvp2`."
            )
        ),
    ]

    bullets = [
        f"**Última coleta local:** pregão Camada A em **{ultimo_pregao}** · último filing SEC (`filed`) em **{ultimo_filed}**.",
        f"**Cobertura das cestas:** {cobertura_status}.",
        f"**Status `ABBNY`:** {abb_texto}",
        f"**Status `Stooq`:** {stooq_texto}",
    ]

    return {
        "ultima_coleta": {
            "ultimo_pregao": ultimo_pregao,
            "ultimo_filed_edgar": ultimo_filed,
            "execucoes": dict(execucoes),
        },
        "cobertura_cestas": {
            "total_esperado": cestas_esperadas,
            "total_presente": total_presente,
            "ok": n_ok,
            "parcial_ipo": n_parcial,
            "incompleto": n_incomp,
            "total_gaps": total_gaps,
            "status_resumo": cobertura_status,
        },
        "status_abbny": {
            "simbolo_validado": abb_simbolo,
            "otc": bool(abb_raw.get("otc", True)),
            "gap_max_dias_uteis": abb_gap_max,
            "pregoes_coletados": abb_pregoes,
            "validacao_status": abb_val_status,
            "status_texto": abb_texto,
        },
        "status_stooq": {
            "circuit_breaker_ativado": cb_on,
            "falhas_coleta": n_falhas,
            "n_precos_stooq": n_stooq_rows,
            "total_pares_validacao": n_pares,
            "status_texto": stooq_texto,
        },
        "lacunas_documentadas": lacunas,
        "bullets": bullets,
    }


def build_terminal_readings(snapshot: Mapping[str, Any] | None) -> dict[str, Any]:
    """Gera blocos determinísticos de leitura atual a partir de um snapshot de ``read_model.py``.

    Parâmetros esperados em ``snapshot`` (todos opcionais e resilientes a ``None``/vazios):
    - ``status``: saída de ``load_db_status``
    - ``series_diarias``: saída ``series_df`` de ``load_baskets_daily``
    - ``baskets_summary``: saída de ``load_baskets_summary_and_rs``
    - ``hyperscalers_ttm``: saída de ``load_hyperscalers_ttm``
    - ``audit``: saída de ``load_audit_diagnostics``
    - ``mvp2_scorecard``: saída de ``load_mvp2_scorecard`` (opcional; compatível com bancos sem MVP 2)
    """
    snap = snapshot or {}
    status = snap.get("status") if isinstance(snap.get("status"), Mapping) else {}
    audit = snap.get("audit") if isinstance(snap.get("audit"), Mapping) else {}
    mvp2_raw = snap.get("mvp2_scorecard") if isinstance(snap.get("mvp2_scorecard"), Mapping) else None
    summary_df = _as_dataframe(snap.get("baskets_summary"))
    series_df = _as_dataframe(snap.get("series_diarias"))
    ttm_df = _as_dataframe(snap.get("hyperscalers_ttm"))

    motor_mvp2 = _build_mvp2_executive_summary(mvp2_raw)
    lideranca = _build_chain_leadership(summary_df)
    spreads = _build_key_spreads(series_df, summary_df)
    big4 = _build_big4_xray(ttm_df)
    auditoria = _build_audit_and_limitations(
        status,
        summary_df,
        ttm_df,
        audit,
        mvp2_available=bool(motor_mvp2.get("disponivel")),
    )

    return {
        "regra_r4_aviso": REGRA_R4_AVISO,
        "motor_mvp2": motor_mvp2,
        "lideranca_cadeia": lideranca,
        "spreads_chave": spreads,
        "raio_x_big4": big4,
        "auditoria_limitacoes": auditoria,
    }
