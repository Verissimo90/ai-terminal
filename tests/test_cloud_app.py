"""Testes unitários do entrypoint cloud_app.py (sem rede real e sem tocar no DB vivo)."""

from __future__ import annotations

import gzip
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest
import requests

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import cloud_app  # noqa: E402


class _FakeResponse:
    def __init__(
        self,
        *,
        body: bytes = b"",
        json_payload: dict[str, Any] | None = None,
        status_code: int = 200,
        raise_error: Exception | None = None,
    ) -> None:
        self._body = body
        self._json_payload = json_payload
        self.status_code = status_code
        self._raise_error = raise_error
        self.closed = False

    def raise_for_status(self) -> None:
        if self._raise_error is not None:
            raise self._raise_error
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self) -> dict[str, Any]:
        assert self._json_payload is not None
        return self._json_payload

    def iter_content(self, chunk_size: int = 65536):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i : i + chunk_size]

    def close(self) -> None:
        self.closed = True


def _build_sqlite_gz(
    work_dir: Path,
    *,
    with_quant_table: bool = True,
    asof_dates: list[str] | None = None,
) -> bytes:
    db_file = work_dir / "fixture.db"
    conn = sqlite3.connect(str(db_file))
    try:
        if with_quant_table:
            conn.execute("CREATE TABLE quant_decision_daily (asof_date TEXT NOT NULL)")
            for dt in asof_dates or []:
                conn.execute(
                    "INSERT INTO quant_decision_daily (asof_date) VALUES (?)", (dt,)
                )
        else:
            conn.execute("CREATE TABLE unrelated_table (id INTEGER PRIMARY KEY)")
            conn.execute("INSERT INTO unrelated_table (id) VALUES (1)")
        conn.commit()
    finally:
        conn.close()

    raw_bytes = db_file.read_bytes()
    db_file.unlink()
    return gzip.compress(raw_bytes)


def test_fetch_and_prepare_db_public_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture_dir = tmp_path / "fixture"
    fixture_dir.mkdir()
    out_dir = tmp_path / "out"
    gz_payload = _build_sqlite_gz(
        fixture_dir,
        with_quant_table=True,
        asof_dates=["2026-12-18", "2026-12-19"],
    )

    calls: list[tuple[str, dict[str, str]]] = []

    def fake_get(url: str, **kwargs: Any) -> _FakeResponse:
        calls.append((url, dict(kwargs.get("headers") or {})))
        return _FakeResponse(body=gz_payload)

    monkeypatch.setattr(cloud_app.requests, "get", fake_get)

    info = cloud_app.fetch_and_prepare_db(
        repo="Verissimo90/ai-terminal",
        release_tag="db-latest",
        token=None,
        target_dir=out_dir,
    )

    assert len(calls) == 1
    assert (
        calls[0][0]
        == "https://github.com/Verissimo90/ai-terminal/releases/download/db-latest/ai_terminal.db.gz"
    )
    assert "Authorization" not in calls[0][1]

    assert info.db_path == out_dir / "ai_terminal_cloud.db"
    assert info.db_path.exists()
    assert info.latest_asof == "2026-12-19"
    assert info.row_count == 2
    assert info.downloaded_at_utc.endswith("UTC")

    conn = sqlite3.connect(str(info.db_path))
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert conn.execute(
            "SELECT MAX(asof_date) FROM quant_decision_daily"
        ).fetchone() == ("2026-12-19",)
    finally:
        conn.close()

    assert list(out_dir.glob("*.tmp")) == []


