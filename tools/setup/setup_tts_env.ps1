<#
.SYNOPSIS
    Build the default TTS Python environments on Windows:
      1) tts/stream/.venv     lightweight service venv (Python 3.12) for :9881 bridge and :9885 stream gateway
      2) tts/irodori-v5/.venv Irodori v5 backend venv (Python 3.12 + CUDA) for :9889 backend

.DESCRIPTION
    Replaces the legacy v4.1 (tts/irodori/.venv) default setup.
    Steps:
      - uv sync --directory tts/stream --frozen
      - Clone Aratako/Irodori-TTS @ 7b511d3... into tts/irodori-v5 if missing, then:
        uv sync --frozen --extra cu128 --python 3.12 --no-install-package silentcipher (inside tts/irodori-v5)
      The lockfile lists silentcipher for silent audio watermarking; this project does not
      watermark (local/private use only), so the v5 sync always skips that package
      (irodori_tts/watermark.py treats it as optional). The v4.1 fallback branch is muted with
      IRODORI_WATERMARK=0 in config/local.env.

    Preflight:
      - uv must be on PATH;
      - git must be on PATH if tts/irodori-v5 is not yet cloned;
      - nvidia-smi is checked and GPUs are printed;
      - a non-RTX-50 card prints a warning: lockfile + --extra cu128 target the
        reference 50-series deployment, so confirm CUDA wheel compatibility first.

    This script only creates/updates environments. It never starts, restarts, or
    stops any service, and does not download model weights or touch v4.1.

.PARAMETER V5Dir
    Default: $env:ALBION_IRODORI_V5 if set, else <repo>/tts/irodori-v5.

.PARAMETER StreamDir
    Default: <repo>/tts/stream.

.PARAMETER Extra
    uv extra for Irodori v5. Default: cu128.

.PARAMETER V5Python
    Python version for v5. Default: .python-version in V5Dir (3.12), else 3.12.

.PARAMETER V5Repo
    Upstream Irodori-TTS git URL when V5Dir needs cloning.

.PARAMETER V5Commit
    Pinned upstream commit for Irodori v5.

.PARAMETER SkipStream
    Skip building tts/stream/.venv.

.PARAMETER SkipV5
    Skip cloning/building tts/irodori-v5/.venv.

