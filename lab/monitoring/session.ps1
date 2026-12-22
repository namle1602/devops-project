param(
    [Parameter(Mandatory)]
    [ValidateSet('Start','Status','Collect','Stop')]
    [string]$Action,
    [ValidateSet('lab','production')]
    [string]$Mode = 'lab',
    [string]$Runtime = 'D:/Codex-Workspace/uc02-runtime',
    [string]$EvidenceDir,
    [switch]$EnableEmail
)

$ErrorActionPreference = 'Stop'
$Runtime = (Resolve-Path -LiteralPath $Runtime).Path.Replace('\','/')
$sessionFile = Join-Path $Runtime 'session.env'
$compose = Join-Path $PSScriptRoot 'compose.yaml'
$emailCompose = Join-Path $PSScriptRoot 'compose.email.yaml'
$statePath = Join-Path $Runtime 'session-local.json'
$running = if (Test-Path -LiteralPath $statePath) {
    Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json
}
function Run-Compose {
    $composeFiles = @('-f',$compose)
    if ($running.email) { $composeFiles += @('-f',$emailCompose) }
    & docker compose --env-file $sessionFile @composeFiles @args
    if ($LASTEXITCODE -ne 0) { throw "UC02 Compose command failed" }
}
function Get-LocalJson([int]$Port, [string]$Route) {
    Invoke-RestMethod -UseBasicParsing -TimeoutSec 6 -Uri "http://127.0.0.1:$Port/$Route"
}
function Get-SessionReceipts([int]$Port,[string]$Route,[string]$Session) {
    try { $rows = Get-LocalJson $Port "${Route}?session=$Session" }
    catch {
        if (!$_.Exception.Response -or [int]$_.Exception.Response.StatusCode -ne 404) { throw }
        $rows = Get-LocalJson $Port $Route
    }
    $rows | Where-Object { $_.session -eq $Session }
}
function Ensure-Tunnel([string]$Name,[string]$Address,[int[]]$Ports) {
    $pidFile = Join-Path $Runtime "$Name.pid"
    $own = if (Test-Path -LiteralPath $pidFile) { [int](Get-Content -LiteralPath $pidFile) } else { 0 }
    $existing = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
        Where-Object { $_.LocalPort -in $Ports })
    if ($existing.Count) {
        $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$own" -ErrorAction SilentlyContinue
        if ($proc.Name -ne 'ssh.exe' -or !$proc.CommandLine.Contains("azureuser@$Address") -or
            @($existing | Where-Object OwningProcess -ne $own).Count -or
            @($existing.LocalPort | Select-Object -Unique).Count -ne $Ports.Count) {
            throw "A required port is owned by a process outside the UC02 tunnel"
        }
        return
    }
    $key = (Resolve-Path -LiteralPath "$env:USERPROFILE/.ssh/vm-${Name}_key.pem").Path
    $opts = @('-N','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o',
        'ExitOnForwardFailure=yes','-o','ServerAliveInterval=15','-o','ServerAliveCountMax=3','-i',('"' + $key + '"'))
    foreach ($port in $Ports) { $opts += @('-L',"127.0.0.1:${port}:127.0.0.1:${port}") }
    $opts += "azureuser@$Address"
    $proc = Start-Process ssh -ArgumentList $opts -WindowStyle Hidden -PassThru
    Set-Content -LiteralPath $pidFile -Value $proc.Id
    Start-Sleep -Seconds 2
    if ($proc.HasExited) { throw "UC02 private tunnel to $Name failed" }
}
function Stop-Tunnel([string]$Name,[string]$Address) {
    $pidFile = Join-Path $Runtime "$Name.pid"
    if (!(Test-Path -LiteralPath $pidFile)) { return }
    $ownedId = [int](Get-Content -LiteralPath $pidFile)
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$ownedId" -ErrorAction SilentlyContinue
    if ($proc.Name -eq 'ssh.exe' -and $proc.CommandLine.Contains("azureuser@$Address") -and
        $proc.CommandLine.Contains('ExitOnForwardFailure=yes')) {
        Stop-Process -Id $ownedId
    }
    Remove-Item -LiteralPath $pidFile
}

function Wait-Heartbeat([string]$Session) {
    foreach ($attempt in 1..20) {
        try {
            $remote = Get-LocalJson 18994 state
            $local = Get-LocalJson 18993 state
            $now = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
            if ($remote.active -and $remote.session -eq $Session -and
                $remote.healthy_beats -gt 0 -and $remote.primary_good_beats -gt 0 -and
                $local.session -eq $Session -and $null -ne $local.heartbeat -and
                ($now - $local.heartbeat) -lt 30 -and $local.heartbeat -gt 0) { return }
        } catch {
            Write-Verbose 'Waiting for evaluator and watcher.'
        }
        Start-Sleep -Seconds 2
    }
    throw 'Fresh watcher ACK was not verified. Inspect the Watcher and SSH tunnel, then use Stop before starting a new session.'
}

