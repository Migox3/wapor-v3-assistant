<#
.SYNOPSIS
    Easiest 1-Click Installer & Launcher for WaPOR v3 Assistant on Windows.
.DESCRIPTION
    1. Works even when this repository is placed inside folders with Arabic/Unicode names or spaces
       by creating the Conda/Micromamba Python + GDAL environment in a pure-ASCII directory.
    2. Reuses an existing `wapor2` Conda environment if present, or downloads standalone
       `micromamba` automatically (~12 MB, zero admin rights needed) and builds `environment.yml`.
    3. Runs `alembic upgrade head`, picks an open local port (8000 default), opens the browser,
       and launches `python api.py` with TLS verification strictly ON.
#>

param(
    [int]$Port = 8000,
    [switch]$NoBrowser,
    [switch]$InstallOnly
)

$ErrorActionPreference = "Stop"
$RepoDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$EnvYml = Join-Path $RepoDir "environment.yml"

Write-Host "[1/5] Checking repository at: $RepoDir" -ForegroundColor Cyan
if (-not (Test-Path $EnvYml)) {
    throw "environment.yml not found at $EnvYml"
}

# Pick a guaranteed pure-ASCII root for the Conda/Micromamba environment so Windows libcurl/Schannel & GDAL never choke on Unicode paths
function Get-AsciiBaseDir {
    $candidates = @()
    if ($env:PUBLIC -and ($env:PUBLIC -match '^[\x20-\x7E]+$')) {
        $candidates += (Join-Path $env:PUBLIC "wapor-v3-assistant")
    }
    if ($env:PROGRAMDATA -and ($env:PROGRAMDATA -match '^[\x20-\x7E]+$')) {
        $candidates += (Join-Path $env:PROGRAMDATA "wapor-v3-assistant")
    }
    $sysDrive = if ($env:SystemDrive) { $env:SystemDrive } else { "C:" }
    $candidates += (Join-Path "$sysDrive\" "wapor-v3-assistant-env")

    foreach ($c in $candidates) {
        try {
            New-Item -ItemType Directory -Force -Path $c | Out-Null
            $probe = Join-Path $c ".write_test"
            Set-Content -Path $probe -Value "ok" -ErrorAction Stop
            Remove-Item -Force -Path $probe -ErrorAction SilentlyContinue
            return $c
        } catch {
            continue
        }
    }
    throw "Could not create a writable pure-ASCII directory for the WaPOR runtime environment."
}

$AsciiBase = Get-AsciiBaseDir
$EnvPrefix = Join-Path $AsciiBase "env"
$EnvPython = Join-Path $EnvPrefix "python.exe"
$EnvAlembic = Join-Path $EnvPrefix "Scripts\alembic.exe"

# Check if user already has a working `wapor2` conda environment in a pure-ASCII path
function Find-ExistingWaporPython {
    $possible = @(
        $EnvPython,
        (Join-Path $env:USERPROFILE ".conda\envs\wapor2\python.exe"),
        (Join-Path $env:USERPROFILE "miniforge3\envs\wapor2\python.exe"),
        (Join-Path $env:USERPROFILE "miniconda3\envs\wapor2\python.exe"),
        (Join-Path $env:USERPROFILE "anaconda3\envs\wapor2\python.exe"),
        "C:\ProgramData\miniforge3\envs\wapor2\python.exe",
        "C:\ProgramData\miniconda3\envs\wapor2\python.exe"
    )
    foreach ($p in $possible) {
        if ($p -and (Test-Path $p) -and ($p -match '^[\x20-\x7E]+$')) {
            return $p
        }
    }
    return $null
}

$PythonExe = Find-ExistingWaporPython

if (-not $PythonExe) {
    Write-Host "[2/5] Setting up self-contained Python 3.11 + GDAL environment in: $EnvPrefix" -ForegroundColor Cyan
    $MmExe = Join-Path $AsciiBase "bin\micromamba.exe"
    if (-not (Test-Path $MmExe)) {
        Write-Host "      Downloading standalone micromamba (~12 MB, no admin rights required)..." -ForegroundColor Yellow
        $BinDir = Join-Path $AsciiBase "bin"
        New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
        $TarBz2 = Join-Path $AsciiBase "micromamba.tar.bz2"
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri "https://micro.mamba.pm/api/micromamba/win-64/latest" -OutFile $TarBz2 -UseBasicParsing
        # Windows 10/11 includes bsdtar (`tar.exe`) which extracts tar.bz2 natively
        tar.exe -xjf $TarBz2 -C $BinDir --strip-components=2 Library/bin/micromamba.exe
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $MmExe)) {
            throw "Failed to extract micromamba.exe from downloaded archive."
        }
        Remove-Item -Force -Path $TarBz2 -ErrorAction SilentlyContinue
    }

    # Copy environment.yml to ASCII staging path so micromamba/pip never fail on non-ASCII repo paths
    $StagedYml = Join-Path $AsciiBase "environment.yml"
    Copy-Item -Force -Path $EnvYml -Destination $StagedYml

    $env:MAMBA_ROOT_PREFIX = Join-Path $AsciiBase "mamba_root"
    Write-Host "      Installing geospatial stack (GDAL, libgdal-netcdf, rasterio, FastAPI, wapordl) — first run takes ~3-5 min..." -ForegroundColor Yellow
    & $MmExe create -y -p $EnvPrefix -f $StagedYml
    if ($LASTEXITCODE -ne 0) {
        throw "micromamba environment creation failed with exit code $LASTEXITCODE"
    }
    $PythonExe = $EnvPython
} else {
    Write-Host "[2/5] Found existing ASCII-safe WaPOR Python environment: $PythonExe" -ForegroundColor Green
}

