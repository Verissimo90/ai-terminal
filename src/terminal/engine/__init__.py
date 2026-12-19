"""Motor determinístico do MVP 2 (Bloco 3B): KPIs por pilar, Falseabilidade F1–F5, Sinais S1–S5 e Semáforos P1–P6."""

from __future__ import annotations

from terminal.engine.common import ENGINE_IN_SAMPLE_CUTOFF, evaluate_mvp2_engine, is_in_sample_date

__all__ = [
    "ENGINE_IN_SAMPLE_CUTOFF",
    "evaluate_mvp2_engine",
    "is_in_sample_date",
]
