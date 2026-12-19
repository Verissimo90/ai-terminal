"""Testes estáticos AST de isolamento de imports e escopo negado (Regressão (d) e R20)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from terminal.db import PROJECT_ROOT

pytestmark = getattr(pytest.mark, "4A")

FORBIDDEN_IN_QUANT = (
    "hmmlearn",
    "sklearn.cluster",
    "sklearn.mixture",
    "statsmodels.tsa.regime_switching",
    "scipy.optimize",
    "cvxpy",
    "langchain",
    "chromadb",
    "faiss",
    "pinecone",
)

FORBIDDEN_IN_UI = (
    "yfinance",
    "requests",
    "httpx",
    "urllib.request",
)


def _extract_imported_modules(py_file: Path) -> set[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module)
                for alias in node.names:
                    imported.add(f"{node.module}.{alias.name}")
    return imported


def _matches_prefix(mod: str, forbidden: str) -> bool:
    return mod == forbidden or mod.startswith(f"{forbidden}.") or mod.startswith(forbidden)


def test_isolation_outside_quant_only_cli_and_read_model_import_quant() -> None:
    """Regressão (d): fora de src/terminal/quant/, apenas cli.py e read_model.py podem importar terminal.quant."""
    src_terminal = PROJECT_ROOT / "src" / "terminal"
    quant_dir = (src_terminal / "quant").resolve()
    allowed_importers = {"cli.py", "read_model.py"}

    violations: list[str] = []
    for py_file in src_terminal.rglob("*.py"):
        if quant_dir in py_file.resolve().parents:
            continue
        imports = _extract_imported_modules(py_file)
        imports_quant = [m for m in imports if m == "terminal.quant" or m.startswith("terminal.quant.")]
        if imports_quant and py_file.name not in allowed_importers:
            violations.append(f"{py_file.relative_to(PROJECT_ROOT)} imports {imports_quant}")

    assert not violations, f"Imports proibidos de terminal.quant fora da fronteira: {violations}"


def test_isolation_inside_quant_only_io_imports_terminal_core() -> None:
    """Regressão (d): dentro de src/terminal/quant/, apenas quant/io/ pode importar terminal.* externo."""
    quant_dir = (PROJECT_ROOT / "src" / "terminal" / "quant").resolve()
    io_dir = (quant_dir / "io").resolve()

    violations: list[str] = []
    for py_file in quant_dir.rglob("*.py"):
        if io_dir in py_file.resolve().parents:
            continue
        imports = _extract_imported_modules(py_file)
        core_imports = [
            m
            for m in imports
            if (m == "terminal" or m.startswith("terminal."))
            and not (m == "terminal.quant" or m.startswith("terminal.quant."))
        ]
        if core_imports:
            violations.append(f"{py_file.relative_to(PROJECT_ROOT)} imports {core_imports}")

    assert not violations, f"Módulos fora de quant/io/ importando terminal core: {violations}"


def test_forbidden_imports_in_quant() -> None:
    """R20 & Regressão (d): nenhum pacote de escopo negado (HMM, clustering, otimização, LangChain, vetoriais)."""
    quant_dir = PROJECT_ROOT / "src" / "terminal" / "quant"
    violations: list[str] = []
    for py_file in quant_dir.rglob("*.py"):
        imports = _extract_imported_modules(py_file)
        for mod in imports:
            for forb in FORBIDDEN_IN_QUANT:
                if _matches_prefix(mod, forb):
                    violations.append(f"{py_file.relative_to(PROJECT_ROOT)} imports {mod} (proibido: {forb})")
    assert not violations, f"Imports proibidos detectados em quant/: {violations}"


def test_forbidden_network_imports_in_ui() -> None:
    """Regressão (d): UI (app/) não pode importar yfinance, requests, httpx ou urllib.request."""
    app_dir = PROJECT_ROOT / "app"
    if not app_dir.exists():
        pytest.skip("Diretório app/ ausente")
    violations: list[str] = []
    for py_file in app_dir.rglob("*.py"):
        imports = _extract_imported_modules(py_file)
        for mod in imports:
            for forb in FORBIDDEN_IN_UI:
                if mod == forb or mod.startswith(f"{forb}."):
                    violations.append(f"{py_file.relative_to(PROJECT_ROOT)} imports {mod}")
    assert not violations, f"Imports de rede proibidos na UI: {violations}"


FORBIDDEN_CEILING_SYMBOLS = (
    "backtest",
    "pnl",
    "profit_and_loss",
    "sharpe",
    "sortino",
    "calmar",
    "optimize",
    "optimizer",
    "portfolio",
    "sizing",
    "position_size",
    "slippage",
    "execution_cost",
    "weights",
    "rebalance",
    "leverage",
    "order_size",
    "trade_size",
)


@getattr(pytest.mark, "4B")
def test_no_backtest_pnl_or_optimization_symbols_in_ceiling() -> None:
    """AC-4B-7 & R14: nenhum símbolo ou import de backtest/PnL/otimização em src/terminal/quant/ceiling/."""
    ceiling_dir = PROJECT_ROOT / "src" / "terminal" / "quant" / "ceiling"
    assert ceiling_dir.exists(), "Diretório src/terminal/quant/ceiling/ não encontrado"

    py_files = list(ceiling_dir.rglob("*.py"))
    assert py_files, "Nenhum arquivo .py encontrado em ceiling/"

    violations: list[str] = []
    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        symbols: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    symbols.add(alias.name)
                    if alias.asname:
                        symbols.add(alias.asname)
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    symbols.add(node.module)
                for alias in node.names:
                    symbols.add(alias.name)
                    if alias.asname:
                        symbols.add(alias.asname)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                symbols.add(node.name)
            elif isinstance(node, ast.Name):
                symbols.add(node.id)
            elif isinstance(node, ast.Attribute):
                symbols.add(node.attr)
            elif isinstance(node, ast.arg):
                symbols.add(node.arg)

        for sym in sorted(symbols):
            low = sym.lower()
            for forb in FORBIDDEN_CEILING_SYMBOLS:
                if forb in low:
                    violations.append(
                        f"{py_file.relative_to(PROJECT_ROOT)} contém símbolo proibido '{sym}' (match: '{forb}')"
                    )

    assert not violations, f"Símbolos proibidos em ceiling/: {violations}"
