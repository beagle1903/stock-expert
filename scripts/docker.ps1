<#
.SYNOPSIS
Runs Stock Expert in Docker with the repo data/ folder (#22). See docs/features/docker.md.

.EXAMPLE
.\scripts\docker.ps1 up
.\scripts\docker.ps1 status
.\scripts\docker.ps1 cli routine
.\scripts\docker.ps1 down
#>
[CmdletBinding(PositionalBinding = $false)]
param(
    [Parameter(Mandatory, Position = 0)]
    [ValidateSet("up", "down", "status", "cli")]
    [string]$Command,

    # Use the live data/ even though the checkout is behind origin/main or modified.
    [switch]$AllowStale,

    # A scratch copy of data/. Runs as a separate Compose project.
    [string]$DataDir,

    [Parameter(Position = 1, ValueFromRemainingArguments)]
    [string[]]$CliArguments = @()
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
$appPaths = @("stock_expert", "frontend", "scripts/docker_entrypoint.py", "Dockerfile", ".dockerignore", "compose.yaml")

function Invoke-RepoGit {
    # Windows PowerShell turns redirected native stderr into a terminating error under "Stop".
    $ErrorActionPreference = "Continue"
    $output = & git -C $repoRoot @args 2>$null
    if ($LASTEXITCODE -ne 0) { return $null }
    return $output
}

function Invoke-Docker {
    # Same reason: callers may redirect our output, and Docker reports progress on stderr.
    $ErrorActionPreference = "Continue"
    & docker @args
}

function Get-RunningContainers([string]$project, [string[]]$extraFilter = @()) {
    $names = Invoke-Docker ps --filter "label=com.docker.compose.project=$project" @extraFilter --format "{{.Names}}"
    if ($LASTEXITCODE -ne 0) { throw "Docker is not reachable. Start Docker Desktop and try again." }
    return @($names | Where-Object { $_ })
}

function Get-FullPath([string]$path) {
    if ((Get-Item -LiteralPath $path -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "$path is a link; name the real folder, so the live data/ can be recognised."
    }
    return (Resolve-Path -LiteralPath $path).ProviderPath.TrimEnd("\", "/")
}

function Test-LiveDataDir([string]$path) {
    # Any checkout's own data/ counts as live, including one named from another worktree.
    foreach ($line in @(Invoke-RepoGit worktree list --porcelain)) {
        if ($line -notlike "worktree *") { continue }
        $candidate = Join-Path $line.Substring(9) "data"
        if ((Test-Path -LiteralPath $candidate) -and (Get-FullPath $candidate) -eq $path) { return $true }
    }
    return $path -eq (Get-FullPath (Join-Path $repoRoot "data"))
}

function Assert-HostIsIdle {
    # Windows and container file locks do not see each other, so SQLite cannot
    # protect a database that both sides have open.
    $apiPort = if ($env:STOCK_EXPERT_API_PORT) { [int]$env:STOCK_EXPERT_API_PORT } else { 18765 }
    if (Get-NetTCPConnection -State Listen -LocalPort $apiPort -ErrorAction SilentlyContinue) {
        throw "Host port $apiPort is in use: stop the host Evidence Console before using the live database in Docker."
    }
    $running = @(Get-CimInstance Win32_Process -Filter "Name LIKE 'python%' OR Name LIKE 'stocks%'" |
        Where-Object { $_.Name -like "stocks*" -or $_.CommandLine -match "-m\s+stock_expert" })
    if ($running.Count) {
        throw "Stock Expert is running on the host (process $($running.ProcessId -join ', ')). Wait for it to finish or stop it first."
    }
}

function Assert-CurrentCheckout([string]$branch, [bool]$dirty, $behind) {
    if ($branch -ne "main") {
        throw "The live data/ folder is only used from the main branch (this is '$branch'). Use -DataDir with a scratch copy."
    }
    $problems = @()
    if ($dirty) { $problems += "it has uncommitted app changes" }
    if ($null -eq $behind) { $problems += "origin/main is unknown, so its age cannot be checked" }
    elseif ([int]$behind -gt 0) { $problems += "it is $behind commit(s) behind origin/main; run 'git pull'" }
    if ($problems.Count -and -not $AllowStale) {
        throw "Refusing to use the live data/ with this checkout: $($problems -join '; '). -AllowStale overrides this."
    }
}

$commit = Invoke-RepoGit rev-parse --short=12 HEAD
if (-not $commit) { throw "git could not read the current commit of $repoRoot." }
$branch = Invoke-RepoGit branch --show-current
$dirty = [bool](Invoke-RepoGit status --porcelain -- @appPaths)
if ($dirty) { $commit = "$commit-dirty" }

$live = $true
$dataPath = Join-Path $repoRoot "data"
if ($DataDir) {
    $dataPath = Get-FullPath $DataDir
    $live = Test-LiveDataDir $dataPath
}
$project = if ($live) { "stock-expert" } else { "stock-expert-scratch" }

if ($Command -ne "down") {
    $ErrorActionPreference = "Continue"
    & git -C $repoRoot fetch --quiet origin main
    if ($LASTEXITCODE -ne 0) { Write-Warning "Could not fetch origin/main; freshness is judged by the last fetch." }
    $ErrorActionPreference = "Stop"
}
$behind = Invoke-RepoGit rev-list --count "HEAD..origin/main"

# Restored afterwards, so a later plain "docker compose" cannot reuse an old commit.
$savedCommit = $env:STOCK_EXPERT_COMMIT
$savedDataDir = $env:STOCK_EXPERT_DATA_DIR
$compose = @("compose", "--project-directory", $repoRoot, "--file", (Join-Path $repoRoot "compose.yaml"), "--project-name", $project)
$code = 0
try {
    $env:STOCK_EXPERT_COMMIT = $commit
    $env:STOCK_EXPERT_DATA_DIR = $dataPath

    if ($Command -eq "status") {
        $age = if ($null -eq $behind) { "origin/main unknown" } else { "$behind commit(s) behind origin/main" }
        Write-Host "Checkout: $commit on $branch, $age"
        $names = Get-RunningContainers $project
        if (-not $names) { Write-Host "No $project containers are running." }
        foreach ($name in $names) {
            $labels = Invoke-Docker inspect --format "{{json .Config.Labels}}" $name | ConvertFrom-Json
            $revision = $labels."org.opencontainers.image.revision"
            Write-Host "$name runs commit $revision"
            if ($revision -ne $commit) { Write-Warning "$name does not run this checkout. Run 'up' to rebuild it." }
        }
    }
    elseif ($Command -eq "down") {
        $oneOff = Get-RunningContainers $project @("--filter", "label=com.docker.compose.oneoff=True")
        if ($oneOff) { throw "A container command is still running: $($oneOff -join ', '). Wait for it to finish, then run 'down'." }
        Invoke-Docker @compose down
        $code = $LASTEXITCODE
    }
    else {
        if ($live) {
            Assert-CurrentCheckout $branch $dirty $behind
            Assert-HostIsIdle
        }
        $oneOff = Get-RunningContainers $project @("--filter", "label=com.docker.compose.oneoff=True")
        if ($oneOff) { throw "Another container command is still running: $($oneOff -join ', ')." }
        if ($Command -eq "cli" -and (Get-RunningContainers $project)) {
            throw "The console container is running. Run 'down' first, or use Data & Runs in the console."
        }
        Write-Host "Stock Expert $commit with $dataPath"
        if ($Command -eq "up") {
            Invoke-Docker @compose up --build --detach --wait
            $code = $LASTEXITCODE
            if ($code -eq 0) {
                # Compose may have read the port from .env, so ask Docker for it.
                $address = Invoke-Docker port (Invoke-Docker @compose ps --quiet api)
                Write-Host "Evidence Console: http://$(($address -split ' -> ')[-1])/"
                Write-Host "Run 'down' before any host command that opens this database."
            }
        }
        else {
            Invoke-Docker @compose --profile cli run --build --rm cli @CliArguments
            $code = $LASTEXITCODE
        }
    }
}
finally {
    $env:STOCK_EXPERT_COMMIT = $savedCommit
    $env:STOCK_EXPERT_DATA_DIR = $savedDataDir
}
exit $code
