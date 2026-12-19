"""Contratos, constantes pré-registradas, exit codes e helpers canônicos da camada quant-v1."""

from __future__ import annotations

import hashlib
import json
import math
import uuid
from datetime import datetime, timezone
from enum import IntEnum
from typing import Any, Mapping, Sequence

CLI_SCHEMA = "quant.cli.v1"
CALC_VERSION = "quant-v1.0.0"
REGIME_VERSION = "regime-v1"
SIGNAL_VERSION = "sig-v1"

# Constantes pré-registradas (§3.1 SPEC_QUANT.md)
C_MIN_ASSET_RATIO = 0.6
C_MIN_ASSETS_CAP = 2
C_MIN_WINDOW_COV = 0.9
C_MIN_BASKETS = 9
C_MIN_CENTRAL = 4
KS_REARM_CLEAN_DAYS = 10
B_STALE_DAYS = 7
MIN_ELIGIBLE_N = 252
CI_METHOD = "WILSON_95"
WILSON_Z_95 = 1.959964
LATE_COMPUTE_MAX_DAYS = 5

# Validação prospectiva e cache UI (Bloco 4C — §2.4, §3.4, §4 SPEC_QUANT.md)
EVENT_TYPES: tuple[str, ...] = (
    "E1_ESTRESSE",
    "E2_DETERIORACAO",
    "E3_ROTACAO",
    "E4_CONCENTRACAO",
    "E5_EXPANSAO",
)
EVENT_HORIZON: dict[str, int] = {
    "E1_ESTRESSE": 21,
    "E2_DETERIORACAO": 21,
    "E3_ROTACAO": 63,
    "E4_CONCENTRACAO": 21,
    "E5_EXPANSAO": 21,
}
REGIME_TO_EVENT_TYPE: dict[str, str] = {
    "ESTRESSE": "E1_ESTRESSE",
    "DETERIORACAO": "E2_DETERIORACAO",
    "ROTACAO_DISPERSAO": "E3_ROTACAO",
    "CONCENTRACAO": "E4_CONCENTRACAO",
    "EXPANSAO": "E5_EXPANSAO",
}
EVENT_BASE_RATE_PARAM: dict[str, str] = {
    "E1_ESTRESSE": "BASE.E1",
    "E2_DETERIORACAO": "BASE.E2",
    "E3_ROTACAO": "BASE.E3",
    "E4_CONCENTRACAO": "BASE.E4",
    "E5_EXPANSAO": "BASE.E5",
}
ALARM_EVENT_TYPES: frozenset[str] = frozenset({"E1_ESTRESSE", "E2_DETERIORACAO"})
EVENT_MISSING_DATA_GRACE_DAYS = 5
MIN_NONOVERLAP_FOR_CI = 5
NEFF_SERIES_CODES: tuple[str, ...] = ("CENTRAL_EW_RET", "VOL_C", "CORR_C")
VIZ_IDS: tuple[str, ...] = (
    "V1_REGIME_TETO",
    "V2_MATRIZ_CESTAS",
    "V3_ATRIBUICAO",
    "V4_VALIDACAO",
)
MAX_VIZ_PAYLOAD_BYTES = 262144
PRELIM_MIN_OOS_QUARTERS = 4
PRELIM_MIN_OOS_DAYS = 252
PRELIM_MIN_NONOVERLAP_TOTAL = 12
PRELIM_MIN_TYPES_WITH_EVENTS = 3
PRELIM_MIN_EVENTS_PER_TYPE = 3
VALIDADO_MIN_OOS_QUARTERS = 8
VALIDADO_MIN_EVENTS_PER_TYPE = 8
VALIDADO_MIN_PASSING_TYPES = 2