$EnvRootDir = Split-Path -Parent $PythonExe
$AlembicExe = Join-Path $EnvRootDir "Scripts\alembic.exe"

Write-Host "[3/5] Applying SQLite/PostgreSQL database migrations (alembic upgrade head)..." -ForegroundColor Cyan
Push-Location $RepoDir
try {
    if (Test-Path $AlembicExe) {
        & $AlembicExe upgrade head
    } else {
        & $PythonExe -m alembic upgrade head
    }
    if ($LASTEXITCODE -ne 0) {
        throw "Database migration failed (exit $LASTEXITCODE)."
    }
} finally {
    Pop-Location
}

if ($InstallOnly) {
    Write-Host "[DONE] Installation & database setup complete." -ForegroundColor Green
    exit 0
}

# Pick first free local port starting from $Port
function Find-FreePort([int]$StartPort) {
    for ($p = $StartPort; $p -lt ($StartPort + 25); $p++) {
        $listener = $null
        try {
            $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $p)
            $listener.Start()
            $listener.Stop()
            return $p
        } catch {
            if ($listener) { try { $listener.Stop() } catch {} }
        }
    }
    return $StartPort
}

$ChosenPort = Find-FreePort $Port
$AppUrl = "http://127.0.0.1:$ChosenPort"

Write-Host "[4/5] Starting WaPOR v3 Assistant at $AppUrl (Press Ctrl+C to stop)" -ForegroundColor Green
if (-not $NoBrowser) {
    Write-Host "[5/5] Opening browser automatically once server is ready..." -ForegroundColor Cyan
    Start-Job -ScriptBlock {
        param($u)
        for ($i = 0; $i -lt 40; $i++) {
            try {
                $r = Invoke-WebRequest -Uri "$u/health" -UseBasicParsing -TimeoutSec 2
                if ($r.StatusCode -eq 200) {
                    Start-Process $u
                    break
                }
            } catch {}
            Start-Sleep -Milliseconds 500
        }
    } -ArgumentList $AppUrl | Out-Null
}

Push-Location $RepoDir
try {
    & $PythonExe "api.py" --host 127.0.0.1 --port $ChosenPort
} finally {
    Pop-Location
}
