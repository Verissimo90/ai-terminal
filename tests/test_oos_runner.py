"""Testes do orquestrador diário OOS (`scripts/run_oos_daily.py`) e do workflow GitHub Actions."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
LIVE_DB = REPO_ROOT / "data" / "ai_terminal.db"
RUNNER_SCRIPT = REPO_ROOT / "scripts" / "run_oos_daily.py"
WORKFLOW_FILE = REPO_ROOT / ".github" / "workflows" / "daily_oos.yml"

REQUIRED_OUTPUT_KEYS = {
    "status",
    "asof",
    "latest_spx_date",
    "last_decision_date",
    "db_sha256_before",
    "db_sha256_after",
    "db_changed",
    "ceiling_final",
    "ceiling_b",
    "b_data_ref",
    "tese_geral",
    "warnings",
    "steps",
    "error",
}


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_runner_module():
    spec = importlib.util.spec_from_file_location("run_oos_daily_mod", RUNNER_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _query_dates(db_path: Path) -> tuple[str, str]:
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        latest_spx = conn.execute(
            """
            SELECT MAX(data_pregao)
            FROM vw_precos_diarios_atuais
            WHERE fonte = 'YFINANCE' AND ticker = 'SPX' AND close_bruto > 0
            """
        ).fetchone()[0]
        last_dec = conn.execute(
            "SELECT MAX(asof_date) FROM quant_decision_daily"
        ).fetchone()[0]
        return str(latest_spx)[:10], str(last_dec)[:10]
    finally:
        conn.close()


def _insert_synthetic_spx(db_path: Path, trade_date: str) -> None:
    """Insere um novo pregão SPX em precos_diarios na cópia temporária."""
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            """
            SELECT open_bruto, high_bruto, low_bruto, close_bruto, fator_ajuste, volume, moeda, run_id
            FROM precos_diarios
            WHERE fonte = 'YFINANCE' AND ticker = 'SPX'
            ORDER BY data_pregao DESC, id DESC
            LIMIT 1
            """
        ).fetchone()
        assert row is not None
        conn.execute(
            """
            INSERT INTO precos_diarios (
                ticker, data_pregao, fonte, open_bruto, high_bruto, low_bruto,
                close_bruto, fator_ajuste, volume, moeda, run_id, coletado_em
            ) VALUES (?, ?, 'YFINANCE', ?, ?, ?, ?, ?, ?, ?, ?, '2026-12-20T00:00:00Z')
            """,
            ("SPX", trade_date, *row),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_synthetic_decision(db_path: Path, asof_date: str) -> None:
    """Clona a última decisão de quant_decision_daily para o novo asof_date na cópia temporária."""
    conn = sqlite3.connect(str(db_path))
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(quant_decision_daily)").fetchall()]
        last = conn.execute(
            f"SELECT {', '.join(cols)} FROM quant_decision_daily ORDER BY asof_date DESC LIMIT 1"
        ).fetchone()
        assert last is not None
        vals = dict(zip(cols, last))
        vals["asof_date"] = asof_date
        vals["b_data_ref"] = asof_date
        placeholders = ", ".join("?" for _ in cols)
        conn.execute(
            f"INSERT INTO quant_decision_daily ({', '.join(cols)}) VALUES ({placeholders})",
            [vals[c] for c in cols],
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def temp_db_copy():
    """Cria cópia descartável do banco em %TEMP% e remove tudo ao final."""
    assert LIVE_DB.exists(), f"Banco vivo não encontrado em {LIVE_DB}"
    tmp_dir = Path(tempfile.mkdtemp(prefix="ai_terminal_oos_test_"))
    try:
        dst = tmp_dir / "ai_terminal.db"
        shutil.copy2(LIVE_DB, dst)
        yield dst
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_workflow_yaml_contract() -> None:
    raw_text = WORKFLOW_FILE.read_text(encoding="utf-8")
    wf = yaml.safe_load(raw_text)

    assert wf["defaults"]["run"]["shell"] == "bash"
    assert wf["permissions"] == {"contents": "write"}
    assert wf["concurrency"] == {
        "group": "ai-terminal-oos-db",
        "cancel-in-progress": False,
    }

    on_cfg = wf.get("on") if "on" in wf else wf.get(True)
    assert isinstance(on_cfg, dict)
    assert on_cfg["schedule"] == [{"cron": "30 22 * * 1-5"}]
    assert "workflow_dispatch" in on_cfg
    wd_inputs = on_cfg["workflow_dispatch"]["inputs"]
    assert {"asof", "dry_run", "force"}.issubset(set(wd_inputs.keys()))

    job = wf["jobs"]["daily_oos"]
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] == 20

    steps = job["steps"]
    gh_steps = [s for s in steps if isinstance(s.get("run"), str) and "gh release" in s["run"]]
    assert len(gh_steps) >= 2
    for s in gh_steps:
        assert s.get("env", {}).get("GH_TOKEN") == "${{ github.token }}"

    for s in steps:
        run_script = s.get("run")
        if isinstance(run_script, str) and "\n" in run_script.strip():
            first_line = run_script.strip().splitlines()[0].strip()
            assert first_line == "set -euo pipefail"

    run_oos_step = next(s for s in steps if s.get("id") == "run_oos")
    assert "jq -r" in run_oos_step["run"]
    assert "FRED_API_KEY" in run_oos_step["env"]
    assert "SEC_EDGAR_USER_AGENT" in run_oos_step["env"]

    upload_step = steps[-1]
    cond = str(upload_step.get("if", ""))
    assert "steps.run_oos.outputs.status == 'OK'" in cond
    assert "steps.run_oos.outputs.changed == 'true'" in cond
    assert "inputs.dry_run != true" in cond

    assert "--skip-verify" in raw_text
    assert "--skip-verify" in RUNNER_SCRIPT.read_text(encoding="utf-8")


def test_noop_no_new_session_dynamic(temp_db_copy: Path) -> None:
    latest_spx, last_dec = _query_dates(temp_db_copy)
    assert latest_spx <= last_dec, (
        f"Esperado latest_spx ({latest_spx}) <= last_decision ({last_dec}) para testar NOOP dinâmico."
    )

    sha_before = _sha256(temp_db_copy)
    summary_md = temp_db_copy.parent / "summary.md"

    proc = subprocess.run(
        [
            sys.executable,
            str(RUNNER_SCRIPT),
            "--db",
            str(temp_db_copy),
            "--skip-prices",
            "--summary-file",
            str(summary_md),
        ],
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    stdout_lines = proc.stdout.strip().splitlines()
    assert len(stdout_lines) == 1, f"stdout deve ter exatamente 1 linha JSON: {proc.stdout!r}"

    payload = json.loads(stdout_lines[0])
    assert REQUIRED_OUTPUT_KEYS.issubset(payload.keys())
    assert payload["status"] == "NOOP_NO_NEW_SESSION"
    assert payload["latest_spx_date"] == latest_spx
    assert payload["last_decision_date"] == last_dec
    assert payload["asof"] == latest_spx
    assert payload["db_changed"] is False
    assert payload["db_sha256_before"] == sha_before
    assert payload["db_sha256_after"] == sha_before
    assert payload["error"] is None
    assert _sha256(temp_db_copy) == sha_before
    assert not temp_db_copy.with_name(f"{temp_db_copy.name}.tmp").exists()

    summary_text = summary_md.read_text(encoding="utf-8")
    assert "NOOP_NO_NEW_SESSION" in summary_text
    assert sha_before in summary_text


def test_pipeline_order_and_subprocess_contracts(
    temp_db_copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_runner_module()
    latest_spx, _ = _query_dates(temp_db_copy)
    next_session = (date.fromisoformat(latest_spx) + timedelta(days=1)).isoformat()
    tmp_db_expected = temp_db_copy.with_name(f"{temp_db_copy.name}.tmp").resolve()

    monkeypatch.setenv("FRED_API_KEY", "dummy-test-key")
    captured: list[tuple[list[str], dict[str, str], Path]] = []

    def fake_run(cmd: list[str], *, cwd: Any = None, env: Any = None, **kwargs: Any):
        captured.append((list(cmd), dict(env or {}), Path(cwd)))
        cli_tail = cmd[3:]
        if cli_tail[0] == "update-mvp1":
            _insert_synthetic_spx(tmp_db_expected, next_session)
        elif cli_tail[:2] == ["quant", "run-daily"]:
            _insert_synthetic_decision(tmp_db_expected, next_session)
        return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}\n', stderr="")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)

    sha_before = _sha256(temp_db_copy)
    summary_md = temp_db_copy.parent / "summary_ok.md"
    exit_code, payload = mod.run_oos_daily(
        ["--db", str(temp_db_copy), "--summary-file", str(summary_md)]
    )

    assert exit_code == 0
    assert payload["status"] == "OK"
    assert payload["asof"] == next_session
    assert payload["latest_spx_date"] == next_session
    assert payload["db_sha256_before"] == sha_before
    assert payload["db_changed"] is True
    assert payload["error"] is None
    assert not tmp_db_expected.exists()

    ordered_summary = [
        (
            cmd[3:5] if cmd[3] == "quant" else [cmd[3]],
            env.get("PYTHONPATH"),
            cwd,
            Path(cmd[cmd.index("--db") + 1]).resolve(),
            tuple(cmd[cmd.index("--db") + 2 :]),
        )
        for cmd, env, cwd in captured
    ]

    assert ordered_summary == [
        (["update-mvp1"], "src", REPO_ROOT, tmp_db_expected, ("--skip-edgar",)),
        (["update-mvp2-data"], "src", REPO_ROOT, tmp_db_expected, ()),
        (["evaluate-mvp2"], "src", REPO_ROOT, tmp_db_expected, ("--data-ref", next_session)),
        (
            ["quant", "run-daily"],
            "src",
            REPO_ROOT,
            tmp_db_expected,
            ("--asof", next_session, "--skip-verify"),
        ),
    ]


def test_atomicity_on_partial_failure(
    temp_db_copy: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_runner_module()
    latest_spx, _ = _query_dates(temp_db_copy)
    next_session = (date.fromisoformat(latest_spx) + timedelta(days=1)).isoformat()
    tmp_db_expected = temp_db_copy.with_name(f"{temp_db_copy.name}.tmp").resolve()
    sha_before = _sha256(temp_db_copy)

    monkeypatch.delenv("FRED_API_KEY", raising=False)

    def fake_run(cmd: list[str], *, cwd: Any = None, env: Any = None, **kwargs: Any):
        cli_tail = cmd[3:]
        if cli_tail[0] == "update-mvp1":
            # Muta fisicamente o arquivo .tmp para comprovar que o original não é alterado
            _insert_synthetic_spx(tmp_db_expected, next_session)
            return subprocess.CompletedProcess(cmd, 0, stdout="prices ok\n", stderr="")
        if cli_tail[0] == "update-mvp2-data":
            assert "--skip-fred" in cli_tail
            return subprocess.CompletedProcess(cmd, 0, stdout="mvp2-data ok\n", stderr="")
        if cli_tail[0] == "evaluate-mvp2":
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="Erro simulado em evaluate-mvp2"
            )
        raise AssertionError(f"Subcomando não deveria ser executado após falha: {cmd}")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)

    with pytest.raises(SystemExit) as exc_info:
        mod.main(["--db", str(temp_db_copy)])

    assert exc_info.value.code == 1
    out = capsys.readouterr().out
    out_lines = out.strip().splitlines()
    assert len(out_lines) == 1

    payload = json.loads(out_lines[0])
    assert REQUIRED_OUTPUT_KEYS.issubset(payload.keys())
    assert payload["status"] == "FAILED"
    assert payload["db_changed"] is False
    assert payload["db_sha256_before"] == sha_before
    assert payload["db_sha256_after"] == sha_before
    assert any("FRED_API_KEY" in w for w in payload["warnings"])
    assert "evaluate-mvp2" in str(payload["error"])
    assert _sha256(temp_db_copy) == sha_before
    assert not tmp_db_expected.exists()
    assert not Path(f"{tmp_db_expected}-wal").exists()
    assert not Path(f"{tmp_db_expected}-shm").exists()


def test_force_never_overwrites_existing_decision(temp_db_copy: Path) -> None:
    sha_before = _sha256(temp_db_copy)
    mod = _load_runner_module()
    exit_code, payload = mod.run_oos_daily(
        ["--db", str(temp_db_copy), "--skip-prices", "--force"]
    )
    assert exit_code == 0
    assert payload["status"] == "NOOP_ALREADY_EVALUATED"
    assert payload["db_changed"] is False
    assert _sha256(temp_db_copy) == sha_before
    assert not temp_db_copy.with_name(f"{temp_db_copy.name}.tmp").exists()


def test_quant_run_daily_json_error_detail_is_preserved(
    temp_db_copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_runner_module()
    latest_spx, _ = _query_dates(temp_db_copy)
    next_session = (date.fromisoformat(latest_spx) + timedelta(days=1)).isoformat()
    tmp_db_expected = temp_db_copy.with_name(f"{temp_db_copy.name}.tmp").resolve()
    sha_before = _sha256(temp_db_copy)

    monkeypatch.setenv("FRED_API_KEY", "dummy-test-key")
    expected_detail = (
        "[factors] Conflito de row_sha256 em quant_factor_series para chave "
        "{'trade_date': '2025-08-13', 'factor_code': 'F3'}: existente=aaa, novo=bbb."
    )
    quant_envelope = json.dumps(
        {
            "schema": "quant.cli.v1",
            "command": "run-daily",
            "asof": next_session,
            "exit_code": 8,
            "status": "FAILED",
            "errors": [{"step": "factors", "code": "NONDETERMINISM", "detail": expected_detail}],
            "result": {"stopped_at_step": "factors"},
        },
        indent=2,
        ensure_ascii=False,
    )

    def fake_run(cmd: list[str], *, cwd: Any = None, env: Any = None, **kwargs: Any):
        cli_tail = cmd[3:]
        if cli_tail[0] == "update-mvp1":
            _insert_synthetic_spx(tmp_db_expected, next_session)
            return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}\n', stderr="")
        if cli_tail[0] in ("update-mvp2-data", "evaluate-mvp2"):
            return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}\n', stderr="")
        if cli_tail[:2] == ["quant", "run-daily"]:
            return subprocess.CompletedProcess(cmd, 8, stdout=quant_envelope + "\n", stderr="")
        raise AssertionError(f"Comando inesperado: {cmd}")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)

    exit_code, payload = mod.run_oos_daily(["--db", str(temp_db_copy)])
    assert exit_code == 1
    assert payload["status"] == "FAILED"
    assert payload["error"] == f"Etapa quant-run-daily falhou (exit 8): {expected_detail}"
    assert not str(payload["error"]).rstrip().endswith(": }")
    assert _sha256(temp_db_copy) == sha_before