# Regimes, histerese, tetos e kill-switch (§3.4–§3.5 SPEC_QUANT.md)
REGIME_CODES: tuple[str, ...] = (
    "ESTRESSE",
    "DETERIORACAO",
    "ROTACAO_DISPERSAO",
    "CONCENTRACAO",
    "EXPANSAO",
)
REGIME_PRIORITY: dict[str, int] = {
    "ESTRESSE": 1,
    "DETERIORACAO": 2,
    "ROTACAO_DISPERSAO": 3,
    "CONCENTRACAO": 4,
    "EXPANSAO": 5,
}
HYSTERESIS_ESTRESSE_ENTRY_DAYS = 2
HYSTERESIS_ESTRESSE_EXIT_DAYS = 5
HYSTERESIS_NORMAL_ENTRY_DAYS = 5

CEILING_LEVELS: tuple[str, ...] = ("SUSPENSA", "DEFENSIVA", "REDUZIDA", "PLENA")
CEILING_RANK: dict[str, int] = {
    "SUSPENSA": 0,
    "DEFENSIVA": 1,
    "REDUZIDA": 2,
    "PLENA": 3,
}

KS_TRIGGERS: tuple[str, ...] = (
    "KS1_INGESTAO",
    "KS2_PIT",
    "KS3_DRIFT",
    "KS4_FALSOS_ALARMES",
    "KS5_PREREG",
    "KS6_COBERTURA",
)
KS1_MISSING_ASSET_RATIO = 0.20
KS3_DRIFT_CONSECUTIVE_DAYS = 2
KS4_FALSE_ALARM_WINDOW = 3
KS6_INVALID_CENTRAL_CONSECUTIVE_DAYS = 5

CENTRAL_PILLARS: tuple[str, ...] = ("P2", "P3", "P4")
CENTRAL_FALSIFIABILITY_RULES: tuple[str, ...] = ("F1", "F2", "F3")
VALID_TESE_GERAL_DOMAIN: frozenset[str] = frozenset({"DE_PE", "ATRASOU", "FALHOU", "INCOMPLETO"})

REGIME_STATE_VARS: tuple[str, ...] = (
    "VOL_C",
    "CORR_C",
    "BR63_C",
    "BR200_C",
    "DEPTH_C",
    "DISP63",
    "SPREAD63",
    "IRSPX_C",
)

FROZEN_REGIME_PARAM_KEYS: tuple[str, ...] = (
    "VOL_C.q70",
    "VOL_C.q90",
    "VOL_C.max",
    "CORR_C.q50",
    "CORR_C.q80",
    "CORR_C.max",
    "BR63_C.q30",
    "BR63_C.q50",
    "BR200_C.q30",
    "DEPTH_C.q50",
    "DEPTH_C.q80",
    "DISP63.q80",
    "DISP63.max",
    "SPREAD63.q80",
)

FROZEN_EVENT_PARAM_KEYS: tuple[str, ...] = (
    "FWDVOL21_CEW.q50",
    "FWDVOL21_CEW.q75",
    "FWDMDD21_CEW.q25",
    "FWDMDD21_CEW.q50",
    "BASE.E1",
    "BASE.E2",
    "BASE.E3",
    "BASE.E4",
    "BASE.E5",
)

PREREG_CONSTANT_PARAMS: dict[str, float] = {
    "C_MIN_ASSET_RATIO": float(C_MIN_ASSET_RATIO),
    "C_MIN_ASSETS_CAP": float(C_MIN_ASSETS_CAP),
    "C_MIN_WINDOW_COV": float(C_MIN_WINDOW_COV),
    "C_MIN_BASKETS": float(C_MIN_BASKETS),
    "C_MIN_CENTRAL": float(C_MIN_CENTRAL),
    "KS_REARM_CLEAN_DAYS": float(KS_REARM_CLEAN_DAYS),
    "B_STALE_DAYS": float(B_STALE_DAYS),
    "MIN_ELIGIBLE_N": float(MIN_ELIGIBLE_N),
    "WILSON_Z_95": float(WILSON_Z_95),
    "LATE_COMPUTE_MAX_DAYS": float(LATE_COMPUTE_MAX_DAYS),
}

