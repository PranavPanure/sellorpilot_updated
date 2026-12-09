<#
.SYNOPSIS
    Run SellerPilot AI: bootstrap what is missing, then start the API and workspace.

.DESCRIPTION
    One entry point for local development. Each step is skipped when it is already
    done, so this is safe to run repeatedly:

      1. Switch to the repository root, whatever directory you launched from.
      2. Create .venv and install pinned dependencies when they are absent.
      3. Create .env from .env.example when absent, generating the encryption keys and
         the platform admin token that a local run needs.
      4. Optionally start Redis and PostgreSQL (-WithServices).
      5. Optionally seed the Kashmir Heritage Artisans demo tenant (-Seed).
      6. Start uvicorn and open the workspace in a browser.

    Press Ctrl+C to stop the server. Containers started with -WithServices keep
    running; stop them with: .\scripts\dev_services.ps1 -Action stop

.PARAMETER WithServices
    Also start the Redis and PostgreSQL containers via scripts/dev_services.ps1.
    Needed for a durable webhook queue and the postgres-marked tests.

.PARAMETER Seed
    Seed the demo tenant (kashmir-artisans) before starting the server.

.PARAMETER Walkthrough
    Run the scripted 6-step terminal demo instead of starting the server. Implies -Seed.

.PARAMETER Check
    Run the project's checks (ruff, mypy, pytest) and exit without starting the server.

.PARAMETER Setup
    Do the bootstrap steps (venv, dependencies, .env) and exit without starting the
    server. Useful for first-time setup and for CI.

.PARAMETER Port
    Port for the API. Defaults to 8000.

.PARAMETER NoBrowser
    Do not open a browser window.

.PARAMETER NoReload
    Disable uvicorn auto-reload. Use when reload-on-save is noisy or slow.

.EXAMPLE
    .\run.ps1
    Bootstrap if needed, then serve on http://localhost:8000 and open the workspace.

.EXAMPLE
    .\run.ps1 -WithServices -Seed
    Bring up Redis and PostgreSQL, seed the demo tenant, then serve.

.EXAMPLE
    .\run.ps1 -Check