.PARAMETER DryRun
    Print the planned commands without running them.

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File tools/setup/setup_tts_env.ps1 -DryRun

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File tools/setup/setup_tts_env.ps1
#>
[CmdletBinding()]
param(
    [string]$V5Dir,
    [string]$StreamDir,
    [string]$Extra = 'cu128',
    [string]$V5Python,
    [string]$V5Repo = 'https://github.com/Aratako/Irodori-TTS.git',
    [string]$V5Commit = '7b511d3b3dda66a0e66b50e7c20a8e6b4229c8a1',
    [switch]$SkipStream,
    [switch]$SkipV5,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
trap {
    Write-Host ('ERROR: ' + $_.Exception.Message) -ForegroundColor Red
    exit 1
}

$RepoRoot = Split-Path -Parent (Split-Path -Parent (Split-Path -Parent $PSCommandPath))
if (-not $StreamDir) { $StreamDir = Join-Path $RepoRoot 'tts\stream' }
if (-not $V5Dir) {
    $envV5 = [string]$env:ALBION_IRODORI_V5
    $V5Dir = if ($envV5.Trim()) { $envV5.Trim() } else { Join-Path $RepoRoot 'tts\irodori-v5' }
}

if ($SkipStream -and $SkipV5) {
    throw 'Both -SkipStream and -SkipV5 were specified; nothing to do.'
}

$uv = (Get-Command uv -ErrorAction SilentlyContinue).Source
if (-not $uv) {
    throw 'uv not found on PATH. Install it first (docs/REBUILD.md, e.g. "pip install uv" or winget), then rerun.'
}
Write-Host ('uv: ' + (& $uv --version))

if (-not $SkipStream) {
    if (-not (Test-Path -LiteralPath (Join-Path $StreamDir 'pyproject.toml'))) {
        throw ('stream pyproject.toml missing: ' + $StreamDir)
    }
    if (-not (Test-Path -LiteralPath (Join-Path $StreamDir 'uv.lock'))) {
        throw ('stream uv.lock missing; do not sync without lockfile: ' + $StreamDir)
    }
}

$needsV5Clone = $false
if (-not $SkipV5) {
    $hasPyproject = Test-Path -LiteralPath (Join-Path $V5Dir 'pyproject.toml')
    $hasLock = Test-Path -LiteralPath (Join-Path $V5Dir 'uv.lock')
    if (-not $hasPyproject -or -not $hasLock) {
        if ((Test-Path -LiteralPath $V5Dir) -and (Get-ChildItem -LiteralPath $V5Dir -Force -ErrorAction SilentlyContinue | Select-Object -First 1)) {
            if (-not (Test-Path -LiteralPath (Join-Path $V5Dir '.git'))) {
                throw ('V5Dir exists and is not empty, yet pyproject.toml/uv.lock/git are missing: ' + $V5Dir)
            }
        }
        $needsV5Clone = $true
        $git = (Get-Command git -ErrorAction SilentlyContinue).Source
        if (-not $git -and -not $DryRun) {
            throw 'git not found on PATH (needed to clone Aratako/Irodori-TTS into tts/irodori-v5).'
        }
    }

    if (-not $V5Python) {
        $versionFile = Join-Path $V5Dir '.python-version'
        if (Test-Path -LiteralPath $versionFile) {
            $V5Python = (Get-Content -LiteralPath $versionFile -TotalCount 1).Trim()
        }
        if (-not $V5Python) { $V5Python = '3.12' }
    }

    $smi = Get-Command nvidia-smi -ErrorAction SilentlyContinue
    if (-not $smi) {
        Write-Warning 'nvidia-smi not found. The Irodori v5 backend needs an NVIDIA GPU with a CUDA 12.8 capable driver; install the driver before serving TTS.'
    } else {
        $gpuRows = @(& $smi.Source --query-gpu=name,driver_version --format=csv,noheader)
        if ($LASTEXITCODE -ne 0 -or -not $gpuRows) {
            Write-Warning 'nvidia-smi did not report a GPU. The environment can still be built, but CUDA will not be usable.'
        } else {
            Write-Host 'GPU:'
            foreach ($row in $gpuRows) { Write-Host ('  ' + $row) }
            $series50 = @($gpuRows | Where-Object { $_ -match '(?i)RTX\s*50\d0' })
            if (-not $series50.Count) {
                Write-Warning 'No RTX 50-series GPU detected. uv.lock + --extra cu128 target the reference 50-series cards; on other cards confirm the wheel CUDA build matches your driver before syncing.'
            } else {
                Write-Host 'RTX 50-series detected: cu128 matches the reference deployment.'
            }
        }
    }
}

$streamSyncArgs = @('sync', '--directory', $StreamDir, '--frozen')
$v5SyncArgs = @('sync', '--frozen', '--extra', $Extra, '--python', $V5Python, '--no-install-package', 'silentcipher')
$streamPython = Join-Path $StreamDir '.venv\Scripts\python.exe'
$v5PythonExe = Join-Path $V5Dir '.venv\Scripts\python.exe'

Write-Host ''
if (-not $SkipStream) { Write-Host ('stream  : ' + $StreamDir + ' (Python 3.12 lightweight service venv)') }
if (-not $SkipV5) { Write-Host ('v5      : ' + $V5Dir + ' (python ' + $V5Python + ', extra: ' + $Extra + ', commit: ' + $V5Commit + ')') }

if ($DryRun) {
    Write-Host ''
    if (-not $SkipStream) {
        Write-Host ('DRY-RUN: "' + $uv + '" ' + ($streamSyncArgs -join ' '))
    }
    if (-not $SkipV5) {
        if ($needsV5Clone) {
            $gitCmd = if ($git) { $git } else { 'git' }
            if (-not (Test-Path -LiteralPath (Join-Path $V5Dir '.git'))) {
                Write-Host ('DRY-RUN: "' + $gitCmd + '" clone ' + $V5Repo + ' "' + $V5Dir + '"')
            }
            Write-Host ('DRY-RUN: "' + $gitCmd + '" -C "' + $V5Dir + '" checkout ' + $V5Commit)
        }
        Write-Host ('DRY-RUN: cd "' + $V5Dir + '"')
        Write-Host ('DRY-RUN: "' + $uv + '" ' + ($v5SyncArgs -join ' '))
    }
    Write-Host 'DRY-RUN: nothing was run or changed.'
    exit 0
}

if (-not $SkipStream) {
    Write-Host ''
    Write-Host ('==> uv ' + ($streamSyncArgs -join ' ')) -ForegroundColor Cyan
    & $uv @streamSyncArgs
    if ($LASTEXITCODE -ne 0) { throw ('stream uv sync failed with exit code ' + $LASTEXITCODE) }
    if (-not (Test-Path -LiteralPath $streamPython)) {
        throw ('stream venv python not found after uv sync: ' + $streamPython)
    }
    & $streamPython -c "import sys, fastapi, uvicorn, httpx, websockets, numpy, soundfile, tzdata; print('stream venv: python ' + sys.version.split()[0] + ' websockets ' + websockets.__version__)"
    if ($LASTEXITCODE -ne 0) {
        throw ('stream venv import check failed after uv sync: ' + $streamPython)
    }
}

if (-not $SkipV5) {
    if ($needsV5Clone) {
        if (-not (Test-Path -LiteralPath (Join-Path $V5Dir '.git'))) {
            Write-Host ''
            Write-Host ('==> git clone ' + $V5Repo + ' ' + $V5Dir) -ForegroundColor Cyan
            & $git clone $V5Repo $V5Dir
            if ($LASTEXITCODE -ne 0) { throw ('git clone irodori-v5 failed with exit code ' + $LASTEXITCODE) }
        }
        Write-Host ('==> git checkout ' + $V5Commit) -ForegroundColor Cyan
        & $git -C $V5Dir checkout $V5Commit
        if ($LASTEXITCODE -ne 0) { throw ('git checkout irodori-v5 commit failed with exit code ' + $LASTEXITCODE) }
    }
    if (-not (Test-Path -LiteralPath (Join-Path $V5Dir 'pyproject.toml')) -or -not (Test-Path -LiteralPath (Join-Path $V5Dir 'uv.lock'))) {
        throw ('irodori-v5 pyproject.toml or uv.lock missing after checkout: ' + $V5Dir)
    }
    Push-Location -LiteralPath $V5Dir
    try {
        Write-Host ''
        Write-Host ('==> uv ' + ($v5SyncArgs -join ' ')) -ForegroundColor Cyan
        & $uv @v5SyncArgs
        if ($LASTEXITCODE -ne 0) { throw ('v5 uv sync failed with exit code ' + $LASTEXITCODE) }
    } finally {
        Pop-Location
    }
    if (Test-Path -LiteralPath $v5PythonExe) {
        Write-Host ''
        & $v5PythonExe -c "import sys, torch, irodori_tts, fastapi, uvicorn, soundfile, numpy; print('v5 venv: python ' + sys.version.split()[0] + ' torch ' + torch.__version__ + ' cuda=' + str(torch.cuda.is_available()))"
        if ($LASTEXITCODE -ne 0) {
            Write-Warning 'v5 environment was built but import check failed; check CUDA wheel, VC runtime, and fastapi/uvicorn.'
        }
    }
}
