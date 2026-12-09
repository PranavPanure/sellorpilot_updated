<#
.SYNOPSIS
    Start, stop or inspect the local Redis and PostgreSQL containers used in development.

.DESCRIPTION
    Local development runs on SQLite with an in-memory webhook queue. Two things need
    real services: Redis for a durable webhook queue and dead-letter queue, and
    PostgreSQL for the `postgres`-marked tests and the production schema path.

    This script is idempotent. It starts the Podman machine if needed, creates the
    containers on first run and starts them afterwards, ensures the test database
    exists, and writes any missing connection settings into .env. A generated
    PostgreSQL password is written to .env and never printed.

    See docs/LOCAL_SERVICES.md for the manual equivalents of everything here.

.PARAMETER Action
    start   Bring both services up and wait until they answer (default).
    stop    Stop both containers. Named volumes keep the data.
    status  Report what is running without changing anything.
    reset   Remove both containers AND their volumes, discarding all local data,
            then start again from empty. Prompts first unless -Force is given.

.PARAMETER Force
    Skip the confirmation prompt for -Action reset.

.EXAMPLE
    .\scripts\dev_services.ps1
    Starts Redis and PostgreSQL and prints their status.

.EXAMPLE
    .\scripts\dev_services.ps1 -Action status

.EXAMPLE
    .\scripts\dev_services.ps1 -Action reset -Force
