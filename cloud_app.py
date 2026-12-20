"""Entrypoint para execução online no Streamlit Community Cloud.

Baixa atomicamente o snapshot SQLite mais recente (``ai_terminal.db.gz``) da
GitHub Release configurada (padrão: ``db-latest`` de ``Verissimo90/ai-terminal``),
valida a integridade do banco em diretório temporário, configura
``TERMINAL_DB_PATH`` e delega a renderização ao dashboard principal em
``app/streamlit_app.py``.
"""

from __future__ import annotations

import gzip
import os
import re
import runpy
import shutil
import sqlite3
import sys
import tempfile
import uuid
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
import streamlit as st

PROJECT_ROOT = Path(__file__).resolve().parent
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

MAIN_APP_PATH = PROJECT_ROOT / "app" / "streamlit_app.py"

DEFAULT_GITHUB_REPO = "Verissimo90/ai-terminal"
DEFAULT_RELEASE_TAG = "db-latest"
DEFAULT_ASSET_NAME = "ai_terminal.db.gz"
DEFAULT_CLOUD_DB_FILENAME = "ai_terminal_cloud.db"
DEFAULT_TIMEOUT_SECONDS = 60
_CHUNK_SIZE = 65536


class CloudDBError(RuntimeError):
    """Erro controlado durante download, descompressão ou validação do SQLite."""


@dataclass(frozen=True)
class CloudDBInfo:
    """Metadados do snapshot SQLite preparado para o Streamlit Cloud."""

    db_path: Path
    latest_asof: str | None
    downloaded_at_utc: str
    repo: str
    release_tag: str
    row_count: int


def read_config_value(key: str, default: str | None = None) -> str | None:
    """Lê configuração de ``st.secrets`` com fallback para ``os.environ``."""
    try:
        secret_val = st.secrets.get(key)
    except Exception:
        secret_val = None

    if secret_val is not None:
        cleaned = str(secret_val).strip()
        if cleaned:
            return cleaned

    env_val = os.environ.get(key)
    if env_val is not None:
        cleaned = env_val.strip()
        if cleaned:
            return cleaned

    return default


def sanitize_error_message(message: str, token: str | None = None) -> str:
    """Remove qualquer ocorrência de token ou credencial Bearer de mensagens de erro."""
    sanitized = str(message)
    if token:
        stripped = token.strip()
        if stripped:
            sanitized = sanitized.replace(stripped, "***")
    sanitized = re.sub(
        r"(?i)(Bearer|token)\s+[A-Za-z0-9._\-]+",
        r"\1 ***",
        sanitized,
    )
    return sanitized


def validate_sqlite_db(db_path: Path) -> tuple[int, str | None]:
    """Valida ``PRAGMA integrity_check == 'ok'`` e ``quant_decision_daily`` não vazia.

    Retorna ``(row_count, latest_asof)``.
    """
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA query_only = ON")

        integrity_rows = conn.execute("PRAGMA integrity_check").fetchall()
        if len(integrity_rows) != 1 or str(integrity_rows[0][0]).strip().lower() != "ok":
            preview = ", ".join(str(r[0]) for r in integrity_rows[:3])
            raise CloudDBError(
                f"Falha na verificação PRAGMA integrity_check: {preview or 'vazio'}."
            )

        row = conn.execute(
            "SELECT COUNT(*), MAX(asof_date) FROM quant_decision_daily"
        ).fetchone()
        row_count = int(row[0]) if row and row[0] is not None else 0
        latest_asof = str(row[1]) if row and row[1] is not None else None
        if row_count <= 0:
            raise CloudDBError(
                "Banco SQLite inválido: tabela 'quant_decision_daily' sem registros."
            )
        return row_count, latest_asof
    except CloudDBError:
        raise
    except sqlite3.DatabaseError as exc:
        raise CloudDBError(
            f"Banco SQLite inválido ou sem tabela 'quant_decision_daily': {exc}"
        ) from exc
    finally:
        if conn is not None:
            conn.close()


def _close_response(resp: Any) -> None:
    close_fn = getattr(resp, "close", None)
    if callable(close_fn):
        close_fn()


def _resolve_private_asset_url(
    repo: str,
    release_tag: str,
    asset_name: str,
    token: str,
    timeout: int,
) -> str:
    release_url = f"https://api.github.com/repos/{repo}/releases/tags/{release_tag}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "ai-terminal-cloud",
    }
    resp = requests.get(release_url, headers=headers, timeout=timeout)
    try:
        resp.raise_for_status()
        payload = resp.json()
    finally:
        _close_response(resp)

    assets = payload.get("assets") if isinstance(payload, dict) else None
    if not isinstance(assets, list):
        raise CloudDBError(
            f"Resposta inesperada da API do GitHub para release '{release_tag}'."
        )

    for asset in assets:
        if isinstance(asset, dict) and asset.get("name") == asset_name:
            asset_url = asset.get("url")
            if isinstance(asset_url, str) and asset_url.strip():
                return asset_url.strip()

    raise CloudDBError(
        f"Asset '{asset_name}' não encontrado na release '{release_tag}' de '{repo}'."
    )