switch ($Action) {
    Start {
        Ensure-Tunnel jenkins '100.112.57.6' @(18994)
        if ($Mode -eq 'lab') {
            Ensure-Tunnel k3s '100.97.32.52' @(18991,18992)
            Get-LocalJson 18991 health | Out-Null
        }
        try { $remote = Get-LocalJson 18994 state }
        catch { throw 'Independent Watcher is unreachable. Check uc02-watcher.service on vm-jenkins and SSH forwarding before starting UC02.' }
        if ($remote.active) {
            if (!$running -or $running.mode -ne $Mode -or $running.session -ne $remote.session) {
                throw 'Watcher already has an active session. Close that session through its owning operator.'
            }
            if ($EnableEmail -and !$running.email) { throw 'Stop this session before enabling email.' }
            Run-Compose up -d
            Wait-Heartbeat $remote.session
            break
        }
        foreach ($name in @('watch-token','primary-token','grafana-password')) {
            if (!(Test-Path -LiteralPath (Join-Path $Runtime $name) -PathType Leaf)) {
                throw "Missing UC02 protected file $name"
            }
        }
        if ($EnableEmail -and !(Test-Path -LiteralPath (Join-Path $Runtime 'smtp/alertmanager-password') -PathType Leaf)) {
            throw 'Run provision-email.ps1 before enabling email.'
        }
        $session = $Mode + '-' + [DateTimeOffset]::UtcNow.ToString('yyyyMMddTHHmmssffffZ')
        $lab = [int]($Mode -eq 'lab')
        $production = 1 - $lab
        @((Get-Content -LiteralPath (Join-Path $PSScriptRoot 'images.env')), "UC02_RUNTIME=$Runtime",
            "UC02_MODE=$Mode", "UC02_SESSION=$session", "UC02_LAB=$lab", "UC02_PRODUCTION=$production") |
            Set-Content -LiteralPath $sessionFile -Encoding ascii
        $running = [pscustomobject]@{session=$session; mode=$Mode; email=[bool]$EnableEmail}
        $running | ConvertTo-Json | Set-Content -LiteralPath $statePath
        Run-Compose config --quiet
        Run-Compose up -d --build
        Wait-Heartbeat $session
        Write-Output "Active $session. Allow warm-up before starting scenarios."
    }
    Status {
        if (!$running -or !(Test-Path -LiteralPath $sessionFile)) { Write-Output 'No local UC02 session'; break }
        Run-Compose ps
        Get-LocalJson 18993 state | ConvertTo-Json -Depth 10
        Get-LocalJson 18994 state | ConvertTo-Json -Depth 10
        Get-LocalJson 18990 samples | ConvertTo-Json -Depth 10
    }
    Collect {
        if (!$EvidenceDir) { throw 'Provide a fresh evidence directory' }
        if (Test-Path -LiteralPath $EvidenceDir) { throw 'Evidence directory already exists' }
        New-Item -ItemType Directory -Path $EvidenceDir | Out-Null
        Get-LocalJson 18990 samples | ConvertTo-Json -Depth 15 | Set-Content (Join-Path $EvidenceDir 'samples.json')
        Get-LocalJson 18993 state | ConvertTo-Json -Depth 15 | Set-Content (Join-Path $EvidenceDir 'monitor.json')
        Get-LocalJson 18994 state | ConvertTo-Json -Depth 15 | Set-Content (Join-Path $EvidenceDir 'watcher.json')
        foreach ($inbox in @(@{Name='primary'; Port=18995},@{Name='secondary'; Port=18994})) {
            foreach ($route in @('receipts','audit')) {
                $rows = @(Get-SessionReceipts $inbox.Port $route $running.session)
                ConvertTo-Json -InputObject $rows -Depth 15 |
                    Set-Content (Join-Path $EvidenceDir ($inbox.Name+"-$route.json"))
            }
        }
        & docker stats --no-stream --format '{{json .}}' @(Run-Compose ps -q) |
            Set-Content (Join-Path $EvidenceDir 'resource-sample.jsonl')
        Get-ChildItem -LiteralPath $EvidenceDir -File | ForEach-Object {
            (Get-FileHash -Algorithm SHA256 -LiteralPath $_.FullName).Hash.ToLower() + '  ' + $_.Name
        } | Set-Content (Join-Path $EvidenceDir 'SHA256SUMS')
    }
    Stop {
        if (!(Test-Path -LiteralPath $sessionFile) -or !$running) { Write-Output 'No local UC02 session'; break }
        Ensure-Tunnel jenkins '100.112.57.6' @(18994)
        try { $remote = Get-LocalJson 18994 state }
        catch { throw 'Independent Watcher is unreachable. Check uc02-watcher.service on vm-jenkins and SSH forwarding before starting UC02.' }
        if ($remote.active) {
            if ($remote.session -ne $running.session) { throw 'Active Watcher session differs from this checkout' }
            $token = [IO.File]::ReadAllText((Join-Path $Runtime 'watch-token')).Trim()
            $body = @{session=$running.session} | ConvertTo-Json -Compress
            Invoke-RestMethod -UseBasicParsing -TimeoutSec 6 -Method Post -Uri 'http://127.0.0.1:18994/end' -Body $body `
                -ContentType 'application/json' -Headers @{Authorization="Bearer $token"} | Out-Null
            if ((Get-LocalJson 18994 state).active) { throw 'Watcher did not acknowledge planned stop' }
        }
        Run-Compose down
        Stop-Tunnel k3s '100.97.32.52'
        Stop-Tunnel jenkins '100.112.57.6'
        Remove-Item -LiteralPath $statePath
        Write-Output 'UC02 stopped. Evidence and volumes retained.'
    }
}
