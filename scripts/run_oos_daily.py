#!/usr/bin/env python3
"""Orquestrador diário out-of-sample (OOS) do AI Terminal.

Executa a CLI existente (`python -m terminal.cli ...`) de forma atômica sobre uma
cópia temporária `<db>.tmp`, preservando o banco original bit-a-bit em falhas,
`NOOP_*` ou `--dry-run`.

Contrato de saída:
- `stdout`: exatamente 1 linha JSON válida seguindo o schema operacional.
- `stderr`: todos os logs do runner e dos subcomandos invocados.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import date
from pathlib import Path
from typing import Any, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = Path("data/ai_terminal.db")


def _log(msg: str) -> None:
    print(f"[run_oos_daily] {msg}", file=sys.stderr)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _open_ro(db_path: Path) -> sqlite3.Connection:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _check_integrity(db_path: Path) -> tuple[bool, str]:
    conn = _open_ro(db_path)
    try:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
        vals = [str(r[0]) for r in rows]
        ok = len(vals) == 1 and vals[0].lower() == "ok"
        return ok, "; ".join(vals)
    finally:
        conn.close()


def _query_spx_and_decision_dates(db_path: Path) -> tuple[str | None, str | None]:
    conn = _open_ro(db_path)
    try:
        spx_row = conn.execute(
            """
            SELECT MAX(data_pregao) AS max_date
            FROM vw_precos_diarios_atuais
            WHERE fonte = 'YFINANCE' AND ticker = 'SPX' AND close_bruto > 0
            """
        ).fetchone()
        dec_row = conn.execute(
            "SELECT MAX(asof_date) AS max_asof FROM quant_decision_daily"
        ).fetchone()
        latest_spx = str(spx_row["max_date"])[:10] if spx_row and spx_row["max_date"] else None
        last_dec = str(dec_row["max_asof"])[:10] if dec_row and dec_row["max_asof"] else None
        return latest_spx, last_dec
    finally:
        conn.close()


def _has_decision_for_date(db_path: Path, target_asof: str) -> bool:
    conn = _open_ro(db_path)
    try:
        row = conn.execute(
            "SELECT 1 FROM quant_decision_daily WHERE asof_date = ? LIMIT 1",
            (target_asof,),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def _check_session_price_completeness(
    db_path: Path, target_asof: str
) -> tuple[int, int, list[str]]:
    """Verifica se todos os ativos e benchmarks ativos têm barra válida em target_asof."""
    conn = _open_ro(db_path)
    try:
        expected_rows = conn.execute(
            """
            SELECT ticker FROM cfg_ativos WHERE ativo = 1
            UNION
            SELECT codigo AS ticker FROM cfg_benchmarks WHERE ativo = 1
            """
        ).fetchall()
        expected = sorted({str(r[0]) for r in expected_rows if r[0]})
        if not expected:
            return 0, 0, []

        present_rows = conn.execute(
            """
            SELECT DISTINCT ticker
            FROM vw_precos_diarios_atuais
            WHERE fonte = 'YFINANCE'
              AND data_pregao = ?
              AND close_bruto > 0
              AND close_ajustado > 0
            """,
            (target_asof,),
        ).fetchall()
        present = {str(r[0]) for r in present_rows if r[0]}
        missing = [t for t in expected if t not in present]
        n_total = len(expected)
        n_ok = n_total - len(missing)
        return n_ok, n_total, missing
    finally:
        conn.close()


def _read_decision_and_thesis(
    db_path: Path, target_asof: str
) -> tuple[str | None, str | None, str | None, str | None]:
    conn = _open_ro(db_path)
    try:
        dec = conn.execute(
            """
            SELECT ceiling_final, ceiling_b, b_data_ref
            FROM quant_decision_daily
            WHERE asof_date = ?
            LIMIT 1
            """,
            (target_asof,),
        ).fetchone()
        fals = conn.execute(
            """
            SELECT estado
            FROM falseabilidade_estado
            WHERE condicao_id = 'TESE_GERAL' AND data_ref <= ?
            ORDER BY data_ref DESC, id DESC
            LIMIT 1
            """,
            (target_asof,),
        ).fetchone()
        ceiling_final = str(dec["ceiling_final"]) if dec and dec["ceiling_final"] is not None else None
        ceiling_b = str(dec["ceiling_b"]) if dec and dec["ceiling_b"] is not None else None
        b_data_ref = str(dec["b_data_ref"])[:10] if dec and dec["b_data_ref"] is not None else None
        tese_geral = str(fals["estado"]) if fals and fals["estado"] is not None else None
        return ceiling_final, ceiling_b, b_data_ref, tese_geral
    finally:
        conn.close()


def _sidecar_paths(db_path: Path) -> list[Path]:
    return [
        Path(f"{db_path}-wal"),
        Path(f"{db_path}-shm"),
        Path(f"{db_path}-journal"),
    ]


def _cleanup_tmp(tmp_db: Path) -> None:
    for p in [*_sidecar_paths(tmp_db), tmp_db]:
        try:
            if p.exists():
                p.unlink()
        except OSError as exc:
            _log(f"WARN: falha ao remover temporário {p}: {exc}")


def _checkpoint_and_strip_sidecars(tmp_db: Path) -> None:
    wal = Path(f"{tmp_db}-wal")
    if wal.exists():
        conn = sqlite3.connect(str(tmp_db))
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
    for p in _sidecar_paths(tmp_db):
        if p.exists():
            p.unlink()


def _extract_step_error(returncode: int, stdout: str, stderr: str) -> str:
    """Extrai detalhe legível de erro de um subcomando CLI (com suporte ao envelope JSON quant.cli.v1)."""
    out_clean = stdout.strip()
    if out_clean:
        try:
            parsed = json.loads(out_clean)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            errors = parsed.get("errors")
            if isinstance(errors, list) and errors:
                first = errors[0]
                if isinstance(first, dict):
                    detail = str(first.get("detail") or "").strip()
                    if detail:
                        return detail
                    code = str(first.get("code") or "").strip()
                    if code:
                        return code
                elif first is not None and str(first).strip():
                    return str(first).strip()
            err_msg = str(parsed.get("error") or "").strip()
            if err_msg:
                return err_msg

            envelope_keys = ("schema", "status", "exit_code", "warnings", "result", "errors")
            has_envelope = any(k in parsed for k in envelope_keys)
            if has_envelope or not stderr.strip():
                parts: list[str] = []
                env_status = str(parsed.get("status") or "").strip()
                env_exit_code = parsed.get("exit_code")
                code_val = env_exit_code if env_exit_code is not None else returncode
                if env_status:
                    parts.append(f"status={env_status} exit_code={code_val}")
                else:
                    parts.append(f"exit_code={code_val}")

                result_obj = parsed.get("result")
                failed_steps: list[str] = []
                stopped_at = ""
                if isinstance(result_obj, dict):
                    raw_steps = result_obj.get("steps")
                    if isinstance(raw_steps, list):
                        for st in raw_steps:
                            if isinstance(st, dict):
                                s_code = st.get("exit_code")
                                if s_code is not None and s_code != 0:
                                    s_name = str(st.get("step") or st.get("name") or "?").strip()
                                    failed_steps.append(f"{s_name}:{s_code}")
                    stopped_at = str(result_obj.get("stopped_at_step") or "").strip()

                if failed_steps:
                    parts.append(f"steps=[{', '.join(failed_steps)}]")
                elif stopped_at:
                    parts.append(f"stopped_at={stopped_at}")

                warn_items: list[str] = []
                seen_warns: set[str] = set()
                raw_warnings = parsed.get("warnings")
                if isinstance(raw_warnings, list):
                    for w in raw_warnings:
                        if isinstance(w, dict):
                            w_code = str(w.get("code") or "").strip()
                            w_detail = str(w.get("detail") or "").strip()
                            if w_code and w_detail:
                                item = f"{w_code} ({w_detail})"
                            elif w_code:
                                item = w_code
                            elif w_detail:
                                item = w_detail
                            else:
                                continue
                        elif w is not None and str(w).strip():
                            item = str(w).strip()
                        else:
                            continue
                        if item not in seen_warns:
                            seen_warns.add(item)
                            warn_items.append(item)

                if warn_items:
                    warn_preview = "; ".join(warn_items[:6])
                    if len(warn_items) > 6:
                        warn_preview += f"; ... (+{len(warn_items) - 6})"
                    parts.append(f"warnings=[{warn_preview}]")

                return "; ".join(parts)

    err_lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    if err_lines:
        return err_lines[-1]

    out_lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if out_lines:
        return out_lines[-1]

    return f"exit_code={returncode}"


def _run_cli_step(name: str, cli_args: list[str]) -> tuple[dict[str, Any], str]:
    cmd = [sys.executable, "-m", "terminal.cli", *cli_args]
    env = {**os.environ, "PYTHONPATH": "src"}
    _log(f"step={name} cmd={' '.join(cmd)}")
    t0 = time.monotonic()
    proc = subprocess.run(
        cmd,
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    duration_s = round(time.monotonic() - t0, 3)

    if proc.stdout:
        print(f"--- [{name}] stdout ---\n{proc.stdout.rstrip()}", file=sys.stderr)
    if proc.stderr:
        print(f"--- [{name}] stderr ---\n{proc.stderr.rstrip()}", file=sys.stderr)

    step_rec = {
        "name": name,
        "exit_code": int(proc.returncode),
        "duration_s": duration_s,
    }
    err_tail = ""
    if proc.returncode != 0:
        err_tail = _extract_step_error(proc.returncode, proc.stdout or "", proc.stderr or "")
    return step_rec, err_tail


def _md_cell(val: Any) -> str:
    if val is None:
        return "`null`"
    if isinstance(val, list):
        if not val:
            return "—"
        return "; ".join(str(x).replace("|", "\\|").replace("\n", " ") for x in val)
    return str(val).replace("|", "\\|").replace("\n", " ")


def _write_summary(summary_path: Path, payload: dict[str, Any]) -> None:
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "status",
        "asof",
        "latest_spx_date",
        "ceiling_final",
        "ceiling_b",
        "b_data_ref",
        "tese_geral",
        "db_changed",
        "db_sha256_after",
        "warnings",
        "error",
    ]
    lines = [
        "## AI Terminal — OOS Daily Run",
        "",
        "| Campo | Valor |",
        "| --- | --- |",
    ]
    for f in fields:
        lines.append(f"| `{f}` | {_md_cell(payload.get(f))} |")
    lines.extend(
        [
            "",
            "### Steps",
            "",
            "| name | exit_code | duration_s |",
            "| --- | ---: | ---: |",
        ]
    )
    steps = payload.get("steps") or []
    if steps:
        for st in steps:
            lines.append(f"| `{st['name']}` | {st['exit_code']} | {st['duration_s']} |")
    else:
        lines.append("| _(nenhum)_ | — | — |")
    lines.append("")

    with summary_path.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def _validate_iso_date(raw: str) -> str:
    return date.fromisoformat(raw.strip()).isoformat()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Orquestrador diário OOS atômico para o AI Terminal."
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="Caminho do banco SQLite (default: data/ai_terminal.db).",
    )
    parser.add_argument(
        "--asof",
        type=str,
        default=None,
        help="Data de referência manual YYYY-MM-DD (opcional; default: último pregão SPX).",
    )
    parser.add_argument(
        "--skip-prices",
        action="store_true",
        help="Pula atualização de preços da Camada A.",
    )
    parser.add_argument(
        "--skip-fred",
        action="store_true",
        help="Repassa --skip-fred para update-mvp2-data.",
    )
    parser.add_argument(
        "--skip-edgar",
        action="store_true",
        help="Repassa --skip-edgar para update-mvp2-data.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Executa o pipeline completo em <db>.tmp sem promover para --db.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Desativa apenas a guarda de feriado/fim de semana (nunca sobrescreve asof já avaliado).",
    )
    parser.add_argument(
        "--summary-file",
        type=Path,
        default=None,
        help="Arquivo Markdown de resumo (ex.: $GITHUB_STEP_SUMMARY).",
    )
    return parser


def run_oos_daily(argv: Sequence[str] | None = None) -> tuple[int, dict[str, Any]]:
    parser = build_parser()
    args = parser.parse_args(argv)

    db_path: Path = args.db.resolve()
    warnings: list[str] = []
    steps: list[dict[str, Any]] = []

    payload: dict[str, Any] = {
        "status": "FAILED",
        "asof": None,
        "latest_spx_date": None,
        "last_decision_date": None,
        "db_sha256_before": "",
        "db_sha256_after": "",
        "db_changed": False,
        "ceiling_final": None,
        "ceiling_b": None,
        "b_data_ref": None,
        "tese_geral": None,
        "warnings": warnings,
        "steps": steps,
        "error": None,
    }

    def _finalize(exit_code: int) -> tuple[int, dict[str, Any]]:
        if db_path.exists():
            payload["db_sha256_after"] = _sha256_file(db_path)
            payload["db_changed"] = bool(
                payload["db_sha256_before"]
                and payload["db_sha256_after"] != payload["db_sha256_before"]
            )
        if args.summary_file is not None:
            try:
                _write_summary(args.summary_file, payload)
            except OSError as exc:
                _log(f"WARN: falha ao escrever summary-file {args.summary_file}: {exc}")
        return exit_code, payload

    manual_asof: str | None = None
    if args.asof is not None and args.asof.strip():
        try:
            manual_asof = _validate_iso_date(args.asof)
        except ValueError as exc:
            payload["error"] = f"--asof inválido (esperado YYYY-MM-DD): {args.asof!r} ({exc})"
            _log(f"ERROR: {payload['error']}")
            return _finalize(1)

    if not db_path.exists():
        payload["error"] = f"Banco SQLite não encontrado: {db_path}"
        _log(f"ERROR: {payload['error']}")
        return _finalize(1)

    try:
        ok_before, detail_before = _check_integrity(db_path)
    except Exception as exc:
        payload["error"] = f"Falha ao validar integridade do banco original: {exc}"
        _log(f"ERROR: {payload['error']}")
        return _finalize(1)

    if not ok_before:
        payload["error"] = f"PRAGMA integrity_check falhou no banco original: {detail_before}"
        _log(f"ERROR: {payload['error']}")
        return _finalize(1)

    payload["db_sha256_before"] = _sha256_file(db_path)
    tmp_db = db_path.with_name(f"{db_path.name}.tmp")
    _cleanup_tmp(tmp_db)

    try:
        shutil.copy2(db_path, tmp_db)

        # 1. Atualizar preços da Camada A em <db>.tmp
        if not args.skip_prices:
            st_prices, err_prices = _run_cli_step(
                "prices",
                ["update-mvp1", "--db", str(tmp_db), "--skip-edgar"],
            )
            steps.append(st_prices)
            if st_prices["exit_code"] != 0:
                payload["error"] = f"Etapa prices falhou (exit {st_prices['exit_code']}): {err_prices}"
                _log(f"ERROR: {payload['error']}")
                return _finalize(1)

        # 2. Ler latest_spx_date e last_decision_date de <db>.tmp
        latest_spx_date, last_decision_date = _query_spx_and_decision_dates(tmp_db)
        payload["latest_spx_date"] = latest_spx_date
        payload["last_decision_date"] = last_decision_date

        if latest_spx_date is None:
            payload["error"] = "Nenhum pregão SPX válido encontrado em vw_precos_diarios_atuais."
            _log(f"ERROR: {payload['error']}")
            return _finalize(1)

        # 3. Resolução de asof e guardas
        if manual_asof is not None:
            if manual_asof > latest_spx_date:
                payload["asof"] = manual_asof
                payload["error"] = (
                    f"--asof ({manual_asof}) é posterior ao último pregão SPX disponível ({latest_spx_date})."
                )
                _log(f"ERROR: {payload['error']}")
                return _finalize(1)
            if manual_asof < latest_spx_date:
                warn_msg = (
                    f"--asof manual ({manual_asof}) é anterior ao último pregão SPX ({latest_spx_date})."
                )
                _log(f"WARN: {warn_msg}")
                warnings.append(warn_msg)

        target_asof = manual_asof or latest_spx_date
        payload["asof"] = target_asof

        # Guarda de feriado/fim de semana (somente quando --asof não é manual e não --force)
        if manual_asof is None and not args.force:
            if last_decision_date is not None and latest_spx_date <= last_decision_date:
                cf, cb, bdr, tg = _read_decision_and_thesis(tmp_db, target_asof)
                payload["ceiling_final"] = cf
                payload["ceiling_b"] = cb
                payload["b_data_ref"] = bdr
                payload["tese_geral"] = tg
                payload["status"] = "NOOP_NO_NEW_SESSION"
                _log(
                    f"NOOP_NO_NEW_SESSION: latest_spx_date={latest_spx_date} <= "
                    f"last_decision_date={last_decision_date}"
                )
                return _finalize(0)

        # Semântica de --force: nunca sobrescreve decisão já existente
        if _has_decision_for_date(tmp_db, target_asof):
            cf, cb, bdr, tg = _read_decision_and_thesis(tmp_db, target_asof)
            payload["ceiling_final"] = cf
            payload["ceiling_b"] = cb
            payload["b_data_ref"] = bdr
            payload["tese_geral"] = tg
            payload["status"] = "NOOP_ALREADY_EVALUATED"
            _log(f"NOOP_ALREADY_EVALUATED: decisão já existe em quant_decision_daily para {target_asof}")
            return _finalize(0)

        # 3.5. Gate de completude de preços para target_asof antes de avançar para MVP2/Quant
        if not args.skip_prices:
            n_ok, n_total, missing_tickers = _check_session_price_completeness(tmp_db, target_asof)
            if missing_tickers:
                missing_sample = ", ".join(missing_tickers[:10])
                if len(missing_tickers) > 10:
                    missing_sample += "..."
                payload["error"] = (
                    f"Sessão incompleta para {target_asof}: {n_ok}/{n_total} tickers com fechamento válido "
                    f"(faltantes: {missing_sample}). Banco preservado."
                )
                _log(
                    f"ERROR: Sessão incompleta para {target_asof}: {n_ok}/{n_total} tickers com fechamento válido; "
                    f"faltantes ({len(missing_tickers)}): {', '.join(missing_tickers)}"
                )
                return _finalize(1)

        # 4. update-mvp2-data
        mvp2_args = ["update-mvp2-data", "--db", str(tmp_db)]
        effective_skip_fred = bool(args.skip_fred)
        if not effective_skip_fred and not (os.environ.get("FRED_API_KEY") or "").strip():
            effective_skip_fred = True
            warn_msg = "FRED_API_KEY ausente no ambiente; executando update-mvp2-data com --skip-fred."
            _log(f"WARN: {warn_msg}")
            warnings.append(warn_msg)
        if effective_skip_fred:
            mvp2_args.append("--skip-fred")
        if args.skip_edgar:
            mvp2_args.append("--skip-edgar")

        st_mvp2, err_mvp2 = _run_cli_step("update-mvp2-data", mvp2_args)
        steps.append(st_mvp2)
        if st_mvp2["exit_code"] != 0:
            payload["error"] = (
                f"Etapa update-mvp2-data falhou (exit {st_mvp2['exit_code']}): {err_mvp2}"
            )
            _log(f"ERROR: {payload['error']}")
            return _finalize(1)

        # 5. evaluate-mvp2 --data-ref <target_asof>
        st_eval, err_eval = _run_cli_step(
            "evaluate-mvp2",
            ["evaluate-mvp2", "--db", str(tmp_db), "--data-ref", target_asof],
        )
        steps.append(st_eval)
        if st_eval["exit_code"] != 0:
            payload["error"] = (
                f"Etapa evaluate-mvp2 falhou (exit {st_eval['exit_code']}): {err_eval}"
            )
            _log(f"ERROR: {payload['error']}")
            return _finalize(1)

        # 6. quant run-daily --asof <target_asof> --skip-verify
        st_quant, err_quant = _run_cli_step(
            "quant-run-daily",
            ["quant", "run-daily", "--db", str(tmp_db), "--asof", target_asof, "--skip-verify"],
        )
        steps.append(st_quant)
        if st_quant["exit_code"] != 0:
            payload["error"] = (
                f"Etapa quant-run-daily falhou (exit {st_quant['exit_code']}): {err_quant}"
            )
            _log(f"ERROR: {payload['error']}")
            return _finalize(1)

        # 7. PRAGMA integrity_check em <db>.tmp e leitura do resumo
        ok_after, detail_after = _check_integrity(tmp_db)
        if not ok_after:
            payload["error"] = f"PRAGMA integrity_check falhou em <db>.tmp: {detail_after}"
            _log(f"ERROR: {payload['error']}")
            return _finalize(1)

        cf, cb, bdr, tg = _read_decision_and_thesis(tmp_db, target_asof)
        payload["ceiling_final"] = cf
        payload["ceiling_b"] = cb
        payload["b_data_ref"] = bdr
        payload["tese_geral"] = tg

        # 8. Promover <db>.tmp via os.replace() (somente se não --dry-run)
        if args.dry_run:
            warn_msg = "Modo --dry-run ativo: alterações em <db>.tmp descartadas; banco original preservado."
            _log(f"WARN: {warn_msg}")
            warnings.append(warn_msg)
            payload["status"] = "OK"
            return _finalize(0)

        _checkpoint_and_strip_sidecars(tmp_db)
        os.replace(tmp_db, db_path)
        payload["status"] = "OK"
        _log(f"OK: banco promovido atomicamente para {db_path} (asof={target_asof})")
        return _finalize(0)

    except Exception as exc:
        payload["error"] = f"Erro inesperado no orquestrador: {type(exc).__name__}: {exc}"
        _log(f"ERROR: {payload['error']}")
        return _finalize(1)
    finally:
        _cleanup_tmp(tmp_db)


def main(argv: Sequence[str] | None = None) -> None:
    exit_code, payload = run_oos_daily(argv)
    print(json.dumps(payload, ensure_ascii=False))
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
