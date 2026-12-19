"""Testes unitários offline (dados sintéticos) para glossário, leituras determinísticas e aba 4."""

from __future__ import annotations

import math
import re
import time
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from terminal.explanations import (
    REGRA_R4_AVISO,
    build_terminal_readings,
)
from terminal.glossario import (
    CESTAS_POR_CODIGO,
    GUIA_CESTAS,
    MAPA_FALSEABILIDADE,
    MAPA_SINAIS_COMPOSTOS,
    MATRIZ_CENARIOS_CAUSAIS,
    METRICAS_GLOSSARIO,
    filter_glossary_entries,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
UNIVERSO_YAML_PATH = PROJECT_ROOT / "config" / "universo.yaml"
STREAMLIT_APP_PATH = PROJECT_ROOT / "app" / "streamlit_app.py"
LIVE_DB_PATH = PROJECT_ROOT / "data" / "ai_terminal.db"


def _load_universo_basket_codes() -> set[str]:
    """Lê os 12 códigos de cesta diretamente de ``config/universo.yaml``."""
    raw = UNIVERSO_YAML_PATH.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore[import-not-found]

        data = yaml.safe_load(raw)
        return {str(c["codigo"]) for c in data["cestas"]}
    except ModuleNotFoundError:
        # Fallback puro para ambientes com Streamlit sem PyYAML instalado
        section = raw.split("\nativos:", 1)[0].split("\ncestas:", 1)[1]
        return set(re.findall(r"^\s*-\s*codigo:\s*([A-Z0-9_]+)\s*$", section, flags=re.MULTILINE))


def _make_synthetic_baskets_summary() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "cesta_codigo": "CIBERSEGURANCA",
                "nome": "Cibersegurança",
                "grupo": "CENTRAL",
                "ret_1m": 0.22,
                "spread_sp500_1m": 0.21,
                "ret_3m": 0.15,
                "spread_sp500_3m": 0.12,
                "ret_12m": 0.80,
                "spread_sp500_12m": 0.70,
                "status_cobertura": "OK",
                "violacoes_gap": 0,
            },
            {
                "cesta_codigo": "REDES_OPTICA",
                "nome": "Redes e Óptica",
                "grupo": "CENTRAL",
                "ret_1m": 0.18,
                "spread_sp500_1m": 0.17,
                "ret_3m": 0.10,
                "spread_sp500_3m": 0.07,
                "ret_12m": 0.65,
                "spread_sp500_12m": 0.55,
                "status_cobertura": "OK",
                "violacoes_gap": 0,
            },
            {
                "cesta_codigo": "SW_USAGE_BASED",
                "nome": "Software Usage-Based",
                "grupo": "CENTRAL",
                "ret_1m": 0.12,
                "spread_sp500_1m": 0.11,
                "ret_3m": 0.08,
                "spread_sp500_3m": 0.05,
                "ret_12m": 0.40,
                "spread_sp500_12m": 0.30,
                "status_cobertura": "OK",
                "violacoes_gap": 0,
            },
            {
                "cesta_codigo": "COMPUTE_FOUNDRY",
                "nome": "Compute & Foundry",
                "grupo": "CENTRAL",
                "ret_1m": -0.02,
                "spread_sp500_1m": -0.03,
                "ret_3m": -0.04,
                "spread_sp500_3m": -0.07,
                "ret_12m": 0.50,
                "spread_sp500_12m": 0.40,
                "status_cobertura": "OK",
                "violacoes_gap": 0,
            },
            {
                "cesta_codigo": "HYPERSCALERS",
                "nome": "Hyperscalers",
                "grupo": "CENTRAL",
                "ret_1m": 0.03,
                "spread_sp500_1m": 0.02,
                "ret_3m": 0.02,
                "spread_sp500_3m": -0.01,
                "ret_12m": 0.18,
                "spread_sp500_12m": 0.08,
                "status_cobertura": "OK",
                "violacoes_gap": 0,
            },
            {
                "cesta_codigo": "SW_INCUMBENTES",
                "nome": "Software Incumbentes",
                "grupo": "CENTRAL",
                "ret_1m": -0.10,
                "spread_sp500_1m": -0.11,
                "ret_3m": -0.20,
                "spread_sp500_3m": -0.23,
                "ret_12m": -0.15,
                "spread_sp500_12m": -0.25,
                "status_cobertura": "OK",
                "violacoes_gap": 0,
            },
            {
                "cesta_codigo": "MEMORIA_PACKAGING",
                "nome": "Memória",
                "grupo": "CENTRAL",
                "ret_1m": 0.05,
                "spread_sp500_1m": 0.04,
                "ret_3m": -0.09,
                "spread_sp500_3m": -0.12,
                "ret_12m": 0.55,
                "spread_sp500_12m": 0.45,
                "status_cobertura": "OK",
                "violacoes_gap": 0,
            },
            {
                "cesta_codigo": "ENERGIA_ELETRICA",
                "nome": "Energia",
                "grupo": "CENTRAL",
                "ret_1m": 0.04,
                "spread_sp500_1m": 0.03,
                "ret_3m": -0.06,
                "spread_sp500_3m": -0.09,
                "ret_12m": 0.25,
                "spread_sp500_12m": 0.15,
                "status_cobertura": "OK",
                "violacoes_gap": 0,
            },
            {
                "cesta_codigo": "ESTENDIDA_CREDITO",
                "nome": "Estendida / Crédito",
                "grupo": "ESTENDIDA",
                "ret_1m": -0.08,
                "spread_sp500_1m": -0.09,
                "ret_3m": -0.18,
                "spread_sp500_3m": -0.21,
                "ret_12m": -0.10,
                "spread_sp500_12m": -0.20,
                "status_cobertura": "Parcial (IPO)",
                "violacoes_gap": 0,
            },
            {
                "cesta_codigo": "ROBOTICA",
                "nome": "Robótica",
                "grupo": "SATELITE",
                "ret_1m": 0.01,
                "spread_sp500_1m": 0.00,
                "ret_3m": 0.00,
                "spread_sp500_3m": -0.03,
                "ret_12m": 0.05,
                "spread_sp500_12m": -0.05,
                "status_cobertura": "OK",
                "violacoes_gap": 0,
            },
            {
                "cesta_codigo": "CTRL_SP500_EW",
                "nome": "Controle RSP",
                "grupo": "CONTROLE",
                "ret_1m": 0.01,
                "spread_sp500_1m": 0.00,
                "ret_3m": 0.03,
                "spread_sp500_3m": 0.00,
                "ret_12m": 0.10,
                "spread_sp500_12m": 0.00,
                "status_cobertura": "OK",
                "violacoes_gap": 0,
            },
            {
                "cesta_codigo": "CTRL_SEMIS_EX_CESTA",
                "nome": "Controle Semis",
                "grupo": "CONTROLE",
                "ret_1m": 0.02,
                "spread_sp500_1m": 0.01,
                "ret_3m": -0.02,
                "spread_sp500_3m": -0.05,
                "ret_12m": 0.20,
                "spread_sp500_12m": 0.10,
                "status_cobertura": "OK",
                "violacoes_gap": 0,
            },
        ]
    )