# Fatores e janelas fixas (§3.2 SPEC_QUANT.md)
WINDOW_VALIDATED = 126
WINDOW_DESCRIPTIVE = 252
FACTOR_CODES: tuple[str, ...] = ("F1", "F2", "F3", "F4")
FACTOR_ORDER: dict[str, int] = {"F1": 1, "F2": 2, "F3": 3, "F4": 4}
ATTRIBUTION_CODES: tuple[str, ...] = ("ALPHA", "F1", "F2", "F3", "F4", "RESID")
VIF_TOLERANCE = 1e-6
OFFDIAG_TOLERANCE = 1e-8

# Orçamento e coleta (§2.5 & C1)
MAX_HTTP_CALLS = 12
MAX_BATCH_SIZE = 10
MAX_UNIVERSE_TICKERS = 60
DEFAULT_BACKFILL_START = "2021-12-01"
SEAM_RET_DIFF_THRESHOLD = 1e-3  # 10 bps
STALE_TRAILING_GAP_DAYS = 5

# Conjunto fechado das 20 tabelas quant (004_quant_layer.sql)
QUANT_TABLES: frozenset[str] = frozenset(
    {
        "preregistration_log",
        "regime_definitions",
        "quant_param_frozen",
        "quant_fetch_log",
        "quant_price_raw",
        "descriptive_history_coverage",
        "quant_factor_series",
        "quant_factor_ortho",
        "quant_basket_attribution",
        "quant_basket_metrics",
        "quant_cross_metrics",
        "quant_regime_daily",
        "quant_decision_daily",
        "quant_killswitch_log",
        "quant_event",
        "quant_event_outcome",
        "quant_validation_summary",
        "quant_neff_daily",
        "quant_viz_payload",
        "quant_run_log",
    }
)
QUANT_VIEWS: frozenset[str] = frozenset({"v_quant_ks_state"})
QUANT_MUTABLE_TABLES: frozenset[str] = frozenset({"quant_viz_payload"})


class ExitCode(IntEnum):
    """Exit codes contratuais (§2.3 SPEC_QUANT.md)."""

    OK = 0
    UNEXPECTED = 1
    ARGS = 2
    INCOMPLETO = 3
    PIT_VIOLATION = 4
    PREREG_MISMATCH = 5
    KILLSWITCH = 6
    INGESTION_CRITICAL = 7
    NONDETERMINISM = 8
    DB_SCHEMA = 9
    REGRESSION_FAIL = 10


# Precedência explícita (§2.3): 4 > 5 > 10 > 9 > 8 > 7 > 6 > 3 > 0 (com ARGS=2 e UNEXPECTED=1)
EXIT_CODE_PRECEDENCE: dict[int, int] = {
    int(ExitCode.PIT_VIOLATION): 100,
    int(ExitCode.PREREG_MISMATCH): 90,
    int(ExitCode.REGRESSION_FAIL): 80,
    int(ExitCode.DB_SCHEMA): 70,
    int(ExitCode.NONDETERMINISM): 60,
    int(ExitCode.INGESTION_CRITICAL): 50,
    int(ExitCode.KILLSWITCH): 40,
    int(ExitCode.ARGS): 35,
    int(ExitCode.UNEXPECTED): 30,
    int(ExitCode.INCOMPLETO): 20,
    int(ExitCode.OK): 0,
}


def resolve_exit_code(codes: Sequence[int]) -> int:
    """Retorna o exit code de maior severidade conforme precedência contratual (§2.3)."""
    if not codes:
        return int(ExitCode.OK)
    return int(max((int(c) for c in codes), key=lambda c: EXIT_CODE_PRECEDENCE.get(c, 30)))


def status_from_exit_code(exit_code: int) -> str:
    """Mapeia exit_code para status do envelope CLI ({OK, PARTIAL, FAILED})."""
    code = int(exit_code)
    if code in (int(ExitCode.OK), int(ExitCode.KILLSWITCH)):
        return "OK"
    if code == int(ExitCode.INCOMPLETO):
        return "PARTIAL"
    return "FAILED"


