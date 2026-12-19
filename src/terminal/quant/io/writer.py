"""Escritor SQLite isolado com sqlite3.set_authorizer e idempotência por row_sha256.

Garantias:
- Apenas tabelas do conjunto fechado ``QUANT_TABLES`` podem receber ``INSERT``.
- ``UPDATE`` só é permitido em ``quant_viz_payload`` (único cache regenerável).
- ``DELETE``, ``DROP``, ``ALTER`` e qualquer escrita fora de ``QUANT_TABLES`` são bloqueados
  pelo authorizer e convertidos em ``QuantAuthorizerError`` (exit code ``9``).
- Escrita idempotente via ``INSERT ... ON CONFLICT DO NOTHING`` com validação de ``row_sha256``:
  divergência de hash em chave existente levanta ``QuantNondeterminismError`` (exit code ``8``).
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from terminal.quant.contracts import (
    CALC_VERSION,
    MAX_VIZ_PAYLOAD_BYTES,
    QUANT_MUTABLE_TABLES,
    QUANT_TABLES,
    QUANT_VIEWS,
    VIZ_IDS,
    QuantAuthorizerError,
    QuantDbSchemaError,
    QuantNondeterminismError,
    utc_now_iso,
)

_SAFE_PRAGMAS: frozenset[str] = frozenset(
    {
        "foreign_keys",
        "busy_timeout",
        "table_info",
        "index_list",
        "index_info",
        "page_count",
        "page_size",
        "freelist_count",
        "query_only",
        "database_list",
        "journal_mode",
    }
)


class QuantWriteAuthorizer:
    """Callback para ``sqlite3.Connection.set_authorizer`` restrito a ``QUANT_TABLES``."""

    def __init__(self, *, allow_ddl_quant: bool = False) -> None:
        self.allow_ddl_quant = allow_ddl_quant
        self.denied_ops: list[tuple[int, str | None, str | None]] = []

    def __call__(
        self,
        action: int,
        arg1: str | None,
        arg2: str | None,
        dbname: str | None,
        source: str | None,
    ) -> int:
        if action in (
            sqlite3.SQLITE_SELECT,
            sqlite3.SQLITE_READ,
            sqlite3.SQLITE_FUNCTION,
            sqlite3.SQLITE_TRANSACTION,
            sqlite3.SQLITE_SAVEPOINT,
        ):
            return sqlite3.SQLITE_OK

        if action == sqlite3.SQLITE_PRAGMA:
            if arg1 is not None and arg1.lower() in _SAFE_PRAGMAS:
                return sqlite3.SQLITE_OK
            self.denied_ops.append((action, arg1, arg2))
            return sqlite3.SQLITE_DENY

        if action == sqlite3.SQLITE_INSERT:
            if arg1 in QUANT_TABLES:
                return sqlite3.SQLITE_OK
            self.denied_ops.append((action, arg1, arg2))
            return sqlite3.SQLITE_DENY

        if action == sqlite3.SQLITE_UPDATE:
            if arg1 in QUANT_MUTABLE_TABLES:
                return sqlite3.SQLITE_OK
            self.denied_ops.append((action, arg1, arg2))
            return sqlite3.SQLITE_DENY

        if self.allow_ddl_quant:
            if action == sqlite3.SQLITE_CREATE_TABLE and arg1 in QUANT_TABLES:
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_CREATE_VIEW and arg1 in QUANT_VIEWS:
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_CREATE_INDEX and arg2 in QUANT_TABLES:
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_CREATE_TRIGGER and arg2 in QUANT_TABLES:
                return sqlite3.SQLITE_OK

        self.denied_ops.append((action, arg1, arg2))
        return sqlite3.SQLITE_DENY


class QuantWriter:
    """Conexão de escrita controlada pelo authorizer restrito a ``QUANT_TABLES``."""

    def __init__(self, conn: sqlite3.Connection, authorizer: QuantWriteAuthorizer) -> None:
        self.conn = conn
        self.authorizer = authorizer

    @classmethod
    def open(cls, db_path: Path | str, *, verify_schema: bool = True) -> QuantWriter:
        """Abre conexão SQLite com authorizer ativo e verifica presença da migração 004."""
        path_str = str(db_path)
        if path_str != ":memory:" and not path_str.startswith("file::memory:"):
            p = Path(db_path)
            if not p.exists():
                raise QuantDbSchemaError(f"Banco SQLite não encontrado: {p}")
        try:
            conn = sqlite3.connect(path_str)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA busy_timeout = 5000;")
        except sqlite3.OperationalError as exc:
            raise QuantDbSchemaError(f"Erro ao abrir banco SQLite ({db_path}): {exc}") from exc

        authorizer = QuantWriteAuthorizer(allow_ddl_quant=False)
        conn.set_authorizer(authorizer)
        writer = cls(conn, authorizer)
        if verify_schema:
            writer.verify_quant_schema()
        return writer

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> QuantWriter:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def verify_quant_schema(self) -> None:
        """Valida que as 20 tabelas quant e a view v_quant_ks_state existem no banco."""
        objs = self.conn.execute("SELECT type, name FROM sqlite_master WHERE type IN ('table','view')").fetchall()
        existing_tables = {str(r["name"]) for r in objs if r["type"] == "table"}
        existing_views = {str(r["name"]) for r in objs if r["type"] == "view"}
        missing_tables = sorted(QUANT_TABLES - existing_tables)
        missing_views = sorted(QUANT_VIEWS - existing_views)
        if missing_tables or missing_views:
            raise QuantDbSchemaError(
                f"Schema 004_quant_layer.sql incompleto ou ausente. "
                f"Tabelas faltantes: {missing_tables}; views faltantes: {missing_views}."
            )

    def execute_guarded(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        """Executa SQL sob o authorizer, convertendo violação em ``QuantAuthorizerError`` (exit 9)."""
        before_denied = len(self.authorizer.denied_ops)
        try:
            return self.conn.execute(sql, params)
        except sqlite3.DatabaseError as exc:
            if len(self.authorizer.denied_ops) > before_denied or "not authorized" in str(exc).lower():
                op = self.authorizer.denied_ops[-1] if self.authorizer.denied_ops else None
                raise QuantAuthorizerError(
                    f"Violação do authorizer SQLite: escrita fora de QUANT_TABLES bloqueada ({op}): {exc}"
                ) from exc
            if isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc).lower():
                raise QuantDbSchemaError(f"Banco SQLite travado: {exc}") from exc
            raise

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        if self.conn.in_transaction:
            yield self.conn
            return
        try:
            self.execute_guarded("BEGIN")
            yield self.conn
            self.conn.commit()
        except Exception:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise

    def insert_rows_idempotent(
        self,
        table: str,
        rows: Sequence[Mapping[str, Any]],
        pk_cols: Sequence[str],
        *,
        dry_run: bool = False,
        check_sha256: bool = True,
    ) -> tuple[int, int]:
        """Insere linhas com ``ON CONFLICT DO NOTHING`` e verifica divergência de ``row_sha256``.

        Retorna ``(rows_written, rows_skipped_idempotent)``.
        Levanta ``QuantAuthorizerError`` (exit 9) se ``table`` não estiver em ``QUANT_TABLES``.
        Levanta ``QuantNondeterminismError`` (exit 8) se a chave já existir com ``row_sha256`` distinto.
        """
        if table not in QUANT_TABLES:
            # Dispara propositalmente pelo authorizer ou falha imediata com exit 9
            raise QuantAuthorizerError(
                f"Tabela '{table}' não pertence ao conjunto permitido QUANT_TABLES."
            )
        if not rows:
            return 0, 0

        columns = list(rows[0].keys())
        has_sha = check_sha256 and ("row_sha256" in columns)
        pk_clause = ", ".join(pk_cols)
        col_list = ", ".join(columns)
        placeholders = ", ".join("?" for _ in columns)
        insert_sql = (
            f"INSERT INTO {table} ({col_list}) VALUES ({placeholders}) "
            f"ON CONFLICT({pk_clause}) DO NOTHING"
        )
        where_pk = " AND ".join(f"{c} = ?" for c in pk_cols)
        select_sha_sql = f"SELECT row_sha256 FROM {table} WHERE {where_pk}"
        select_exists_sql = f"SELECT 1 FROM {table} WHERE {where_pk}"

        written = 0
        skipped = 0

        if dry_run:
            for row in rows:
                pk_vals = [row[c] for c in pk_cols]
                if has_sha:
                    existing = self.execute_guarded(select_sha_sql, pk_vals).fetchone()
                    if existing is None:
                        written += 1
                    elif str(existing["row_sha256"]) != str(row["row_sha256"]):
                        raise QuantNondeterminismError(
                            f"Conflito de row_sha256 em {table} para chave {dict(zip(pk_cols, pk_vals))}: "
                            f"existente={existing['row_sha256']}, novo={row['row_sha256']}."
                        )
                    else:
                        skipped += 1
                else:
                    existing = self.execute_guarded(select_exists_sql, pk_vals).fetchone()
                    if existing is None:
                        written += 1
                    else:
                        skipped += 1
            return 0, skipped

        with self.transaction():
            for row in rows:
                vals = [row[c] for c in columns]
                cur = self.execute_guarded(insert_sql, vals)
                if cur.rowcount > 0:
                    written += 1
                else:
                    if has_sha:
                        pk_vals = [row[c] for c in pk_cols]
                        existing = self.execute_guarded(select_sha_sql, pk_vals).fetchone()
                        if existing is not None and str(existing["row_sha256"]) != str(row["row_sha256"]):
                            raise QuantNondeterminismError(
                                f"Conflito de row_sha256 em {table} para chave {dict(zip(pk_cols, pk_vals))}: "
                                f"existente={existing['row_sha256']}, novo={row['row_sha256']}."
                            )
                    skipped += 1

        return written, skipped

    def upsert_viz_payloads(
        self,
        rows: Sequence[Mapping[str, Any]],
        *,
        dry_run: bool = False,
    ) -> tuple[int, int]:
        """Executa ``UPSERT`` exclusivo em ``quant_viz_payload`` (única tabela isenta de append-only).

        Valida ``viz_id`` e ``size_bytes <= 262144``. Se ``(asof_date, regime_version, source_sha256)``
        já coincidir exatamente com o cache persistido, contabiliza como idempotente sem reescrever.
        """
        if not rows:
            return 0, 0

        upsert_sql = """
            INSERT INTO quant_viz_payload (
                viz_id, asof_date, regime_version, payload_json,
                size_bytes, source_sha256, computed_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(viz_id) DO UPDATE SET
                asof_date = excluded.asof_date,
                regime_version = excluded.regime_version,
                payload_json = excluded.payload_json,
                size_bytes = excluded.size_bytes,
                source_sha256 = excluded.source_sha256,
                computed_at_utc = excluded.computed_at_utc
        """
        select_sql = """
            SELECT asof_date, regime_version, source_sha256
            FROM quant_viz_payload
            WHERE viz_id = ?
        """

        written = 0
        skipped = 0

        for row in rows:
            viz_id = str(row["viz_id"])
            if viz_id not in VIZ_IDS:
                raise QuantDbSchemaError(f"viz_id inválido para quant_viz_payload: {viz_id!r}")
            size_b = int(row["size_bytes"])
            if size_b < 2 or size_b > MAX_VIZ_PAYLOAD_BYTES:
                raise QuantDbSchemaError(
                    f"Payload {viz_id} excede limite contratual ({size_b} > {MAX_VIZ_PAYLOAD_BYTES} bytes)."
                )

        if dry_run:
            for row in rows:
                existing = self.execute_guarded(select_sql, [str(row["viz_id"])]).fetchone()
                if (
                    existing is not None
                    and str(existing["asof_date"]) == str(row["asof_date"])
                    and str(existing["regime_version"]) == str(row["regime_version"])
                    and str(existing["source_sha256"]) == str(row["source_sha256"])
                ):
                    skipped += 1
            return 0, skipped

        with self.transaction():
            for row in rows:
                viz_id = str(row["viz_id"])
                existing = self.execute_guarded(select_sql, [viz_id]).fetchone()
                if (
                    existing is not None
                    and str(existing["asof_date"]) == str(row["asof_date"])
                    and str(existing["regime_version"]) == str(row["regime_version"])
                    and str(existing["source_sha256"]) == str(row["source_sha256"])
                ):
                    skipped += 1
                    continue
                self.execute_guarded(
                    upsert_sql,
                    [
                        viz_id,
                        str(row["asof_date"]),
                        str(row["regime_version"]),
                        str(row["payload_json"]),
                        int(row["size_bytes"]),
                        str(row["source_sha256"]),
                        str(row["computed_at_utc"]),
                    ],
                )
                written += 1

        return written, skipped

    def log_run(
        self,
        *,
        run_id: str,
        command: str,
        asof_date: str | None,
        exit_code: int,
        status: str,
        started_at_utc: str,
        finished_at_utc: str | None = None,
        rows_written: Mapping[str, int] | None = None,
        warnings: Sequence[Mapping[str, Any]] | None = None,
        git_commit: str | None = None,
    ) -> None:
        """Registra execução em ``quant_run_log`` (append-only)."""
        row = {
            "run_id": run_id,
            "command": command,
            "asof_date": asof_date,
            "exit_code": int(exit_code),
            "status": status,
            "calc_version": CALC_VERSION,
            "git_commit": git_commit,
            "started_at_utc": started_at_utc,
            "finished_at_utc": finished_at_utc or utc_now_iso(),
            "rows_written_json": json.dumps(dict(rows_written or {}), sort_keys=True, ensure_ascii=False),
            "warnings_json": json.dumps([dict(w) for w in (warnings or [])], sort_keys=True, ensure_ascii=False),
        }
        self.insert_rows_idempotent(
            "quant_run_log",
            [row],
            pk_cols=["run_id"],
            dry_run=False,
            check_sha256=False,
        )