def test_fetch_and_prepare_db_private_token_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture_dir = tmp_path / "fixture"
    fixture_dir.mkdir()
    out_dir = tmp_path / "out"
    gz_payload = _build_sqlite_gz(
        fixture_dir,
        with_quant_table=True,
        asof_dates=["2026-12-17", "2026-12-19"],
    )

    asset_api_url = (
        "https://api.github.com/repos/Verissimo90/ai-terminal/releases/assets/4242"
    )
    calls: list[tuple[str, dict[str, str]]] = []

    def fake_get(url: str, **kwargs: Any) -> _FakeResponse:
        headers = dict(kwargs.get("headers") or {})
        calls.append((url, headers))
        if url.endswith("/releases/tags/db-latest"):
            return _FakeResponse(
                json_payload={
                    "tag_name": "db-latest",
                    "assets": [
                        {"name": "SHA256SUMS.txt", "url": "https://api.github.com/other"},
                        {"name": "ai_terminal.db.gz", "url": asset_api_url},
                    ],
                }
            )
        if url == asset_api_url:
            return _FakeResponse(body=gz_payload)
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(cloud_app.requests, "get", fake_get)

    info = cloud_app.fetch_and_prepare_db(
        repo="Verissimo90/ai-terminal",
        release_tag="db-latest",
        token="ghp_fake_token_abc123",
        target_dir=out_dir,
    )

    assert len(calls) == 2
    assert (
        calls[0][0]
        == "https://api.github.com/repos/Verissimo90/ai-terminal/releases/tags/db-latest"
    )
    assert calls[0][1]["Authorization"] == "Bearer ghp_fake_token_abc123"
    assert calls[0][1]["Accept"] == "application/vnd.github+json"

    assert calls[1][0] == asset_api_url
    assert calls[1][1]["Authorization"] == "Bearer ghp_fake_token_abc123"
    assert calls[1][1]["Accept"] == "application/octet-stream"

    assert info.db_path == out_dir / "ai_terminal_cloud.db"
    assert info.db_path.exists()
    assert info.latest_asof == "2026-12-19"
    assert info.row_count == 2
    assert list(out_dir.glob("*.tmp")) == []


def test_fetch_and_prepare_db_corrupt_gzip_cleans_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = tmp_path / "out"

    def fake_get(url: str, **kwargs: Any) -> _FakeResponse:
        return _FakeResponse(body=b"corrupted-not-gzip-bytes")

    monkeypatch.setattr(cloud_app.requests, "get", fake_get)

    with pytest.raises(cloud_app.CloudDBError, match="gzip"):
        cloud_app.fetch_and_prepare_db(target_dir=out_dir)

    assert not (out_dir / "ai_terminal_cloud.db").exists()
    assert list(out_dir.glob("*")) == []


def test_fetch_and_prepare_db_missing_quant_table_cleans_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture_dir = tmp_path / "fixture"
    fixture_dir.mkdir()
    out_dir = tmp_path / "out"
    gz_payload = _build_sqlite_gz(fixture_dir, with_quant_table=False)

    def fake_get(url: str, **kwargs: Any) -> _FakeResponse:
        return _FakeResponse(body=gz_payload)

    monkeypatch.setattr(cloud_app.requests, "get", fake_get)

    with pytest.raises(cloud_app.CloudDBError, match="quant_decision_daily"):
        cloud_app.fetch_and_prepare_db(target_dir=out_dir)

    assert not (out_dir / "ai_terminal_cloud.db").exists()
    assert list(out_dir.glob("*")) == []


def test_fetch_and_prepare_db_empty_quant_table_preserves_previous_and_cleans_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture_dir = tmp_path / "fixture"
    fixture_dir.mkdir()
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    existing_db = out_dir / "ai_terminal_cloud.db"
    existing_db.write_bytes(b"previous-good-snapshot")

    gz_payload = _build_sqlite_gz(fixture_dir, with_quant_table=True, asof_dates=[])

    def fake_get(url: str, **kwargs: Any) -> _FakeResponse:
        return _FakeResponse(body=gz_payload)

    monkeypatch.setattr(cloud_app.requests, "get", fake_get)

    with pytest.raises(cloud_app.CloudDBError, match="sem registros"):
        cloud_app.fetch_and_prepare_db(target_dir=out_dir)

    assert existing_db.read_bytes() == b"previous-good-snapshot"
    assert list(out_dir.glob("*.tmp")) == []


def test_fetch_and_prepare_db_http_error_does_not_leak_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = tmp_path / "out"
    secret_token = "ghp_super_secret_token_987654"

    def fake_get(url: str, **kwargs: Any) -> _FakeResponse:
        raise requests.ConnectionError(
            f"failed with Authorization: Bearer {secret_token}"
        )

    monkeypatch.setattr(cloud_app.requests, "get", fake_get)

    with pytest.raises(cloud_app.CloudDBError) as exc_info:
        cloud_app.fetch_and_prepare_db(token=secret_token, target_dir=out_dir)

    assert secret_token not in str(exc_info.value)
    assert list(out_dir.glob("*")) == []