def _make_synthetic_hyperscalers_ttm() -> pd.DataFrame:
    rows: list[dict[str, Any]] = [
        # BIG4
        {
            "entidade": "BIG4",
            "periodo": "2026Q2",
            "ano_calendario": 2026,
            "trimestre_calendario": 2,
            "filed_at": "2026-07-31",
            "CAPEX_total_TTM": 500e9,
            "CAPEX_arrend_fin_TTM": 30e9,
            "CFO_TTM": 600e9,
            "CAPEX_sobre_CFO": 500 / 600,
            "DA_sobre_Receita": 0.088,
            "FCF_Margin_Exibicao": 0.12,
            "tem_derivado_trimestre": True,
            "cobertura_ok": 1,
        },
        {
            "entidade": "BIG4",
            "periodo": "2026Q3",
            "ano_calendario": 2026,
            "trimestre_calendario": 3,
            "filed_at": "2026-10-30",
            "CAPEX_total_TTM": 620e9,
            "CAPEX_arrend_fin_TTM": 31e9,
            "CFO_TTM": 640e9,
            "CAPEX_sobre_CFO": 620 / 640,
            "DA_sobre_Receita": 0.095,
            "FCF_Margin_Exibicao": 0.03,
            "tem_derivado_trimestre": True,
            "cobertura_ok": 1,
        },
        # MSFT (histórico com D&A nulo, acelerando, abaixo de 1.0x)
        {
            "entidade": "MSFT",
            "periodo": "2026Q2",
            "ano_calendario": 2026,
            "trimestre_calendario": 2,
            "filed_at": "2026-07-29",
            "CAPEX_total_TTM": 130e9,
            "CAPEX_arrend_fin_TTM": 20e9,
            "CFO_TTM": 180e9,
            "CAPEX_sobre_CFO": 130 / 180,
            "DA_sobre_Receita": None,
            "FCF_Margin_Exibicao": 0.15,
            "tem_derivado_trimestre": True,
            "cobertura_ok": 1,
        },
        {
            "entidade": "MSFT",
            "periodo": "2026Q3",
            "ano_calendario": 2026,
            "trimestre_calendario": 3,
            "filed_at": "2026-10-28",
            "CAPEX_total_TTM": 150e9,
            "CAPEX_arrend_fin_TTM": 22.5e9,
            "CFO_TTM": 190e9,
            "CAPEX_sobre_CFO": 150 / 190,
            "DA_sobre_Receita": 0.11,
            "FCF_Margin_Exibicao": 0.12,
            "tem_derivado_trimestre": True,
            "cobertura_ok": 1,
        },
        # AMZN (acima de 1.0x e acelerando)
        {
            "entidade": "AMZN",
            "periodo": "2026Q2",
            "ano_calendario": 2026,
            "trimestre_calendario": 2,
            "filed_at": "2026-07-31",
            "CAPEX_total_TTM": 170e9,
            "CAPEX_arrend_fin_TTM": 4e9,
            "CFO_TTM": 160e9,
            "CAPEX_sobre_CFO": 170 / 160,
            "DA_sobre_Receita": 0.095,
            "FCF_Margin_Exibicao": -0.015,
            "tem_derivado_trimestre": True,
            "cobertura_ok": 1,
        },
        {
            "entidade": "AMZN",
            "periodo": "2026Q3",
            "ano_calendario": 2026,
            "trimestre_calendario": 3,
            "filed_at": "2026-10-30",
            "CAPEX_total_TTM": 210e9,
            "CAPEX_arrend_fin_TTM": 4.2e9,
            "CFO_TTM": 165e9,
            "CAPEX_sobre_CFO": 210 / 165,
            "DA_sobre_Receita": 0.10,
            "FCF_Margin_Exibicao": -0.06,
            "tem_derivado_trimestre": True,
            "cobertura_ok": 1,
        },
        # GOOGL (exatamente em 1.00x para testar fronteira >= 1.0x, desacelerando ou igual)
        {
            "entidade": "GOOGL",
            "periodo": "2026Q2",
            "ano_calendario": 2026,
            "trimestre_calendario": 2,
            "filed_at": "2026-07-23",
            "CAPEX_total_TTM": 120e9,
            "CAPEX_arrend_fin_TTM": 2e9,
            "CFO_TTM": 160e9,
            "CAPEX_sobre_CFO": 0.75,
            "DA_sobre_Receita": float("nan"),
            "FCF_Margin_Exibicao": 0.10,
            "tem_derivado_trimestre": False,
            "cobertura_ok": 1,
        },
        {
            "entidade": "GOOGL",
            "periodo": "2026Q3",
            "ano_calendario": 2026,
            "trimestre_calendario": 3,
            "filed_at": "2026-10-29",
            "CAPEX_total_TTM": 160e9,
            "CAPEX_arrend_fin_TTM": 3.2e9,
            "CFO_TTM": 160e9,
            "CAPEX_sobre_CFO": 1.0,
            "DA_sobre_Receita": 0.06,
            "FCF_Margin_Exibicao": 0.0,
            "tem_derivado_trimestre": False,
            "cobertura_ok": 1,
        },
        # META (abaixo de 1.0x e desacelerando QoQ)
        {
            "entidade": "META",
            "periodo": "2026Q2",
            "ano_calendario": 2026,
            "trimestre_calendario": 2,
            "filed_at": "2026-07-30",
            "CAPEX_total_TTM": 100e9,
            "CAPEX_arrend_fin_TTM": 2e9,
            "CFO_TTM": 120e9,
            "CAPEX_sobre_CFO": 100 / 120,
            "DA_sobre_Receita": 0.10,
            "FCF_Margin_Exibicao": 0.10,
            "tem_derivado_trimestre": False,
            "cobertura_ok": 1,
        },
        {
            "entidade": "META",
            "periodo": "2026Q3",
            "ano_calendario": 2026,
            "trimestre_calendario": 3,
            "filed_at": "2026-10-22",
            "CAPEX_total_TTM": 95e9,
            "CAPEX_arrend_fin_TTM": 1.9e9,
            "CFO_TTM": 125e9,
            "CAPEX_sobre_CFO": 95 / 125,
            "DA_sobre_Receita": 0.102,
            "FCF_Margin_Exibicao": 0.14,
            "tem_derivado_trimestre": False,
            "cobertura_ok": 1,
        },
    ]
    return pd.DataFrame(rows)