#>
[CmdletBinding()]
param(
    [switch] $WithServices,
    [switch] $Seed,
    [switch] $Walkthrough,
    [switch] $Check,
    [switch] $Setup,
    [int]    $Port = 8000,
    [switch] $NoBrowser,
    [switch] $NoReload
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# Everything resolves from the script's own location, never the caller's working
# directory. Settings, Alembic and the static web assets are all located relative to
# the repository root, so running from elsewhere would otherwise load no .env at all.
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $RepoRoot

$VenvPython = Join-Path $RepoRoot '.venv\Scripts\python.exe'
$EnvPath    = Join-Path $RepoRoot '.env'
$ExamplePath = Join-Path $RepoRoot '.env.example'

function Write-Step { param([string] $Message) Write-Host "==> $Message" -ForegroundColor Cyan }
function Write-Ok   { param([string] $Message) Write-Host "    $Message" -ForegroundColor Green }
function Write-Warn { param([string] $Message) Write-Host "    $Message" -ForegroundColor Yellow }

function Write-EnvFile {
    # Windows PowerShell's Set-Content -Encoding utf8 writes a BOM, which corrupts the
    # first key name for readers that do not expect one. Write UTF-8 without a BOM.
    param([string[]] $Lines)
    [System.IO.File]::WriteAllLines($EnvPath, $Lines, (New-Object System.Text.UTF8Encoding($false)))
}

function Initialize-Venv {
    if (Test-Path $VenvPython) {
        Write-Ok ".venv present."
        return
    }
    Write-Step 'Creating .venv (first run only)'
    $python = Get-Command python -ErrorAction SilentlyContinue
    if (-not $python) {
        throw 'python was not found on PATH. Install 64-bit Python 3.12 and try again.'
    }
    & python -m venv (Join-Path $RepoRoot '.venv')
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the virtual environment.' }

    Write-Step 'Installing pinned dependencies (a few minutes on first run)'
    & $VenvPython -m pip install --upgrade pip --quiet
    & $VenvPython -m pip install -r (Join-Path $RepoRoot 'requirements-dev.txt') --quiet
    if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
    Write-Ok 'Dependencies installed.'
}

function Test-DependenciesPresent {
    # A .venv can exist without the project's packages, e.g. after a partial setup.
    & $VenvPython -c "import fastapi, uvicorn, sqlalchemy, alembic" 2>$null
    return ($LASTEXITCODE -eq 0)
}

function New-FernetKey {
    return (& $VenvPython -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())").Trim()
}

function New-UrlSafeToken {
    return (& $VenvPython -c "import secrets; print(secrets.token_urlsafe(48))").Trim()
}

function Initialize-EnvFile {
    if (-not (Test-Path $EnvPath)) {
        if (-not (Test-Path $ExamplePath)) { throw '.env.example is missing; cannot create .env.' }
        Copy-Item $ExamplePath $EnvPath
        Write-Ok 'Created .env from .env.example.'
    }

    # Fill only the values a local run cannot start without, and only when blank.
    # Provider credentials are deliberately left alone: those are the owner's to add.
    $lines = [System.Collections.ArrayList]@(Get-Content $EnvPath)
    $generated = @()
    $generators = @{
        'TENANT_ENCRYPTION_KEY' = { New-FernetKey }
        'PII_ENCRYPTION_KEY'    = { New-FernetKey }
        'PLATFORM_ADMIN_TOKEN'  = { New-UrlSafeToken }
    }
    foreach ($key in $generators.Keys) {
        $index = $null
        for ($i = 0; $i -lt $lines.Count; $i++) {
            if ($lines[$i] -match "^$([regex]::Escape($key))=\s*$") { $index = $i }
        }
        if ($null -ne $index) {
            $lines[$index] = "$key=$(& $generators[$key])"
            $generated += $key
        }
    }
    if ($generated.Count -gt 0) {
        Write-EnvFile -Lines $lines
        Write-Ok ("Generated into .env (values not shown): " + ($generated -join ', '))
    }

    # A BOM here breaks the first key for any reader that does not use utf-8-sig.
    $raw = [System.IO.File]::ReadAllBytes($EnvPath)
    if ($raw.Length -ge 3 -and $raw[0] -eq 0xEF -and $raw[1] -eq 0xBB -and $raw[2] -eq 0xBF) {
        Write-EnvFile -Lines (Get-Content $EnvPath)
        Write-Ok 'Removed a byte-order mark from .env.'
    }
}

function Show-ProviderStatus {
    $summary = & $VenvPython -c @"
from core.config import settings
provider = 'anthropic' if settings.ANTHROPIC_API_KEY else ('gemini' if settings.GEMINI_API_KEY else 'none')
print(provider + '|' + (settings.ANTHROPIC_MODEL if provider == 'anthropic' else settings.GEMINI_MODEL) + '|' + str(settings.APP_ENV) + '|' + str(settings.USE_MOCKS))
"@ 2>$null
    if ($LASTEXITCODE -ne 0 -or -not $summary) { Write-Warn 'Could not read settings.'; return }
    $parts = $summary.Trim().Split('|')
    Write-Ok ("Environment: " + $parts[2] + " | mocks: " + $parts[3])
    if ($parts[0] -eq 'none') {
        Write-Warn 'No LLM provider configured. Add ANTHROPIC_API_KEY or GEMINI_API_KEY to .env'
        Write-Warn 'for live AI; without one the agents fall back to deterministic output.'
    }
    else {
        Write-Ok ("LLM provider: " + $parts[0] + " (" + $parts[1] + ")")
    }
}

function Invoke-Checks {
    Write-Step 'ruff'
    & $VenvPython -m ruff check .
    Write-Step 'mypy'
    & $VenvPython -m mypy --ignore-missing-imports core/config.py core/llm.py
    Write-Step 'pytest'
    & $VenvPython -m pytest -q --tb=short
}

function Start-Api {
    $url = "http://localhost:$Port"
    Write-Step "Starting the API on $url"
    Write-Host ''
    Write-Host "    Workspace : $url/#workspace" -ForegroundColor Gray
    Write-Host "    Health    : $url/health" -ForegroundColor Gray
    Write-Host "    API docs  : $url/docs  (development only)" -ForegroundColor Gray
    Write-Host '    Ctrl+C to stop.' -ForegroundColor Gray
    Write-Host ''

    if (-not $NoBrowser) {
        # Open once the port answers, so the first paint is not a connection error.
        $opener = Start-Job -ScriptBlock {
            param($targetUrl, $targetPort)
            for ($i = 0; $i -lt 60; $i++) {
                Start-Sleep -Milliseconds 500
                $probe = New-Object System.Net.Sockets.TcpClient
                try {
                    $probe.Connect('127.0.0.1', $targetPort)
                    $probe.Close()
                    Start-Process "$targetUrl/#workspace"
                    return
                }
                catch { }
            }
        } -ArgumentList $url, $Port
        $null = $opener
    }

    $uvicornArgs = @('-m', 'uvicorn', 'api.main:app', '--port', "$Port")
    if (-not $NoReload) { $uvicornArgs += '--reload' }
    & $VenvPython @uvicornArgs
}

# --- entry point ---------------------------------------------------------------
Write-Host ''
Write-Host 'SellerPilot AI' -ForegroundColor White
Write-Ok "Repository: $RepoRoot"

Initialize-Venv
if (-not (Test-DependenciesPresent)) {
    Write-Step 'Installing missing dependencies'
    & $VenvPython -m pip install -r (Join-Path $RepoRoot 'requirements-dev.txt') --quiet
    if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
    Write-Ok 'Dependencies installed.'
}
Initialize-EnvFile
Show-ProviderStatus

if ($Setup) {
    Write-Ok 'Setup complete. Start the app with: .\run.ps1'
    return
}

if ($Check) {
    Invoke-Checks
    return
}

if ($WithServices) {
    Write-Step 'Starting Redis and PostgreSQL'
    & (Join-Path $RepoRoot 'scripts\dev_services.ps1')
}

if ($Walkthrough) {
    Write-Step 'Seeding the demo tenant and running the scripted walkthrough'
    & $VenvPython (Join-Path $RepoRoot 'scripts\seed_demo_tenant.py') --walkthrough
    return
}

if ($Seed) {
    Write-Step 'Seeding the demo tenant (kashmir-artisans)'
    & $VenvPython (Join-Path $RepoRoot 'scripts\seed_demo_tenant.py')
    if ($LASTEXITCODE -ne 0) { throw 'Demo seeding failed.' }
    Write-Ok 'Demo tenant ready: demo@kashmirartisans.in'
}

Start-Api
