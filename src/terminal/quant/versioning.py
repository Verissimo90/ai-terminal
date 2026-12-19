"""Pré-registro canônico, congelamento de parâmetros e verificação de integridade (KS5_PREREG).

Responsabilidades (§3.4, §4.1–§4.4 SPEC_QUANT.md):
- Construir o documento canônico ``prereg_v1.json`` congelado em ``frozen_asof`` sobre ``DESCRIPTIVE``
  (14 quantis de regime + 9 parâmetros/base-rates de eventos E1–E5 + 10 constantes pré-registradas).
- Calcular ``preregistration_sha256`` sobre JSON canônico (chaves ordenadas, UTF-8, LF).
- Persistir idempotentemente em ``preregistration_log`` (``PREREG``), ``regime_definitions`` e
  ``quant_param_frozen``.
- Verificar integridade contra o banco: qualquer adulteração de 1 byte em ``regime_definitions`` ou
  ``quant_param_frozen`` dispara violação (``KS5_PREREG`` + exit ``5``).
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

from terminal.quant.contracts import (
    B_STALE_DAYS,
    C_MIN_ASSET_RATIO,
    C_MIN_ASSETS_CAP,
    C_MIN_BASKETS,
    C_MIN_CENTRAL,
    C_MIN_WINDOW_COV,
    CEILING_LEVELS,
    CI_METHOD,
    FACTOR_CODES,
    FROZEN_EVENT_PARAM_KEYS,
    FROZEN_REGIME_PARAM_KEYS,
    HYSTERESIS_ESTRESSE_ENTRY_DAYS,
    HYSTERESIS_ESTRESSE_EXIT_DAYS,
    HYSTERESIS_NORMAL_ENTRY_DAYS,
    KS1_MISSING_ASSET_RATIO,
    KS3_DRIFT_CONSECUTIVE_DAYS,
    KS4_FALSE_ALARM_WINDOW,
    KS6_INVALID_CENTRAL_CONSECUTIVE_DAYS,
    KS_REARM_CLEAN_DAYS,
    KS_TRIGGERS,
    LATE_COMPUTE_MAX_DAYS,
    MIN_ELIGIBLE_N,
    OFFDIAG_TOLERANCE,
    PREREG_CONSTANT_PARAMS,
    REGIME_CODES,
    REGIME_VERSION,
    SIGNAL_VERSION,
    VALID_TESE_GERAL_DOMAIN,
    VIF_TOLERANCE,
    WILSON_Z_95,
    WINDOW_DESCRIPTIVE,
    WINDOW_VALIDATED,
    QuantArgsError,
    QuantPreregMismatchError,
    utc_now_iso,
)
from terminal.quant.io.writer import QuantWriter
from terminal.quant.stats.universe import compute_central_ew_returns

ANNUALIZATION_SQRT = math.sqrt(252.0)
_MIN_21 = math.ceil(C_MIN_WINDOW_COV * 21)
_MIN_N_OBS_DESCRIPTIVE = 250


def default_regime_definitions_spec() -> list[dict[str, Any]]:
    """Definições canônicas imutáveis dos 5 regimes (§3.4 SPEC_QUANT.md)."""
    defs = [
        {
            "regime_code": "ESTRESSE",
            "priority_rank": 1,
            "entry_min_days": HYSTERESIS_ESTRESSE_ENTRY_DAYS,
            "exit_min_days": HYSTERESIS_ESTRESSE_EXIT_DAYS,
            "base_ceiling": "DEFENSIVA",
            "condition": {
                "all": [
                    {"var": "VOL_C", "op": ">=", "param": "VOL_C.q90"},
                    {"var": "CORR_C", "op": ">=", "param": "CORR_C.q80"},
                    {"var": "BR63_C", "op": "<=", "param": "BR63_C.q30"},
                ]
            },
        },
        {
            "regime_code": "DETERIORACAO",
            "priority_rank": 2,
            "entry_min_days": HYSTERESIS_NORMAL_ENTRY_DAYS,
            "exit_min_days": HYSTERESIS_NORMAL_ENTRY_DAYS,
            "base_ceiling": "DEFENSIVA",
            "condition": {
                "all": [
                    {"var": "DEPTH_C", "op": ">=", "param": "DEPTH_C.q80"},
                    {"var": "BR200_C", "op": "<=", "param": "BR200_C.q30"},
                    {"var": "IRSPX_C", "op": "<", "value": 0.0},
                ]
            },
        },
        {
            "regime_code": "ROTACAO_DISPERSAO",
            "priority_rank": 3,
            "entry_min_days": HYSTERESIS_NORMAL_ENTRY_DAYS,
            "exit_min_days": HYSTERESIS_NORMAL_ENTRY_DAYS,
            "base_ceiling": "REDUZIDA",
            "condition": {
                "all": [
                    {"var": "DISP63", "op": ">=", "param": "DISP63.q80"},
                    {"var": "CORR_C", "op": "<=", "param": "CORR_C.q50"},
                ]
            },
        },
        {
            "regime_code": "CONCENTRACAO",
            "priority_rank": 4,
            "entry_min_days": HYSTERESIS_NORMAL_ENTRY_DAYS,
            "exit_min_days": HYSTERESIS_NORMAL_ENTRY_DAYS,
            "base_ceiling": "REDUZIDA",
            "condition": {
                "all": [
                    {"var": "SPREAD63", "op": ">=", "param": "SPREAD63.q80"},
                    {"var": "BR63_C", "op": "<=", "param": "BR63_C.q50"},
                ]
            },
        },
        {
            "regime_code": "EXPANSAO",
            "priority_rank": 5,
            "entry_min_days": HYSTERESIS_NORMAL_ENTRY_DAYS,
            "exit_min_days": HYSTERESIS_NORMAL_ENTRY_DAYS,
            "base_ceiling": "PLENA",
            "condition": {
                "complement_of": [
                    "ESTRESSE",
                    "DETERIORACAO",
                    "ROTACAO_DISPERSAO",
                    "CONCENTRACAO",
                ],
                "positive_confirmation": {
                    "all": [
                        {"var": "BR63_C", "op": ">=", "param": "BR63_C.q50"},
                        {"var": "VOL_C", "op": "<=", "param": "VOL_C.q70"},
                        {"var": "DEPTH_C", "op": "<=", "param": "DEPTH_C.q50"},
                    ]
                },
            },
        },
    ]
    out: list[dict[str, Any]] = []
    for d in defs:
        cond_str = json.dumps(d["condition"], sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        out.append(
            {
                "regime_code": d["regime_code"],
                "priority_rank": int(d["priority_rank"]),
                "entry_min_days": int(d["entry_min_days"]),
                "exit_min_days": int(d["exit_min_days"]),
                "base_ceiling": d["base_ceiling"],
                "condition_json": cond_str,
            }
        )
    return out


def default_static_prereg_sections() -> dict[str, Any]:
    """Seções estáticas pré-registradas incluídas no cálculo de ``preregistration_sha256`` (§4.4)."""
    return {
        "constants": {
            "B_STALE_DAYS": B_STALE_DAYS,
            "CI_METHOD": CI_METHOD,
            "C_MIN_ASSETS_CAP": C_MIN_ASSETS_CAP,
            "C_MIN_ASSET_RATIO": C_MIN_ASSET_RATIO,
            "C_MIN_BASKETS": C_MIN_BASKETS,
            "C_MIN_CENTRAL": C_MIN_CENTRAL,
            "C_MIN_WINDOW_COV": C_MIN_WINDOW_COV,
            "KS_REARM_CLEAN_DAYS": KS_REARM_CLEAN_DAYS,
            "LATE_COMPUTE_MAX_DAYS": LATE_COMPUTE_MAX_DAYS,
            "MIN_ELIGIBLE_N": MIN_ELIGIBLE_N,
            "WILSON_Z_95": WILSON_Z_95,
        },
        "event_definitions": {
            "E1_ESTRESSE": {
                "base_rate_param": "BASE.E1",
                "confirm": "FWD_VOL21 >= FWDVOL21_CEW.q75",
                "horizon_h": 21,
                "invalidate": "FWD_VOL21 <= FWDVOL21_CEW.q50",
                "is_alarm": True,
            },
            "E2_DETERIORACAO": {
                "base_rate_param": "BASE.E2",
                "confirm": "FWD_MDD21 <= FWDMDD21_CEW.q25",
                "horizon_h": 21,
                "invalidate": "FWD_MDD21 >= FWDMDD21_CEW.q50",
                "is_alarm": True,
            },
            "E3_ROTACAO": {
                "base_rate_param": "BASE.E3",
                "confirm": "SPEARMAN_RET63_T_T63 <= 0.50",
                "horizon_h": 63,
                "invalidate": "SPEARMAN_RET63_T_T63 > 0.50",
                "is_alarm": False,
                "min_baskets": 8,
            },
            "E4_CONCENTRACAO": {
                "base_rate_param": "BASE.E4",
                "confirm": "FWD_MDD21_CEW - FWD_MDD21_RSP < 0.0",
                "horizon_h": 21,
                "invalidate": "FWD_MDD21_CEW - FWD_MDD21_RSP >= 0.0",
                "is_alarm": False,
            },
            "E5_EXPANSAO": {
                "base_rate_param": "BASE.E5",
                "confirm": "FWD_MDD21 >= FWDMDD21_CEW.q50",
                "horizon_h": 21,
                "invalidate": "FWD_MDD21 <= FWDMDD21_CEW.q25",
                "is_alarm": False,
                "requires_positive_confirmation": True,
            },
        },
        "factor_spec": {
            "factor_order": list(FACTOR_CODES),
            "offdiag_tolerance": OFFDIAG_TOLERANCE,
            "vif_tolerance": VIF_TOLERANCE,
            "windows": {
                "DESCRIPTIVE": WINDOW_DESCRIPTIVE,
                "VALIDATED": WINDOW_VALIDATED,
            },
        },
        "killswitch_spec": {
            "ks1_missing_asset_ratio": KS1_MISSING_ASSET_RATIO,
            "ks3_drift_consecutive_days": KS3_DRIFT_CONSECUTIVE_DAYS,
            "ks4_false_alarm_window": KS4_FALSE_ALARM_WINDOW,
            "ks4_rearm_requires_new_version_or_promote": True,
            "ks6_invalid_central_consecutive_days": KS6_INVALID_CENTRAL_CONSECUTIVE_DAYS,
            "rearm_clean_days": KS_REARM_CLEAN_DAYS,
            "triggers": list(KS_TRIGGERS),
        },
        "layer3_matrix": {
            "b_rules_order": ["B1", "B2", "B3", "B4", "B5"],
            "b_stale_days": B_STALE_DAYS,
            "ceiling_levels_order": list(CEILING_LEVELS),
            "costs_modeled": 0,
            "signals_mvp2_informative_only": True,
            "tese_geral_domain": sorted(VALID_TESE_GERAL_DOMAIN),
        },
    }


def build_prereg_spec_payload(
    *,
    regime_version: str,
    signal_version: str,
    frozen_asof: str,
    regime_definitions: Sequence[Mapping[str, Any]],
    quant_param_frozen: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Constrói o objeto canônico determinístico cuja serialização UTF-8/LF define ``preregistration_sha256``."""
    reg_norm = sorted(
        [
            {
                "base_ceiling": str(r["base_ceiling"]),
                "condition_json": str(r["condition_json"]),
                "entry_min_days": int(r["entry_min_days"]),
                "exit_min_days": int(r["exit_min_days"]),
                "priority_rank": int(r["priority_rank"]),
                "regime_code": str(r["regime_code"]),
            }
            for r in regime_definitions
        ],
        key=lambda x: (x["priority_rank"], x["regime_code"]),
    )
    param_norm = sorted(
        [
            {
                "frozen_asof": str(p["frozen_asof"]),
                "n_obs": int(p["n_obs"]) if p.get("n_obs") is not None else None,
                "param_key": str(p["param_key"]),
                "param_value": float(p["param_value"]),
                "source_scope": str(p["source_scope"]),
            }
            for p in quant_param_frozen
        ],
        key=lambda x: x["param_key"],
    )

    static = default_static_prereg_sections()
    return {
        "constants": static["constants"],
        "event_definitions": static["event_definitions"],
        "factor_spec": static["factor_spec"],
        "frozen_asof": str(frozen_asof),
        "killswitch_spec": static["killswitch_spec"],
        "layer3_matrix": static["layer3_matrix"],
        "quant_param_frozen": param_norm,
        "regime_definitions": reg_norm,
        "regime_version": str(regime_version),
        "signal_version": str(signal_version),
    }