def test_glossary_completeness_against_universo_yaml_and_contract() -> None:
    yaml_codes = _load_universo_basket_codes()
    assert len(yaml_codes) == 12

    glossary_codes = {item["codigo"] for item in GUIA_CESTAS}
    assert glossary_codes == yaml_codes
    assert set(CESTAS_POR_CODIGO.keys()) == yaml_codes

    # Confirma controles e exclusões fora do score central
    for non_score in ("CTRL_SP500_EW", "CTRL_SEMIS_EX_CESTA", "ESTENDIDA_CREDITO", "ROBOTICA"):
        assert CESTAS_POR_CODIGO[non_score]["entra_no_score"] is False

    # Confirma dicionário de métricas essenciais
    metric_ids = {m["id"] for m in METRICAS_GLOSSARIO}
    for required_id in (
        "EW_DIARIO_V1",
        "FORCA_RELATIVA",
        "TTM",
        "CALENDARIZACAO_FISCAL",
        "YTD_E_Q4_DERIVADO",
        "CAPEX_ARREND_FIN",
        "CAPEX_SOBRE_CFO",
        "DA_SOBRE_RECEITA",
        "FCF_MARGIN_EXIBICAO",
        "CLOSE_BRUTO_FATOR_AJUSTE",
        "CLASSES_EVIDENCIA",
        "POINT_IN_TIME_FILED",
    ):
        assert required_id in metric_ids

    # Matriz de cenários causais (>= 6 cenários reais)
    assert len(MATRIZ_CENARIOS_CAUSAIS) >= 6
    for row in MATRIZ_CENARIOS_CAUSAIS:
        assert row["padrao_observado"]
        assert row["leitura_economica"]
        assert row["armadilha_nao_conclui"]
        assert row["confirmar_camada_b"]

    # Mapa da tese: F1-F5 e S1-S5 completos com status MVP explícito
    assert [f["id"] for f in MAPA_FALSEABILIDADE] == ["F1", "F2", "F3", "F4", "F5"]
    assert [s["id"] for s in MAPA_SINAIS_COMPOSTOS] == ["S1", "S2", "S3", "S4", "S5"]
    for item in (*MAPA_FALSEABILIDADE, *MAPA_SINAIS_COMPOSTOS):
        assert item["status_mvp"]
        assert item["dados_ativos_mvp1"]
        assert item["entra_mvp2"]

    # Busca insensível a acentos e categoria funciona
    f3_hits = filter_glossary_entries(categoria="Falseabilidade (F1–F5)", query="financiamento externo")
    assert any(h["id"] == "F3" for h in f3_hits)
    q4_hits = filter_glossary_entries(categoria="Tudo", query="Q4 derivado")
    assert any(h["id"] == "YTD_E_Q4_DERIVADO" for h in q4_hits)


