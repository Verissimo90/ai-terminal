"""Calendarização fiscal -> trimestre calendário (YYYYQ1..Q4) e utilitários de período.

Regras do contrato v1.1:
- Mapeia a data de fim do período fiscal (``end``) para o fim de trimestre calendário mais próximo
  (Mar 31, Jun 30, Sep 30, Dec 31), validando ``desvio_dias <= 45``.
- Trata explicitamente emissores com ano fiscal deslocado (ex.: MSFT com encerramento em 30 de junho,
  cujo Q4 fiscal mapeia para ``YYYYQ2`` calendário).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

DEFAULT_MAX_DESVIO_DIAS = 45

_QUARTER_RE = re.compile(r"^(?:CY)?(\d{4})Q([1-4])$", re.IGNORECASE)

# Bandas inclusivas de duração em dias calendário para classificar fatos de fluxo EDGAR
# (acomodam calendários padrão e de 52/53 semanas).
DURATION_Q_MIN = 75
DURATION_Q_MAX = 105
DURATION_YTD_6M_MIN = 165
DURATION_YTD_6M_MAX = 198
DURATION_YTD_9M_MIN = 255
DURATION_YTD_9M_MAX = 290
DURATION_FY_MIN = 345
DURATION_FY_MAX = 385


class CalendarizationError(ValueError):
    """Erro ao calendarizar uma data fim fiscal fora da tolerância de desvio."""


@dataclass(frozen=True)
class CalendarQuarter:
    """Representação canônica de um trimestre calendário mapeado a partir de uma data fiscal."""

    ano: int
    trimestre: int
    periodo: str
    frame_calendario: str
    data_fim_calendario: date
    desvio_dias: int

    @property
    def index(self) -> int:
        return quarter_to_index(self.ano, self.trimestre)


def parse_iso_date(value: date | str) -> date:
    """Converte ``date`` ou string ``YYYY-MM-DD`` em ``datetime.date``."""
    if isinstance(value, date):
        return value
    cleaned = str(value).strip()[:10]
    return date.fromisoformat(cleaned)


def quarter_end_date(ano: int, trimestre: int) -> date:
    """Retorna a data calendário padrão de encerramento do trimestre (1..4)."""
    if trimestre == 1:
        return date(ano, 3, 31)
    if trimestre == 2:
        return date(ano, 6, 30)
    if trimestre == 3:
        return date(ano, 9, 30)
    if trimestre == 4:
        return date(ano, 12, 31)
    raise ValueError(f"Trimestre inválido: {trimestre}. Esperado 1..4.")


def format_quarter(ano: int, trimestre: int, *, with_cy_prefix: bool = False) -> str:
    """Formata ano e trimestre como ``YYYYQn`` (ou ``CY{ano}Q{tri}``)."""
    if not 1 <= trimestre <= 4:
        raise ValueError(f"Trimestre inválido: {trimestre}. Esperado 1..4.")
    base = f"{ano:04d}Q{trimestre}"
    return f"CY{base}" if with_cy_prefix else base


def parse_quarter_str(periodo: str) -> tuple[int, int]:
    """Faz parsing de ``YYYYQn`` ou ``CY{ano}Q{tri}`` em ``(ano, trimestre)``."""
    m = _QUARTER_RE.match(str(periodo).strip())
    if not m:
        raise ValueError(f"Período trimestral inválido: {periodo!r}. Esperado 'YYYYQn' ou 'CYYYYYQn'.")
    return int(m.group(1)), int(m.group(2))


def quarter_to_index(ano: int, trimestre: int) -> int:
    """Converte ``(ano, trimestre)`` em índice inteiro monotônico."""
    if not 1 <= trimestre <= 4:
        raise ValueError(f"Trimestre inválido: {trimestre}. Esperado 1..4.")
    return ano * 4 + (trimestre - 1)


def index_to_quarter(idx: int) -> tuple[int, int]:
    """Converte índice inteiro monotônico de volta para ``(ano, trimestre)``."""
    ano = idx // 4
    trimestre = (idx % 4) + 1
    return ano, trimestre


def shift_quarter(periodo: str, delta: int, *, with_cy_prefix: bool = False) -> str:
    """Desloca um período trimestral em ``delta`` trimestres."""
    ano, tri = parse_quarter_str(periodo)
    new_ano, new_tri = index_to_quarter(quarter_to_index(ano, tri) + delta)
    return format_quarter(new_ano, new_tri, with_cy_prefix=with_cy_prefix)


def previous_quarters(periodo: str, count: int = 4, *, with_cy_prefix: bool = False) -> list[str]:
    """Retorna os ``count`` trimestres calendário consecutivos terminando em ``periodo`` (ordem crescente)."""
    if count < 1:
        raise ValueError(f"count deve ser >= 1, obtido {count}.")
    ano, tri = parse_quarter_str(periodo)
    end_idx = quarter_to_index(ano, tri)
    out: list[str] = []
    for idx in range(end_idx - count + 1, end_idx + 1):
        y, q = index_to_quarter(idx)
        out.append(format_quarter(y, q, with_cy_prefix=with_cy_prefix))
    return out


def quarter_range(start_periodo: str, end_periodo: str, *, with_cy_prefix: bool = False) -> list[str]:
    """Lista todos os trimestres calendário consecutivos no intervalo fechado ``[start_periodo, end_periodo]``."""
    s_ano, s_tri = parse_quarter_str(start_periodo)
    e_ano, e_tri = parse_quarter_str(end_periodo)
    s_idx = quarter_to_index(s_ano, s_tri)
    e_idx = quarter_to_index(e_ano, e_tri)
    if s_idx > e_idx:
        return []
    return [format_quarter(*index_to_quarter(i), with_cy_prefix=with_cy_prefix) for i in range(s_idx, e_idx + 1)]


def map_end_date_to_calendar_quarter(
    end_date: date | str,
    *,
    max_desvio_dias: int = DEFAULT_MAX_DESVIO_DIAS,
) -> CalendarQuarter:
    """Mapeia a data ``end`` de um período fiscal para o trimestre calendário ``YYYYQ1..Q4``.

    Exemplos:
    - ``2024-06-30`` (MSFT FY24 Q4) -> ``2024Q2`` (``CY2024Q2``, ``desvio_dias=0``)
    - ``2024-09-30`` (MSFT FY25 Q1) -> ``2024Q3`` (``CY2024Q3``, ``desvio_dias=0``)
    - ``2025-01-26`` (52/53 semanas) -> ``2024Q4`` (``CY2024Q4``, ``desvio_dias=26``)
    """
    dt = parse_iso_date(end_date)
    y = dt.year
    candidates = [
        (y - 1, 4, quarter_end_date(y - 1, 4)),
        (y, 1, quarter_end_date(y, 1)),
        (y, 2, quarter_end_date(y, 2)),
        (y, 3, quarter_end_date(y, 3)),
        (y, 4, quarter_end_date(y, 4)),
        (y + 1, 1, quarter_end_date(y + 1, 1)),
    ]

    best_ano, best_tri, best_end = min(candidates, key=lambda item: (abs((dt - item[2]).days), item[2]))
    desvio = abs((dt - best_end).days)
    if desvio > max_desvio_dias:
        raise CalendarizationError(
            f"Data fim fiscal {dt.isoformat()} excede desvio máximo de {max_desvio_dias} dias "
            f"(mais próximo: {format_quarter(best_ano, best_tri)} em {best_end.isoformat()}, desvio={desvio} dias)."
        )

    periodo = format_quarter(best_ano, best_tri, with_cy_prefix=False)
    frame = format_quarter(best_ano, best_tri, with_cy_prefix=True)
    return CalendarQuarter(
        ano=best_ano,
        trimestre=best_tri,
        periodo=periodo,
        frame_calendario=frame,
        data_fim_calendario=best_end,
        desvio_dias=desvio,
    )


def classify_period_duration(start_date: date | str, end_date: date | str) -> str | None:
    """Classifica um período de fluxo EDGAR por duração em dias calendário inclusivos.

    Retorna:
    - ``'Q'``: trimestre isolado (~90 dias, faixa 75..105)
    - ``'YTD_6M'``: acumulado de 6 meses (~180 dias, faixa 165..198)
    - ``'YTD_9M'``: acumulado de 9 meses (~270 dias, faixa 255..290)
    - ``'FY'``: ano fiscal completo (~365 dias, faixa 345..385)
    - ``None``: duração fora das faixas padronizadas
    """
    start_dt = parse_iso_date(start_date)
    end_dt = parse_iso_date(end_date)
    if end_dt < start_dt:
        return None
    days = (end_dt - start_dt).days + 1
    if DURATION_Q_MIN <= days <= DURATION_Q_MAX:
        return "Q"
    if DURATION_YTD_6M_MIN <= days <= DURATION_YTD_6M_MAX:
        return "YTD_6M"
    if DURATION_YTD_9M_MIN <= days <= DURATION_YTD_9M_MAX:
        return "YTD_9M"
    if DURATION_FY_MIN <= days <= DURATION_FY_MAX:
        return "FY"
    return None