class QuantError(Exception):
    """Exceção base da camada quant com exit code contratual."""

    exit_code: ExitCode = ExitCode.UNEXPECTED
    error_code: str = "UNEXPECTED"

    def __init__(self, message: str, *, error_code: str | None = None, exit_code: ExitCode | None = None) -> None:
        super().__init__(message)
        if error_code is not None:
            self.error_code = error_code
        if exit_code is not None:
            self.exit_code = exit_code


class QuantArgsError(QuantError):
    exit_code = ExitCode.ARGS
    error_code = "INVALID_ARGS"


class QuantPitViolationError(QuantError):
    exit_code = ExitCode.PIT_VIOLATION
    error_code = "PIT_VIOLATION"


class QuantPreregMismatchError(QuantError):
    exit_code = ExitCode.PREREG_MISMATCH
    error_code = "PREREG_MISMATCH"


class QuantIngestionError(QuantError):
    exit_code = ExitCode.INGESTION_CRITICAL
    error_code = "INGESTION_CRITICAL"


class QuantNondeterminismError(QuantError):
    exit_code = ExitCode.NONDETERMINISM
    error_code = "NONDETERMINISM"


class QuantDbSchemaError(QuantError):
    exit_code = ExitCode.DB_SCHEMA
    error_code = "DB_SCHEMA"


class QuantAuthorizerError(QuantDbSchemaError):
    exit_code = ExitCode.DB_SCHEMA
    error_code = "AUTHORIZER_VIOLATION"


class QuantRegressionError(QuantError):
    exit_code = ExitCode.REGRESSION_FAIL
    error_code = "REGRESSION_FAIL"


def utc_now_iso() -> str:
    """Timestamp UTC ISO-8601 com sufixo Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def generate_run_id() -> str:
    """Gera run_id curto legível e único (ex.: 20261219T213000Z-ab12)."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{ts}-{uuid.uuid4().hex[:6]}"


def _normalize_for_hash(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        rounded = round(value, 10)
        return 0.0 if rounded == 0.0 else rounded
    if isinstance(value, Mapping):
        return {str(k): _normalize_for_hash(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_normalize_for_hash(v) for v in value]
    return str(value)


def canonical_json(payload: Any) -> str:
    """Serializa payload em JSON canônico determinístico (chaves ordenadas, UTF-8)."""
    normalized = _normalize_for_hash(payload)
    return json.dumps(normalized, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def compute_row_sha256(payload: Mapping[str, Any]) -> str:
    """Calcula SHA256 canônico (64 hex) sobre os campos determinísticos de uma linha."""
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def build_cli_envelope(
    *,
    command: str,
    asof: str | None,
    run_id: str,
    exit_code: int,
    rows_written: Mapping[str, int] | None = None,
    rows_skipped_idempotent: int = 0,
    warnings: Sequence[Mapping[str, Any]] | None = None,
    errors: Sequence[Mapping[str, Any]] | None = None,
    result: Any = None,
    elapsed_ms: int = 0,
    preregistration_sha256: str | None = None,
) -> dict[str, Any]:
    """Constrói o envelope JSON padrão ``quant.cli.v1`` (§2.1 SPEC_QUANT.md)."""
    code = int(exit_code)
    return {
        "schema": CLI_SCHEMA,
        "command": command,
        "asof": asof,
        "run_id": run_id,
        "exit_code": code,
        "status": status_from_exit_code(code),
        "calc_version": CALC_VERSION,
        "regime_version": REGIME_VERSION,
        "preregistration_sha256": preregistration_sha256,
        "rows_written": dict(rows_written or {}),
        "rows_skipped_idempotent": int(rows_skipped_idempotent),
        "warnings": [dict(w) for w in (warnings or [])],
        "errors": [dict(e) for e in (errors or [])],
        "result": result if result is not None else {},
        "elapsed_ms": int(elapsed_ms),
    }