def test_explanations_detects_capex_cfo_ge_1x_acceleration_derived_and_da_nulls() -> None:
    snapshot = {
        "status": {"ultimo_pregao": "2026-12-18", "ultimo_filed_edgar": "2026-10-30"},
        "baskets_summary": _make_synthetic_baskets_summary(),
        "hyperscalers_ttm": _make_synthetic_hyperscalers_ttm(),
        "audit": {
            "cestas_esperadas": 12,
            "abb": {
                "simbolo_validado": "ABBNY",
                "otc": True,
                "gap_max_dias_uteis": 3,
                "pregoes_coletados": 300,
                "validacao_status": "VALIDADO_FALLBACK_CONFIGURADO",
            },
            "stooq": {
                "circuit_breaker_ativado": True,
                "falhas_coleta": 3,
                "n_precos_stooq": 0,
                "total_pares_validacao": 0,
            },
        },
    }

    readings = build_terminal_readings(snapshot)
    big4 = readings["raio_x_big4"]

    # AMZN (1.27x) e GOOGL (1.00x exato) devem ser destacados com CAPEX/CFO >= 1.0x
    assert big4["emissores_capex_cfo_ge_1x"] == ["AMZN", "GOOGL"]
    assert big4["emissores"]["AMZN"]["acima_1x"] is True
    assert big4["emissores"]["GOOGL"]["acima_1x"] is True
    assert big4["emissores"]["MSFT"]["acima_1x"] is False
    assert big4["emissores"]["META"]["acima_1x"] is False

    # Aceleração QoQ: MSFT, AMZN, GOOGL sobem; META cai
    assert big4["emissores_acelerando"] == ["MSFT", "AMZN", "GOOGL"]
    assert big4["emissores"]["META"]["acelerando_capex_cfo"] is False

    # Peso de arrendamento financeiro calculado corretamente (MSFT: 22.5B / 150B = 15%)
    assert math.isclose(big4["emissores"]["MSFT"]["peso_arrend_fin"], 0.15, rel_tol=1e-6)

    # Flags de derivado = 1 e D&A nulo histórico reportados nos avisos
    assert "MSFT" in big4["emissores_derivado_ultimo"]
    assert "AMZN" in big4["emissores_derivado_ultimo"]
    assert big4["emissores_da_nulo_historico"] == {"MSFT": 1, "GOOGL": 1}

    avisos_joined = "\n".join(big4["avisos"])
    assert "CAPEX/CFO >= 1.0x" in avisos_joined
    assert "derivado = 1" in avisos_joined
    assert "D&A" in avisos_joined

    # Auditoria resume ABBNY e circuit breaker do Stooq
    aud = readings["auditoria_limitacoes"]
    assert aud["cobertura_cestas"]["total_presente"] == 12
    assert "ABBNY" in aud["status_abbny"]["status_texto"]
    assert "STOOQ_CIRCUIT_BREAKER" in aud["status_stooq"]["status_texto"]


