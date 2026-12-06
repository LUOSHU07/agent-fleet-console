# Agent Fleet v3 守护：live/ready 分离 + 重启预算 + 熔断
# - live 连续 3 次失败才考虑重启
# - ready 陈旧（数据不新鲜）不重启，交由 UI 与告警呈现
# - 10 分钟内最多自动重启 3 次，超过则熔断等待人工
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$log = Join-Path $root "watchdog.log"
$stateFile = Join-Path $root "watchdog-state.json"
function Log($m) {
  $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $m"
  Add-Content -Path $log -Value $line -Encoding UTF8
  Write-Host $line
}
function Resolve-Python {
  if ($env:AGENT_FLEET_PYTHON -and (Test-Path $env:AGENT_FLEET_PYTHON)) { return $env:AGENT_FLEET_PYTHON }
  foreach ($cand in @(
    "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe",
    "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe",
    'D:\Agent\miniconda3\python.exe'
  )) { if (Test-Path $cand) { return $cand } }
  foreach ($c in (where.exe python 2>$null)) {
    if ($c.Trim() -like '*.exe') { return $c.Trim() }
  }
  return 'python'
}
$py = Resolve-Python
$port = if ($env:AGENT_FLEET_PORT) { $env:AGENT_FLEET_PORT } else { "8788" }
$server = Join-Path $root "server_v3.py"
$liveUrls = @(
  "http://127.0.0.1:$port/api/live",
  "http://localhost:$port/api/live",
  "http://[::1]:$port/api/live"
)
$readyUrl = "http://127.0.0.1:$port/api/ready"

function Get-State {
  if (Test-Path $stateFile) {
    try { return (Get-Content $stateFile -Raw | ConvertFrom-Json) } catch {}
  }
  return [PSCustomObject]@{ live_fail = 0; restarts = @() }
}
function Save-State($s) {
  try { $s | ConvertTo-Json -Compress | Set-Content -Path $stateFile -Encoding UTF8 } catch {}
}
function Test-Live {
  foreach ($u in $liveUrls) {
    try {
      $r = Invoke-WebRequest -Uri $u -UseBasicParsing -TimeoutSec 2
      if ($r.StatusCode -eq 200) { return $true }
    } catch {}
  }
  return $false
}
function Get-ReadyJson {
  try {
    $r = Invoke-WebRequest -Uri $readyUrl -UseBasicParsing -TimeoutSec 3
    if ($r.StatusCode -eq 200) { return ($r.Content | ConvertFrom-Json) }
  } catch {}
  return $null
}
function Get-FleetProcs {
  @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like "*agent-fleet-v3*server_v3.py*" })
}
function Stop-FleetProcs($procs) {
  foreach ($p in $procs) {
    try { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue; Log "killed pid=$($p.ProcessId)" } catch {}
  }
  Start-Sleep -Milliseconds 800
}
function Start-Server {
  Start-Process -FilePath $py -ArgumentList "`"$server`"" -WindowStyle Hidden -WorkingDirectory $root
}

$now = Get-Date
$state = Get-State
if ($null -eq $state.restarts) { $state.restarts = @() }
$window = ($now - [TimeSpan]::FromMinutes(10)).Ticks
$state.restarts = @($state.restarts | Where-Object { $_ -gt $window })

$procs = @(Get-FleetProcs)
$live = Test-Live
$ready = if ($live) { Get-ReadyJson } else { $null }

if ($live) {
  $state.live_fail = 0
  Save-State $state
  if ($ready -and $ready.ready -and -not $ready.stale) {
    Log "ok live+ready (age=$($ready.age_seconds)s gen=$($ready.snapshot_id))"
  }
  elseif ($ready -and $ready.ready -and $ready.stale) {
    if ($ready.refreshing) { Log "ok live, stale but refreshing (age=$($ready.age_seconds)s)" }
    else { Log "warn live, stale and not refreshing (age=$($ready.age_seconds)s gen=$($ready.snapshot_id))" }
  }
  elseif ($null -eq $ready) {
    Log "warn live but /api/ready unavailable"
  }
  exit 0
}

# live 失败：连续计数，不因单次抖动重启
$state.live_fail = [int]$state.live_fail + 1
if ($state.live_fail -lt 3) {
  Save-State $state
  Log "live down ($($state.live_fail)/3)"
  exit 0
}
if ($state.restarts.Count -ge 3) {
  Save-State $state
  Log "CIRCUIT OPEN: $($state.restarts.Count) restarts in 10m, manual intervention required"
  exit 1
}
Log "live down 3x -> restart (restarts in 10m=$($state.restarts.Count))"
Stop-FleetProcs $procs
Start-Server
$state.restarts += $now.Ticks
Save-State $state
for ($i = 0; $i -lt 25; $i++) {
  Start-Sleep -Seconds 1
  if (Test-Live) { Log "ok live after $($i+1)s"; exit 0 }
}
Log "fail not live after 25s"
exit 1