#>
[CmdletBinding()]
param(
    [ValidateSet('start', 'stop', 'status', 'reset')]
    [string] $Action = 'start',
    [switch] $Force
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# Image versions deliberately match compose.yaml so local behaviour tracks deployment.
$RedisImage    = 'docker.io/library/redis:7.4-alpine'
$PostgresImage = 'docker.io/library/postgres:16-alpine'
$RedisName     = 'sellerpilot-redis'
$PostgresName  = 'sellerpilot-postgres'
$PgDatabase    = 'sellerpilot'
$PgUser        = 'sellerpilot'
$PgTestDb      = 'sellerpilot_test'

$RepoRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$EnvPath  = Join-Path $RepoRoot '.env'

function Write-Step { param([string] $Message) Write-Host "==> $Message" -ForegroundColor Cyan }
function Write-Ok   { param([string] $Message) Write-Host "    $Message" -ForegroundColor Green }
function Write-Warn { param([string] $Message) Write-Host "    $Message" -ForegroundColor Yellow }

function Test-PodmanInstalled {
    $podman = Get-Command podman -ErrorAction SilentlyContinue
    if (-not $podman) {
        throw ("podman was not found on PATH. Install Podman Desktop from " +
               "https://podman-desktop.io/ or run: winget install RedHat.Podman-Desktop")
    }
    return $podman.Source
}

function Invoke-Podman {
    # Calls podman and returns trimmed stdout. Podman writes progress to stderr, which
    # PowerShell 5.1 would otherwise turn into NativeCommandError, so stderr is dropped
    # here and the caller checks $LASTEXITCODE instead.
    param([Parameter(ValueFromRemainingArguments = $true)] [string[]] $PodmanArgs)
    $output = & podman @PodmanArgs 2>$null
    return ($output | Out-String).Trim()
}

function Test-ContainerExists {
    param([string] $Name)
    & podman container exists $Name 2>$null
    return ($LASTEXITCODE -eq 0)
}

function Test-ContainerRunning {
    param([string] $Name)
    if (-not (Test-ContainerExists -Name $Name)) { return $false }
    return ((Invoke-Podman inspect -f '{{.State.Running}}' $Name) -eq 'true')
}

function Start-PodmanMachine {
    $state = Invoke-Podman machine inspect --format '{{.State}}'
    if ($state -eq 'running') {
        Write-Ok 'Podman machine already running.'
        return
    }
    Write-Step 'Starting Podman machine (this can take a minute on first boot)'
    & podman machine start 2>$null | Out-Null
    $state = Invoke-Podman machine inspect --format '{{.State}}'
    if ($state -ne 'running') {
        throw "Podman machine did not reach the running state (reported: '$state')."
    }
    Write-Ok 'Podman machine running.'
}

function Get-EnvValue {
    param([string] $Key)
    if (-not (Test-Path $EnvPath)) { return $null }
    $line = Get-Content $EnvPath | Where-Object { $_ -match "^$([regex]::Escape($Key))=" } | Select-Object -Last 1
    if (-not $line) { return $null }
    $value = $line.Substring($line.IndexOf('=') + 1)
    if ([string]::IsNullOrWhiteSpace($value)) { return $null }
    return $value
}

function Write-EnvFile {
    # Set-Content -Encoding utf8 writes a BOM on Windows PowerShell 5.1. A BOM on the
    # first line of .env corrupts that line's key name for any reader that does not use
    # utf-8-sig, so write UTF-8 without one.
    param([string[]] $Lines)
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllLines($EnvPath, $Lines, $utf8NoBom)
}

function Set-EnvValues {
    # Updates keys in place, appends the ones that are absent, and leaves the rest alone.
    param([hashtable] $Values)
    if (-not (Test-Path $EnvPath)) {
        throw ".env not found at $EnvPath. Copy .env.example to .env first."
    }
    $lines = [System.Collections.ArrayList]@(Get-Content $EnvPath)
    $changed = @()
    foreach ($key in $Values.Keys) {
        $pattern = "^$([regex]::Escape($key))="
        $index = $null
        for ($i = 0; $i -lt $lines.Count; $i++) {
            if ($lines[$i] -match $pattern) { $index = $i }
        }
        $entry = "$key=$($Values[$key])"
        if ($null -ne $index) {
            if ($lines[$index] -ne $entry) { $lines[$index] = $entry; $changed += $key }
        }
        else { [void] $lines.Add($entry); $changed += $key }
    }
    if ($changed.Count -gt 0) {
        Write-EnvFile -Lines $lines
        Write-Ok ("Updated .env: " + ($changed -join ', '))
    }
    else { Write-Ok '.env already has the connection settings.' }
}

function New-PostgresPassword {
    $bytes = New-Object byte[] 24
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    # Strip URL-reserved characters so the value is safe inside a SQLAlchemy URL.
    return ([Convert]::ToBase64String($bytes) -replace '[+/=]', 'x')
}

function Initialize-EnvSettings {
    # Reuses the existing password when the container was created with one; otherwise
    # generates a fresh one. Returns the password so container creation can use it.
    $password = Get-EnvValue 'POSTGRES_PASSWORD'
    if (-not $password) {
        if (Test-ContainerExists -Name $PostgresName) {
            throw ("POSTGRES_PASSWORD is missing from .env but the $PostgresName container " +
                   "already exists, so its password cannot be recovered. Run with " +
                   "-Action reset to recreate it from scratch (this discards local data).")
        }
        $password = New-PostgresPassword
        Write-Ok 'Generated a PostgreSQL password (written to .env, not shown).'
    }
    Set-EnvValues @{
        'REDIS_URL'         = 'redis://localhost:6379/0'
        'POSTGRES_DB'       = $PgDatabase
        'POSTGRES_USER'     = $PgUser
        'POSTGRES_PASSWORD' = $password
        'TEST_POSTGRES_URL' = "postgresql+psycopg://${PgUser}:${password}@localhost:5432/${PgTestDb}"
    }
    return $password
}

function Start-ServiceContainer {
    param(
        [string] $Name,
        [string] $Image,
        [string[]] $RunArgs,
        # Arguments for the container's own entrypoint. Podman requires these after the
        # image name, so they are passed separately from $RunArgs.
        [string[]] $Command = @()
    )
    if (Test-ContainerRunning -Name $Name) {
        Write-Ok "$Name already running."
        return
    }
    if (Test-ContainerExists -Name $Name) {
        Write-Step "Starting existing container $Name"
        & podman start $Name 2>$null | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "Could not start the existing container $Name." }
        Write-Ok "$Name started."
        return
    }
    Write-Step "Creating container $Name from $Image"
    if ($Command.Count -gt 0) {
        & podman run -d --name $Name @RunArgs $Image @Command 2>$null | Out-Null
    }
    else {
        & podman run -d --name $Name @RunArgs $Image 2>$null | Out-Null
    }
    if ($LASTEXITCODE -ne 0) { throw "Could not create the container $Name." }
    Write-Ok "$Name created and started."
}

function Wait-ServiceReady {
    param(
        [string] $Name,
        [string[]] $ProbeArgs,
        [string] $ExpectedPattern,
        [int] $TimeoutSeconds = 60
    )
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        $output = & podman exec $Name @ProbeArgs 2>$null
        if ($LASTEXITCODE -eq 0 -and (($output | Out-String) -match $ExpectedPattern)) {
            Write-Ok "$Name is answering."
            return
        }
        Start-Sleep -Seconds 2
    }
    throw "$Name did not become ready within $TimeoutSeconds seconds. Check: podman logs $Name"
}