def serialize_canonical_prereg(spec_payload: Mapping[str, Any]) -> bytes:
    """Serializa o payload de pré-registro em JSON canônico (chaves ordenadas, UTF-8, LF)."""
    text = json.dumps(spec_payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    text = text.replace("\r\n", "\n") + "\n"
    return text.encode("utf-8")


def compute_preregistration_sha256(spec_payload: Mapping[str, Any]) -> str:
    """Calcula SHA256 (64 hex) sobre a serialização canônica UTF-8/LF do pré-registro."""
    return hashlib.sha256(serialize_canonical_prereg(spec_payload)).hexdigest()


def _forward_vol21_and_mdd21(series: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Calcula ``FWD_VOL21(t)`` e ``FWD_MDD21(t)`` sobre ``t+1..t+21`` sem interpolação (§4.1)."""
    n = series.shape[0]
    fwd_vol = np.full(n, np.nan, dtype=np.float64)
    fwd_mdd = np.full(n, np.nan, dtype=np.float64)
    for pos in range(0, n - 21):
        sl = series[pos + 1 : pos + 22]
        fin = sl[np.isfinite(sl)]
        if fin.size >= _MIN_21:
            fwd_vol[pos] = float(np.std(fin, ddof=1) * ANNUALIZATION_SQRT)
            cum_rel = np.cumprod(1.0 + fin) - 1.0
            fwd_mdd[pos] = float(np.min(cum_rel))
    return fwd_vol, fwd_mdd


def _spearman_corr_pair(x: np.ndarray, y: np.ndarray) -> float | None:
    if x.size < 2 or y.size < 2:
        return None
    rx = pd.Series(x).rank(method="average").to_numpy(dtype=np.float64)
    ry = pd.Series(y).rank(method="average").to_numpy(dtype=np.float64)
    sx = float(np.std(rx, ddof=1))
    sy = float(np.std(ry, ddof=1))
    if sx <= 0.0 or sy <= 0.0:
        return None
    c = float(np.corrcoef(rx, ry)[0, 1])
    return c if math.isfinite(c) else None


def compute_frozen_params_from_descriptive(
    *,
    state_df: pd.DataFrame,
    ret63_df: pd.DataFrame,
    basket_returns_df: pd.DataFrame,
    asset_returns_df: pd.DataFrame,
    central_baskets: Sequence[str],
    frozen_asof: str,
) -> list[dict[str, Any]]:
    """Congela todos os 33 parâmetros de ``quant_param_frozen`` (regime 4B + eventos 4C + constantes §3.1)."""
    # Filtra estritamente <= frozen_asof
    state_sub = state_df.loc[[d for d in state_df.index if str(d) <= frozen_asof]]
    ret63_sub = ret63_df.loc[[d for d in ret63_df.index if str(d) <= frozen_asof]]
    b_ret_sub = basket_returns_df.loc[[d for d in basket_returns_df.index if str(d) <= frozen_asof]]
    a_ret_sub = asset_returns_df.loc[[d for d in asset_returns_df.index if str(d) <= frozen_asof]]

    rows: list[dict[str, Any]] = []

    def _add_desc_quantile(param_key: str, values: np.ndarray, q: float | None) -> None:
        fin = values[np.isfinite(values)]
        n_obs = int(fin.size)
        if n_obs < _MIN_N_OBS_DESCRIPTIVE:
            raise ValueError(
                f"Amostra descritiva insuficiente para {param_key}: n_obs={n_obs} < {_MIN_N_OBS_DESCRIPTIVE}."
            )
        if q is None:
            val = float(np.max(fin))
        else:
            val = float(np.percentile(fin, q, method="linear"))
        rows.append(
            {
                "param_key": param_key,
                "param_value": round(val, 12),
                "source_scope": "DESCRIPTIVE",
                "n_obs": n_obs,
                "frozen_asof": frozen_asof,
            }
        )

    # 1. Quantis de regime (§3.4)
    regime_specs: list[tuple[str, str, float | None]] = [
        ("VOL_C.q70", "VOL_C", 70.0),
        ("VOL_C.q90", "VOL_C", 90.0),
        ("VOL_C.max", "VOL_C", None),
        ("CORR_C.q50", "CORR_C", 50.0),
        ("CORR_C.q80", "CORR_C", 80.0),
        ("CORR_C.max", "CORR_C", None),
        ("BR63_C.q30", "BR63_C", 30.0),
        ("BR63_C.q50", "BR63_C", 50.0),
        ("BR200_C.q30", "BR200_C", 30.0),
        ("DEPTH_C.q50", "DEPTH_C", 50.0),
        ("DEPTH_C.q80", "DEPTH_C", 80.0),
        ("DISP63.q80", "DISP63", 80.0),
        ("DISP63.max", "DISP63", None),
        ("SPREAD63.q80", "SPREAD63", 80.0),
    ]
    for pkey, col, q in regime_specs:
        arr = state_sub[col].to_numpy(dtype=np.float64)
        _add_desc_quantile(pkey, arr, q)

    # 2. Quantis e base-rates incondicionais dos eventos (§4.1–§4.2)
    cew = compute_central_ew_returns(b_ret_sub, central_baskets)
    cew_arr = cew.to_numpy(dtype=np.float64)
    fwd_vol21_cew, fwd_mdd21_cew = _forward_vol21_and_mdd21(cew_arr)

    _add_desc_quantile("FWDVOL21_CEW.q50", fwd_vol21_cew, 50.0)
    _add_desc_quantile("FWDVOL21_CEW.q75", fwd_vol21_cew, 75.0)
    _add_desc_quantile("FWDMDD21_CEW.q25", fwd_mdd21_cew, 25.0)
    _add_desc_quantile("FWDMDD21_CEW.q50", fwd_mdd21_cew, 50.0)

    # BASE.E1, BASE.E2, BASE.E5 conforme §4.2 (0.25, 0.25, 0.50 — constantes teóricas dos quantis)
    for bkey, bval in (("BASE.E1", 0.25), ("BASE.E2", 0.25), ("BASE.E5", 0.50)):
        rows.append(
            {
                "param_key": bkey,
                "param_value": float(bval),
                "source_scope": "CONSTANT",
                "n_obs": None,
                "frozen_asof": frozen_asof,
            }
        )

    # BASE.E3: frequência descritiva de Spearman(RET63(t), RET63(t+63)) <= 0.50 (>= 8 cestas em t ∩ t+63)
    ret63_mat = ret63_sub.to_numpy(dtype=np.float64)
    e3_hits: list[float] = []
    for pos in range(0, max(0, ret63_mat.shape[0] - 63)):
        v0 = ret63_mat[pos, :]
        v1 = ret63_mat[pos + 63, :]
        mask = np.isfinite(v0) & np.isfinite(v1)
        if int(mask.sum()) >= 8:
            rho = _spearman_corr_pair(v0[mask], v1[mask])
            if rho is not None:
                e3_hits.append(1.0 if rho <= 0.50 else 0.0)
    if len(e3_hits) < _MIN_N_OBS_DESCRIPTIVE:
        raise ValueError(
            f"Amostra descritiva insuficiente para BASE.E3: n_obs={len(e3_hits)} < {_MIN_N_OBS_DESCRIPTIVE}."
        )
    rows.append(
        {
            "param_key": "BASE.E3",
            "param_value": round(float(np.mean(e3_hits)), 12),
            "source_scope": "DESCRIPTIVE",
            "n_obs": len(e3_hits),
            "frozen_asof": frozen_asof,
        }
    )

    # BASE.E4: frequência descritiva de FWD_MDD21(CENTRAL_EW) - FWD_MDD21(RSP) < 0
    if "RSP" in a_ret_sub.columns:
        rsp_arr = a_ret_sub["RSP"].reindex(cew.index).to_numpy(dtype=np.float64)
    else:
        rsp_arr = np.full(cew_arr.shape[0], np.nan, dtype=np.float64)
    _, fwd_mdd21_rsp = _forward_vol21_and_mdd21(rsp_arr)
    e4_mask = np.isfinite(fwd_mdd21_cew) & np.isfinite(fwd_mdd21_rsp)
    n_e4 = int(e4_mask.sum())
    if n_e4 < _MIN_N_OBS_DESCRIPTIVE:
        raise ValueError(
            f"Amostra descritiva insuficiente para BASE.E4: n_obs={n_e4} < {_MIN_N_OBS_DESCRIPTIVE}."
        )
    e4_rate = float(np.mean((fwd_mdd21_cew[e4_mask] - fwd_mdd21_rsp[e4_mask]) < 0.0))
    rows.append(
        {
            "param_key": "BASE.E4",
            "param_value": round(e4_rate, 12),
            "source_scope": "DESCRIPTIVE",
            "n_obs": n_e4,
            "frozen_asof": frozen_asof,
        }
    )

    # 3. Constantes pré-registradas (§3.1) com source_scope = 'CONSTANT'
    for ckey, cval in sorted(PREREG_CONSTANT_PARAMS.items()):
        rows.append(
            {
                "param_key": ckey,
                "param_value": float(cval),
                "source_scope": "CONSTANT",
                "n_obs": None,
                "frozen_asof": frozen_asof,
            }
        )

    rows.sort(key=lambda r: r["param_key"])
    return rows


def generate_prereg_document(
    *,
    state_df: pd.DataFrame,
    ret63_df: pd.DataFrame,
    basket_returns_df: pd.DataFrame,
    asset_returns_df: pd.DataFrame,
    central_baskets: Sequence[str],
    frozen_asof: str,
    regime_version: str = REGIME_VERSION,
    signal_version: str = SIGNAL_VERSION,
) -> dict[str, Any]:
    """Gera o documento completo ``prereg_v1.json`` (spec canônico + SHA256)."""
    reg_defs = default_regime_definitions_spec()
    params_frozen = compute_frozen_params_from_descriptive(
        state_df=state_df,
        ret63_df=ret63_df,
        basket_returns_df=basket_returns_df,
        asset_returns_df=asset_returns_df,
        central_baskets=central_baskets,
        frozen_asof=frozen_asof,
    )
    spec = build_prereg_spec_payload(
        regime_version=regime_version,
        signal_version=signal_version,
        frozen_asof=frozen_asof,
        regime_definitions=reg_defs,
        quant_param_frozen=params_frozen,
    )
    sha = compute_preregistration_sha256(spec)
    return {
        "preregistration_sha256": sha,
        "spec": spec,
    }


def write_prereg_file(path: Path | str, doc: Mapping[str, Any]) -> Path:
    """Grava ``prereg_v1.json`` em UTF-8 com LF e chaves ordenadas."""
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False).replace("\r\n", "\n") + "\n"
    out_path.write_bytes(text.encode("utf-8"))
    return out_path


def load_and_validate_prereg_file(path: Path | str) -> dict[str, Any]:
    """Lê e valida a integridade de um arquivo ``prereg_*.json`` antes do registro no banco."""
    p = Path(path)
    if not p.exists():
        raise QuantPreregMismatchError(f"Arquivo de pré-registro não encontrado: {p}")
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        raise QuantPreregMismatchError(f"JSON inválido em {p}: {exc}") from exc

    if not isinstance(raw, dict) or "spec" not in raw:
        raise QuantPreregMismatchError(f"Arquivo de pré-registro sem chave obrigatória 'spec': {p}")

    spec = raw["spec"]
    if not isinstance(spec, dict):
        raise QuantPreregMismatchError(f"Chave 'spec' inválida em {p}.")

    rebuilt = build_prereg_spec_payload(
        regime_version=str(spec["regime_version"]),
        signal_version=str(spec["signal_version"]),
        frozen_asof=str(spec["frozen_asof"]),
        regime_definitions=spec["regime_definitions"],
        quant_param_frozen=spec["quant_param_frozen"],
    )
    computed_sha = compute_preregistration_sha256(rebuilt)
    declared_sha = raw.get("preregistration_sha256")
    if declared_sha is not None and str(declared_sha) != computed_sha:
        raise QuantPreregMismatchError(
            f"SHA256 declarado ({declared_sha}) diverge do SHA256 canônico ({computed_sha}) em {p}."
        )

    # Valida completude dos 5 regimes e de todos os parâmetros obrigatórios
    reg_codes = {r["regime_code"] for r in rebuilt["regime_definitions"]}
    if reg_codes != set(REGIME_CODES):
        raise QuantPreregMismatchError(
            f"regime_definitions incompleto: esperado {sorted(REGIME_CODES)}, encontrado {sorted(reg_codes)}."
        )
    param_keys = {p["param_key"] for p in rebuilt["quant_param_frozen"]}
    required_keys = set(FROZEN_REGIME_PARAM_KEYS) | set(FROZEN_EVENT_PARAM_KEYS) | set(PREREG_CONSTANT_PARAMS.keys())
    missing_keys = sorted(required_keys - param_keys)
    if missing_keys:
        raise QuantPreregMismatchError(
            f"quant_param_frozen incompleto no arquivo {p}; faltam chaves: {missing_keys}."
        )

    return {
        "preregistration_sha256": computed_sha,
        "spec": rebuilt,
    }


def register_preregistration(
    writer: QuantWriter,
    prereg_doc: Mapping[str, Any],
    *,
    tag: str,
    supersedes_sha256: str | None = None,
    git_commit: str | None = None,
    notes: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Persiste ``PREREG`` em ``preregistration_log``, ``regime_definitions`` e ``quant_param_frozen``."""
    spec = prereg_doc["spec"]
    sha = str(prereg_doc["preregistration_sha256"])
    rebuilt_sha = compute_preregistration_sha256(spec)
    if sha != rebuilt_sha:
        raise QuantPreregMismatchError(
            f"Inconsistência de preregistration_sha256: {sha} != {rebuilt_sha}."
        )

    regime_version = str(spec["regime_version"])
    signal_version = str(spec["signal_version"])
    frozen_asof = str(spec["frozen_asof"])

    # Verifica conflito contra PREREG já existente para a mesma regime_version
    existing = writer.conn.execute(
        """
        SELECT preregistration_sha256, tag
        FROM preregistration_log
        WHERE entry_type = 'PREREG' AND regime_version = ?
        ORDER BY prereg_id DESC
        LIMIT 1
        """,
        (regime_version,),
    ).fetchone()
    if existing is not None and str(existing["preregistration_sha256"]) != sha:
        raise QuantPreregMismatchError(
            f"Versão {regime_version} já pré-registrada com SHA diferente "
            f"({existing['preregistration_sha256']} != {sha}). Use nova regime_version."
        )

    ts_utc = utc_now_iso()
    log_rows: list[dict[str, Any]] = [
        {
            "entry_type": "PREREG",
            "tag": str(tag),
            "regime_version": regime_version,
            "signal_version": signal_version,
            "preregistration_sha256": sha,
            "supersedes_sha256": supersedes_sha256,
            "deploy_date": None,
            "frozen_asof": frozen_asof,
            "git_commit": git_commit,
            "created_at_utc": ts_utc,
            "notes": notes,
        }
    ]
    if supersedes_sha256 is not None:
        log_rows.append(
            {
                "entry_type": "SUPERSEDE",
                "tag": str(tag),
                "regime_version": regime_version,
                "signal_version": signal_version,
                "preregistration_sha256": sha,
                "supersedes_sha256": str(supersedes_sha256),
                "deploy_date": None,
                "frozen_asof": frozen_asof,
                "git_commit": git_commit,
                "created_at_utc": ts_utc,
                "notes": notes or f"Supersedes {supersedes_sha256}",
            }
        )
    reg_rows = [
        {
            "regime_version": regime_version,
            "regime_code": str(r["regime_code"]),
            "priority_rank": int(r["priority_rank"]),
            "entry_min_days": int(r["entry_min_days"]),
            "exit_min_days": int(r["exit_min_days"]),
            "base_ceiling": str(r["base_ceiling"]),
            "condition_json": str(r["condition_json"]),
            "preregistration_sha256": sha,
        }
        for r in spec["regime_definitions"]
    ]
    param_rows = [
        {
            "regime_version": regime_version,
            "param_key": str(p["param_key"]),
            "param_value": float(p["param_value"]),
            "source_scope": str(p["source_scope"]),
            "n_obs": int(p["n_obs"]) if p.get("n_obs") is not None else None,
            "frozen_asof": str(p["frozen_asof"]),
            "preregistration_sha256": sha,
        }
        for p in spec["quant_param_frozen"]
    ]

    w_log, s_log = writer.insert_rows_idempotent(
        "preregistration_log",
        log_rows,
        pk_cols=["entry_type", "tag", "preregistration_sha256"],
        dry_run=dry_run,
        check_sha256=False,
    )
    w_reg, s_reg = writer.insert_rows_idempotent(
        "regime_definitions",
        reg_rows,
        pk_cols=["regime_version", "regime_code"],
        dry_run=dry_run,
        check_sha256=False,
    )
    w_par, s_par = writer.insert_rows_idempotent(
        "quant_param_frozen",
        param_rows,
        pk_cols=["regime_version", "param_key"],
        dry_run=dry_run,
        check_sha256=False,
    )

    invalidated_events: list[str] = []
    w_inv = 0
    s_inv = 0
    if supersedes_sha256 is not None:
        from terminal.quant.validation.events import invalidate_pending_events_on_supersede

        sup_res = invalidate_pending_events_on_supersede(
            writer,
            old_sha256=str(supersedes_sha256),
            new_sha256=sha,
            close_date=frozen_asof,
            computed_at_utc=ts_utc,
            dry_run=dry_run,
        )
        w_inv = int(sup_res["rows_written"])
        s_inv = int(sup_res["rows_skipped_idempotent"])
        invalidated_events = list(sup_res["invalidated_event_ids"])

    rows_written: dict[str, int] = {}
    if w_log > 0:
        rows_written["preregistration_log"] = w_log
    if w_reg > 0:
        rows_written["regime_definitions"] = w_reg
    if w_par > 0:
        rows_written["quant_param_frozen"] = w_par
    if w_inv > 0:
        rows_written["quant_event_outcome"] = w_inv

    return {
        "preregistration_sha256": sha,
        "regime_version": regime_version,
        "signal_version": signal_version,
        "frozen_asof": frozen_asof,
        "tag": str(tag),
        "supersedes": supersedes_sha256,
        "invalidated_pending_events": invalidated_events,
        "n_regime_definitions": len(reg_rows),
        "n_param_frozen": len(param_rows),
        "rows_written": rows_written,
        "rows_skipped_idempotent": s_log + s_reg + s_par + s_inv,
    }


def register_deploy(
    writer: QuantWriter,
    *,
    tag: str,
    deploy_date: str,
    regime_version: str = REGIME_VERSION,
    git_commit: str | None = None,
    notes: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Registra linha ``DEPLOY`` em ``preregistration_log`` após validar integridade do pré-registro (§4.1)."""
    clean_tag = str(tag or "").strip()
    if not clean_tag:
        raise QuantArgsError("Argumento obrigatório ausente: --tag.")

    report = verify_preregistration_integrity(writer.conn, regime_version=regime_version)
    if not report.ok or report.expected_sha256 is None or report.frozen_asof is None:
        raise QuantPreregMismatchError(
            report.reason or f"Pré-registro inválido ou ausente para '{regime_version}'."
        )

    if str(deploy_date) < str(report.frozen_asof):
        raise QuantArgsError(
            f"--date ({deploy_date}) não pode ser anterior a frozen_asof ({report.frozen_asof})."
        )

    ts_utc = utc_now_iso()
    deploy_row = {
        "entry_type": "DEPLOY",
        "tag": clean_tag,
        "regime_version": regime_version,
        "signal_version": report.signal_version or SIGNAL_VERSION,
        "preregistration_sha256": str(report.expected_sha256),
        "supersedes_sha256": None,
        "deploy_date": str(deploy_date),
        "frozen_asof": str(report.frozen_asof),
        "git_commit": git_commit,
        "created_at_utc": ts_utc,
        "notes": notes,
    }
    w_dep, s_dep = writer.insert_rows_idempotent(
        "preregistration_log",
        [deploy_row],
        pk_cols=["entry_type", "tag", "preregistration_sha256"],
        dry_run=dry_run,
        check_sha256=False,
    )
    rows_written = {"preregistration_log": w_dep} if w_dep > 0 else {}
    return {
        "entry_type": "DEPLOY",
        "tag": clean_tag,
        "deploy_date": str(deploy_date),
        "regime_version": regime_version,
        "signal_version": report.signal_version or SIGNAL_VERSION,
        "frozen_asof": str(report.frozen_asof),
        "preregistration_sha256": str(report.expected_sha256),
        "rows_written": rows_written,
        "rows_skipped_idempotent": s_dep,
    }


@dataclass(frozen=True)
class PreregIntegrityReport:
    """Resultado da verificação de integridade de pré-registro contra o banco (KS5_PREREG)."""

    ok: bool
    regime_version: str
    signal_version: str | None
    frozen_asof: str | None
    expected_sha256: str | None
    computed_sha256: str | None
    reason: str | None
    params: dict[str, float]
    regime_definitions: dict[str, dict[str, Any]]


def verify_preregistration_integrity(
    conn: sqlite3.Connection,
    regime_version: str = REGIME_VERSION,
) -> PreregIntegrityReport:
    """Verifica se ``regime_definitions`` e ``quant_param_frozen`` batem byte-a-byte com ``preregistration_log``."""
    prereg_row = conn.execute(
        """
        SELECT prereg_id, tag, regime_version, signal_version, preregistration_sha256, frozen_asof
        FROM preregistration_log
        WHERE entry_type = 'PREREG' AND regime_version = ?
        ORDER BY prereg_id DESC
        LIMIT 1
        """,
        (regime_version,),
    ).fetchone()

    if prereg_row is None:
        return PreregIntegrityReport(
            ok=False,
            regime_version=regime_version,
            signal_version=None,
            frozen_asof=None,
            expected_sha256=None,
            computed_sha256=None,
            reason=f"Nenhum registro PREREG encontrado em preregistration_log para '{regime_version}'.",
            params={},
            regime_definitions={},
        )

    expected_sha = str(prereg_row["preregistration_sha256"])
    signal_version = str(prereg_row["signal_version"])
    frozen_asof = str(prereg_row["frozen_asof"])

    reg_rows = [
        dict(r)
        for r in conn.execute(
            """
            SELECT regime_version, regime_code, priority_rank, entry_min_days, exit_min_days,
                   base_ceiling, condition_json, preregistration_sha256
            FROM regime_definitions
            WHERE regime_version = ?
            ORDER BY priority_rank ASC, regime_code ASC
            """,
            (regime_version,),
        ).fetchall()
    ]
    param_rows = [
        dict(r)
        for r in conn.execute(
            """
            SELECT regime_version, param_key, param_value, source_scope, n_obs,
                   frozen_asof, preregistration_sha256
            FROM quant_param_frozen
            WHERE regime_version = ?
            ORDER BY param_key ASC
            """,
            (regime_version,),
        ).fetchall()
    ]

    params_map = {str(p["param_key"]): float(p["param_value"]) for p in param_rows}
    reg_map = {str(r["regime_code"]): r for r in reg_rows}

    if len(reg_rows) != len(REGIME_CODES) or set(reg_map.keys()) != set(REGIME_CODES):
        return PreregIntegrityReport(
            ok=False,
            regime_version=regime_version,
            signal_version=signal_version,
            frozen_asof=frozen_asof,
            expected_sha256=expected_sha,
            computed_sha256=None,
            reason=f"regime_definitions incompleto para '{regime_version}': {sorted(reg_map.keys())}.",
            params=params_map,
            regime_definitions=reg_map,
        )

    # Verifica SHA declarado em cada linha de regime_definitions e quant_param_frozen
    for r in reg_rows:
        if str(r["preregistration_sha256"]) != expected_sha:
            return PreregIntegrityReport(
                ok=False,
                regime_version=regime_version,
                signal_version=signal_version,
                frozen_asof=frozen_asof,
                expected_sha256=expected_sha,
                computed_sha256=None,
                reason=(
                    f"preregistration_sha256 divergente na linha regime_definitions.{r['regime_code']}: "
                    f"{r['preregistration_sha256']} != {expected_sha}."
                ),
                params=params_map,
                regime_definitions=reg_map,
            )

    for p in param_rows:
        if str(p["preregistration_sha256"]) != expected_sha:
            return PreregIntegrityReport(
                ok=False,
                regime_version=regime_version,
                signal_version=signal_version,
                frozen_asof=frozen_asof,
                expected_sha256=expected_sha,
                computed_sha256=None,
                reason=(
                    f"preregistration_sha256 divergente na linha quant_param_frozen.{p['param_key']}: "
                    f"{p['preregistration_sha256']} != {expected_sha}."
                ),
                params=params_map,
                regime_definitions=reg_map,
            )

    rebuilt_spec = build_prereg_spec_payload(
        regime_version=regime_version,
        signal_version=signal_version,
        frozen_asof=frozen_asof,
        regime_definitions=reg_rows,
        quant_param_frozen=param_rows,
    )
    computed_sha = compute_preregistration_sha256(rebuilt_spec)
    if computed_sha != expected_sha:
        return PreregIntegrityReport(
            ok=False,
            regime_version=regime_version,
            signal_version=signal_version,
            frozen_asof=frozen_asof,
            expected_sha256=expected_sha,
            computed_sha256=computed_sha,
            reason=(
                f"Adulteração detectada em regime_definitions/quant_param_frozen: "
                f"SHA256 recalculado ({computed_sha}) != preregistration_log ({expected_sha})."
            ),
            params=params_map,
            regime_definitions=reg_map,
        )

    return PreregIntegrityReport(
        ok=True,
        regime_version=regime_version,
        signal_version=signal_version,
        frozen_asof=frozen_asof,
        expected_sha256=expected_sha,
        computed_sha256=computed_sha,
        reason=None,
        params=params_map,
        regime_definitions=reg_map,
    )
