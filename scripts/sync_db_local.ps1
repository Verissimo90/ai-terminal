<#
.SYNOPSIS
    Sincroniza o banco SQLite local (data/ai_terminal.db) a partir da GitHub Release 'db-latest'.
.DESCRIPTION
    1. Valida autenticação no GitHub CLI (`gh auth status`).
    2. Baixa `ai_terminal.db.gz` da release `db-latest` para diretório temporário em `$env:TEMP`.
    3. Descompacta para arquivo `.tmp` e valida `PRAGMA integrity_check == ok` e
       `SELECT COUNT(*) FROM quant_decision_daily > 0`.
    4. Faz backup do `data/ai_terminal.db` local em `$env:USERPROFILE\ai_terminal_local_bak_<timestamp>.db.bak`.
    5. Promove o `.tmp` para `data/ai_terminal.db` e imprime `MAX(asof_date)`, `ceiling_final` e `b_data_ref`.
#>

[CmdletBinding()]
param(
    [string]$Tag = "db-latest",
    [string]$DbPath = "data\ai_terminal.db"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$TargetDb = if ([System.IO.Path]::IsPathRooted($DbPath)) { $DbPath } else { Join-Path $RepoRoot $DbPath }
$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$PythonExe = if (Test-Path $VenvPython) { $VenvPython } else { "python" }

# 1. Validar autenticacao no gh CLI
Write-Host "[sync_db_local] Verificando autenticacao do GitHub CLI (gh auth status)..."
& gh auth status 2>&1 | Out-Null
if ($LASTEXITCODE -ne 0) {
    Write-Error "Falha em 'gh auth status'. Execute 'gh auth login' antes de sincronizar o banco."
    exit 1
}

$TempDir = Join-Path $env:TEMP ("ai_terminal_sync_" + [System.Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $TempDir -Force | Out-Null

try {
    $GzPath = Join-Path $TempDir "ai_terminal.db.gz"
    $TmpDbPath = Join-Path $TempDir "ai_terminal.db.tmp"

    # 2. Baixar asset da release db-latest
    Write-Host "[sync_db_local] Baixando ai_terminal.db.gz da release '$Tag'..."
    & gh release download $Tag -p "ai_terminal.db.gz" --dir $TempDir
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $GzPath)) {
        throw "Falha ao baixar 'ai_terminal.db.gz' da release '$Tag'."
    }

    # Descompactar com .NET GZipStream (sem depender de gzip.exe no Windows)
    Write-Host "[sync_db_local] Descompactando para arquivo temporario..."
    $inStream = [System.IO.File]::OpenRead($GzPath)
    try {
        $gzStream = New-Object System.IO.Compression.GZipStream($inStream, [System.IO.Compression.CompressionMode]::Decompress)
        try {
            $outStream = [System.IO.File]::Create($TmpDbPath)
            try {
                $gzStream.CopyTo($outStream)
            } finally {
                $outStream.Dispose()
            }
        } finally {
            $gzStream.Dispose()
        }
    } finally {
        $inStream.Dispose()
    }

    if (-not (Test-Path $TmpDbPath) -or (Get-Item $TmpDbPath).Length -le 0) {
        throw "Arquivo descompactado vazio ou ausente: $TmpDbPath"
    }

    # Validar PRAGMA integrity_check == ok E COUNT(*) FROM quant_decision_daily > 0
    Write-Host "[sync_db_local] Validando integridade SQLite e quant_decision_daily..."
    $ValidateScript = @'
import json, sqlite3, sys
from pathlib import Path

db = Path(sys.argv[1]).resolve()
conn = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)
try:
    integrity = [str(r[0]) for r in conn.execute("PRAGMA integrity_check").fetchall()]
    if integrity != ["ok"]:
        print(f"PRAGMA integrity_check falhou: {integrity}", file=sys.stderr)
        sys.exit(2)
    count = int(conn.execute("SELECT COUNT(*) FROM quant_decision_daily").fetchone()[0])
    if count <= 0:
        print("Tabela quant_decision_daily vazia (COUNT=0); abortando para nao sobrescrever banco local.", file=sys.stderr)
        sys.exit(3)
    row = conn.execute(
        "SELECT asof_date, ceiling_final, b_data_ref FROM quant_decision_daily ORDER BY asof_date DESC LIMIT 1"
    ).fetchone()
    print(json.dumps({
        "count": count,
        "max_asof_date": row[0],
        "ceiling_final": row[1],
        "b_data_ref": row[2],
    }))
finally:
    conn.close()
'@
    $ValidationJson = $ValidateScript | & $PythonExe - $TmpDbPath
    if ($LASTEXITCODE -ne 0) {
        throw "Validacao do banco baixado falhou (exit $LASTEXITCODE). Banco local NAO foi alterado."
    }
    $Summary = $ValidationJson | ConvertFrom-Json

    # 3. Backup do banco local e promocao atomica
    $TargetDir = Split-Path -Parent $TargetDb
    if (-not (Test-Path $TargetDir)) {
        New-Item -ItemType Directory -Path $TargetDir -Force | Out-Null
    }

    if (Test-Path $TargetDb) {
        $Timestamp = Get-Date -Format "yyyyMMdd_HHmmss"
        $BackupPath = Join-Path $env:USERPROFILE "ai_terminal_local_bak_$Timestamp.db.bak"
        Copy-Item -Path $TargetDb -Destination $BackupPath -Force
        Write-Host "[sync_db_local] Backup local salvo em: $BackupPath"
    }

    $LocalStage = "$TargetDb.sync.tmp"
    Copy-Item -Path $TmpDbPath -Destination $LocalStage -Force
    Move-Item -Path $LocalStage -Destination $TargetDb -Force

    Write-Host "[sync_db_local] Sincronizacao concluida com sucesso!"
    Write-Host ("  MAX(asof_date) : {0}" -f $Summary.max_asof_date)
    Write-Host ("  ceiling_final  : {0}" -f $Summary.ceiling_final)
    Write-Host ("  b_data_ref     : {0}" -f $Summary.b_data_ref)
    Write-Host ("  decisoes total : {0}" -f $Summary.count)
} finally {
    if (Test-Path $TempDir) {
        Remove-Item -Path $TempDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