def test_explanations_spreads_direction_leadership_and_mandatory_r4_guard() -> None:
    snapshot = {
        "baskets_summary": _make_synthetic_baskets_summary(),
        "hyperscalers_ttm": _make_synthetic_hyperscalers_ttm(),
    }

    readings = build_terminal_readings(snapshot)

    # Liderança 1M/3M/12M: Top 2 e Bottom 2 apenas entre cestas CENTRAL
    lid_3m = readings["lideranca_cadeia"]["janelas"]["3M"]
    assert [x["cesta_codigo"] for x in lid_3m["top_abs"]] == ["CIBERSEGURANCA", "REDES_OPTICA"]
    assert [x["cesta_codigo"] for x in lid_3m["bottom_abs"]] == ["SW_INCUMBENTES", "MEMORIA_PACKAGING"]
    assert [x["cesta_codigo"] for x in lid_3m["top_vs_rsp"]] == ["CIBERSEGURANCA", "REDES_OPTICA"]

    # Spreads-chave (janela principal 3M):
    # SW_USAGE_BASED (+8%) vs COMPUTE_FOUNDRY (-4%) => +12 p.p. (positivo)
    # SW_USAGE_BASED (+8%) vs SW_INCUMBENTES (-20%) => +28 p.p. (positivo)
    # ESTENDIDA_CREDITO (-18%) vs HYPERSCALERS (+2%) => -20 p.p. (negativo)
    spreads = readings["spreads_chave"]
    pares_by_id = {p["id"]: p for p in spreads["pares"]}
    assert set(pares_by_id.keys()) == {
        "usage_vs_compute",
        "usage_vs_incumbentes",
        "credito_vs_hyperscalers",
    }

    assert pares_by_id["usage_vs_compute"]["direcao"] == "positivo"
    assert math.isclose(pares_by_id["usage_vs_compute"]["spread_principal"], 0.12, abs_tol=1e-9)

    assert pares_by_id["usage_vs_incumbentes"]["direcao"] == "positivo"
    assert math.isclose(pares_by_id["usage_vs_incumbentes"]["spread_principal"], 0.28, abs_tol=1e-9)

    assert pares_by_id["credito_vs_hyperscalers"]["direcao"] == "negativo"
    assert math.isclose(pares_by_id["credito_vs_hyperscalers"]["spread_principal"], -0.20, abs_tol=1e-9)

    # Trava obrigatória da Regra R4 (Camada A) presente no topo, no bloco e em cada spread
    assert readings["regra_r4_aviso"] == REGRA_R4_AVISO
    assert "Regra R4" in spreads["regra_r4_aviso"]
    assert "Camada A" in spreads["regra_r4_aviso"]
    for par in spreads["pares"]:
        assert "Regra R4" in par["aviso_r4"]
        assert "Camada A" in par["leitura"]