def _download_asset_to_file(
    repo: str,
    release_tag: str,
    asset_name: str,
    dest_path: Path,
    token: str | None,
    timeout: int,
) -> None:
    clean_token = token.strip() if token else ""
    try:
        if clean_token:
            asset_url = _resolve_private_asset_url(
                repo=repo,
                release_tag=release_tag,
                asset_name=asset_name,
                token=clean_token,
                timeout=timeout,
            )
            download_headers = {
                "Authorization": f"Bearer {clean_token}",
                "Accept": "application/octet-stream",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "ai-terminal-cloud",
            }
        else:
            asset_url = (
                f"https://github.com/{repo}/releases/download/{release_tag}/{asset_name}"
            )
            download_headers = {
                "Accept": "application/octet-stream",
                "User-Agent": "ai-terminal-cloud",
            }

        resp = requests.get(
            asset_url,
            headers=download_headers,
            stream=True,
            allow_redirects=True,
            timeout=timeout,
        )
        try:
            resp.raise_for_status()
            with dest_path.open("wb") as out_fh:
                for chunk in resp.iter_content(chunk_size=_CHUNK_SIZE):
                    if chunk:
                        out_fh.write(chunk)
        finally:
            _close_response(resp)
    except CloudDBError:
        raise
    except requests.RequestException as exc:
        raise CloudDBError(
            sanitize_error_message(
                f"Erro HTTP ao baixar '{asset_name}' da release '{release_tag}': {exc}",
                clean_token,
            )
        ) from exc


def fetch_and_prepare_db(
    repo: str = DEFAULT_GITHUB_REPO,
    release_tag: str = DEFAULT_RELEASE_TAG,
    token: str | None = None,
    *,
    asset_name: str = DEFAULT_ASSET_NAME,
    target_dir: Path | None = None,
    target_filename: str = DEFAULT_CLOUD_DB_FILENAME,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> CloudDBInfo:
    """Baixa ``.db.gz``, descompacta em ``.db.tmp``, valida e promove via ``os.replace``."""
    base_dir = Path(target_dir) if target_dir is not None else Path(tempfile.gettempdir())
    base_dir.mkdir(parents=True, exist_ok=True)

    final_db_path = base_dir / target_filename
    unique_id = uuid.uuid4().hex
    gz_tmp_path = base_dir / f".{target_filename}.{unique_id}.gz.tmp"
    db_tmp_path = base_dir / f".{target_filename}.{unique_id}.db.tmp"

    try:
        _download_asset_to_file(
            repo=repo,
            release_tag=release_tag,
            asset_name=asset_name,
            dest_path=gz_tmp_path,
            token=token,
            timeout=timeout,
        )

        try:
            with gzip.open(gz_tmp_path, "rb") as gz_in, db_tmp_path.open("wb") as db_out:
                shutil.copyfileobj(gz_in, db_out, length=_CHUNK_SIZE)
        except (OSError, EOFError, zlib.error) as exc:
            raise CloudDBError(
                f"Falha ao descompactar '{asset_name}' (gzip inválido ou corrompido): {exc}"
            ) from exc

        if not db_tmp_path.exists() or db_tmp_path.stat().st_size == 0:
            raise CloudDBError(
                f"Arquivo SQLite descompactado a partir de '{asset_name}' está vazio."
            )

        row_count, latest_asof = validate_sqlite_db(db_tmp_path)
        os.replace(db_tmp_path, final_db_path)

        downloaded_at_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        return CloudDBInfo(
            db_path=final_db_path,
            latest_asof=latest_asof,
            downloaded_at_utc=downloaded_at_utc,
            repo=repo,
            release_tag=release_tag,
            row_count=row_count,
        )
    finally:
        for tmp_path in (gz_tmp_path, db_tmp_path):
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass


@st.cache_resource(ttl=3600, show_spinner="Carregando snapshot SQLite (db-latest)...")
def get_cached_cloud_db(
    repo: str,
    release_tag: str,
    _token: str | None = None,
) -> CloudDBInfo:
    """Cacheia o download do snapshot SQLite por 1 hora."""
    return fetch_and_prepare_db(
        repo=repo,
        release_tag=release_tag,
        token=_token,
    )


def main() -> None:
    st.set_page_config(
        page_title="AI Terminal — Monitoramento de tese (MVP 2)",
        layout="wide",
    )

    repo = read_config_value("GITHUB_REPO", DEFAULT_GITHUB_REPO) or DEFAULT_GITHUB_REPO
    release_tag = (
        read_config_value("GITHUB_RELEASE_TAG", DEFAULT_RELEASE_TAG) or DEFAULT_RELEASE_TAG
    )
    token = read_config_value("GITHUB_TOKEN", None)

    try:
        db_info = get_cached_cloud_db(
            repo=repo,
            release_tag=release_tag,
            _token=token,
        )
        if not db_info.db_path.exists():
            get_cached_cloud_db.clear()
            db_info = get_cached_cloud_db(
                repo=repo,
                release_tag=release_tag,
                _token=token,
            )
    except Exception as exc:
        safe_detail = sanitize_error_message(str(exc), token)
        st.error(
            f"Não foi possível carregar `{DEFAULT_ASSET_NAME}` da release `{release_tag}` "
            f"em `{repo}`.\n\nDetalhe: {safe_detail}",
            title="Falha ao baixar base de dados",
        )
        st.stop()

    os.environ["TERMINAL_DB_PATH"] = str(db_info.db_path)

    with st.sidebar:
        with st.container(border=True):
            st.caption("AI Terminal · Cloud")
            st.markdown(f"**Último pregão:** `{db_info.latest_asof or 'N/A'}`")
            st.caption(
                f"Release `{db_info.release_tag}` · Baixado em {db_info.downloaded_at_utc}"
            )
            if st.button(
                "Atualizar dados (db-latest)",
                key="cloud_refresh_db_latest",
                icon=":material/refresh:",
                width="stretch",
            ):
                get_cached_cloud_db.clear()
                st.cache_data.clear()
                st.rerun()

    runpy.run_path(str(MAIN_APP_PATH), run_name="__main__")


if __name__ == "__main__":
    main()