function Initialize-TestDatabase {
    # The postgres-marked tests connect to their own database; create it once.
    $existing = Invoke-Podman exec $PostgresName psql -U $PgUser -d $PgDatabase -tAc `
        "SELECT 1 FROM pg_database WHERE datname = '$PgTestDb'"
    if ($existing -match '1') {
        Write-Ok "Test database $PgTestDb already present."
        return
    }
    & podman exec $PostgresName createdb -U $PgUser $PgTestDb 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Could not create the $PgTestDb database." }
    Write-Ok "Created test database $PgTestDb."
}

function Show-ServiceStatus {
    Write-Step 'Service status'
    $rows = @()
    foreach ($pair in @(@{ Name = $RedisName; Port = 6379 }, @{ Name = $PostgresName; Port = 5432 })) {
        $name = $pair.Name
        if (Test-ContainerExists -Name $name) {
            if (Test-ContainerRunning -Name $name) { $state = 'running' } else { $state = 'stopped' }
            $ports = Invoke-Podman inspect -f '{{.NetworkSettings.Ports}}' $name
        }
        else { $state = 'absent'; $ports = '' }

        $listening = $null -ne (Get-NetTCPConnection -State Listen -LocalPort $pair.Port -ErrorAction SilentlyContinue)
        if ($listening) { $hostPort = "localhost:$($pair.Port) open" } else { $hostPort = "localhost:$($pair.Port) closed" }
        $rows += [pscustomobject]@{ Container = $name; State = $state; HostPort = $hostPort }
    }
    $rows | Format-Table -AutoSize | Out-String | Write-Host
}

function Stop-Services {
    Write-Step 'Stopping services'
    foreach ($name in @($RedisName, $PostgresName)) {
        if (Test-ContainerRunning -Name $name) {
            & podman stop $name 2>$null | Out-Null
            Write-Ok "$name stopped."
        }
        else { Write-Warn "$name was not running." }
    }
    Write-Host ''
    Write-Host 'Data is preserved in the named volumes. Start again with:' -ForegroundColor Gray
    Write-Host '  .\scripts\dev_services.ps1' -ForegroundColor Gray
}

function Reset-Services {
    if (-not $Force) {
        Write-Host ''
        Write-Warn 'This removes both containers and their volumes. All local Redis and'
        Write-Warn 'PostgreSQL data is discarded, including any seeded demo tenant.'
        $answer = Read-Host 'Type RESET to continue'
        if ($answer -ne 'RESET') { Write-Host 'Cancelled.' -ForegroundColor Gray; return }
    }
    Write-Step 'Removing containers and volumes'
    foreach ($name in @($RedisName, $PostgresName)) {
        & podman rm -f $name 2>$null | Out-Null
        & podman volume rm $name 2>$null | Out-Null
        Write-Ok "$name removed."
    }
    # The old password no longer matches anything, so clear it and let start regenerate.
    $lines = @(Get-Content $EnvPath) | ForEach-Object {
        if ($_ -match '^POSTGRES_PASSWORD=') { 'POSTGRES_PASSWORD=' } else { $_ }
    }
    Write-EnvFile -Lines $lines
    Write-Ok 'Cleared POSTGRES_PASSWORD in .env so a fresh one is generated.'
    Start-Services
}

function Start-Services {
    $password = Initialize-EnvSettings

    # --appendonly yes matches compose.yaml so the DLQ survives a container restart.
    Start-ServiceContainer -Name $RedisName -Image $RedisImage -RunArgs @(
        '-p', '6379:6379',
        '-v', "${RedisName}:/data",
        '--restart', 'unless-stopped'
    ) -Command @('redis-server', '--appendonly', 'yes')

    Start-ServiceContainer -Name $PostgresName -Image $PostgresImage -RunArgs @(
        '-p', '5432:5432',
        '-e', "POSTGRES_DB=$PgDatabase",
        '-e', "POSTGRES_USER=$PgUser",
        '-e', "POSTGRES_PASSWORD=$password",
        '-v', "${PostgresName}:/var/lib/postgresql/data",
        '--restart', 'unless-stopped'
    )

    Write-Step 'Waiting for the services to answer'
    Wait-ServiceReady -Name $RedisName -ProbeArgs @('redis-cli', 'ping') -ExpectedPattern 'PONG'
    Wait-ServiceReady -Name $PostgresName -ProbeArgs @('pg_isready', '-U', $PgUser, '-d', $PgDatabase) -ExpectedPattern 'accepting connections'

    Initialize-TestDatabase
    Show-ServiceStatus

    Write-Host 'Ready. Next steps:' -ForegroundColor Gray
    Write-Host '  uvicorn api.main:app --reload' -ForegroundColor Gray
    Write-Host '  .venv\Scripts\python.exe -m pytest -q -m postgres   # ~11 minutes' -ForegroundColor Gray
}

# --- entry point ---------------------------------------------------------------
$podmanPath = Test-PodmanInstalled
Write-Ok "Using podman at $podmanPath"

if ($Action -eq 'status') {
    $machine = Invoke-Podman machine inspect --format '{{.State}}'
    Write-Ok "Podman machine: $machine"
    Show-ServiceStatus
    return
}

Start-PodmanMachine

switch ($Action) {
    'start' { Start-Services }
    'stop'  { Stop-Services }
    'reset' { Reset-Services }
}