def test_explanations_handles_nulls_nan_zero_denominators_and_empty_snapshot_without_crash() -> None:
    # 1. Snapshot None / vazio
    empty_readings = build_terminal_readings(None)
    assert "Regra R4" in empty_readings["regra_r4_aviso"]
    assert len(empty_readings["spreads_chave"]["pares"]) == 3
    for par in empty_readings["spreads_chave"]["pares"]:
        assert par["direcao"] == "indisponivel"
        assert "Regra R4" in par["leitura"]
    assert empty_readings["raio_x_big4"]["big4"] is None

    # 2. Snapshot com NULLs / NaNs / CAPEX_total_TTM == 0
    null_summary = pd.DataFrame(
        [
            {
                "cesta_codigo": "SW_USAGE_BASED",
                "grupo": "CENTRAL",
                "ret_1m": None,
                "spread_sp500_1m": float("nan"),
                "ret_3m": None,
                "spread_sp500_3m": None,
                "ret_12m": float("nan"),
                "spread_sp500_12m": None,
                "status_cobertura": "Incompleto",
                "violacoes_gap": None,
            },
            {
                "cesta_codigo": "COMPUTE_FOUNDRY",
                "grupo": "CENTRAL",
                "ret_1m": float("nan"),
                "spread_sp500_1m": None,
                "ret_3m": None,
                "spread_sp500_3m": None,
                "ret_12m": None,
                "spread_sp500_12m": None,
                "status_cobertura": "Incompleto",
                "violacoes_gap": None,
            },
        ]
    )
    null_ttm = pd.DataFrame(
        [
            {
                "entidade": "BIG4",
                "periodo": "2026Q3",
                "ano_calendario": 2026,
                "trimestre_calendario": 3,
                "filed_at": None,
                "CAPEX_total_TTM": 0.0,
                "CAPEX_arrend_fin_TTM": None,
                "CFO_TTM": None,
                "CAPEX_sobre_CFO": float("nan"),
                "DA_sobre_Receita": None,
                "FCF_Margin_Exibicao": None,
                "tem_derivado_trimestre": None,
                "cobertura_ok": 1,
            },
            {
                "entidade": "MSFT",
                "periodo": "2026Q3",
                "ano_calendario": 2026,
                "trimestre_calendario": 3,
                "filed_at": None,
                "CAPEX_total_TTM": None,
                "CAPEX_arrend_fin_TTM": float("nan"),
                "CFO_TTM": float("nan"),
                "CAPEX_sobre_CFO": None,
                "DA_sobre_Receita": None,
                "FCF_Margin_Exibicao": None,
                "tem_derivado_trimestre": True,
                "cobertura_ok": 0,
            },
        ]
    )

    readings = build_terminal_readings(
        {
            "status": {},
            "baskets_summary": null_summary,
            "hyperscalers_ttm": null_ttm,
            "audit": {},
        }
    )
    assert readings["raio_x_big4"]["big4"]["peso_arrend_fin"] is None
    assert readings["raio_x_big4"]["big4"]["capex_sobre_cfo"] is None
    assert readings["raio_x_big4"]["emissores"]["MSFT"]["da_ultimo_nulo"] is True
    assert readings["raio_x_big4"]["emissores_capex_cfo_ge_1x"] == []


def test_streamlit_apptest_smoke_fourth_tab_and_under_3s() -> None:
    streamlit_testing = pytest.importorskip("streamlit.testing.v1")
    if not LIVE_DB_PATH.exists():
        pytest.skip("Base local data/ai_terminal.db ausente para smoke test do Streamlit.")

    AppTest = streamlit_testing.AppTest

    t0 = time.perf_counter()
    at = AppTest.from_file(str(STREAMLIT_APP_PATH), default_timeout=10).run()
    initial_elapsed = time.perf_counter() - t0
    assert not at.exception
    assert len(at.tabs) == 4
    assert initial_elapsed < 3.0, f"Carga inicial excedeu 3s: {initial_elapsed:.2f}s"

    # Abre a 4ª aba ("Leitura & Glossário") via session_state da chave mvp1_tabs
    tab4_label = ":material/menu_book: Leitura & Glossário"
    t1 = time.perf_counter()
    at.session_state["mvp1_tabs"] = tab4_label
    at.run()
    tab4_elapsed = time.perf_counter() - t1

    assert not at.exception
    assert tab4_elapsed < 3.0, f"Carga da aba Leitura & Glossário excedeu 3s: {tab4_elapsed:.2f}s"
    assert any("Leitura atual do terminal" in s.value for s in at.subheader)
    assert any("Como interpretar cruzamentos" in s.value for s in at.subheader)
    assert any("Glossário interativo" in s.value for s in at.subheader)

    # Interage com o filtro de categoria e a busca do glossário
    at.segmented_control(key="glossario_categoria").set_value("Falseabilidade (F1–F5)").run()
    assert not at.exception

    at.text_input(key="glossario_busca").set_value("F3").run()
    assert not at.exception
    assert len(at.table) >= 2
