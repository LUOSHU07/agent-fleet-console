# 启动 Agent Fleet v3（staging，端口 8788，与 8787 原版隔离）
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path

function Resolve-Python {
  if ($env:AGENT_FLEET_PYTHON -and (Test-Path $env:AGENT_FLEET_PYTHON)) { return $env:AGENT_FLEET_PYTHON }
  foreach ($cand in @(
    "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe",
    "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe",
    'D:\Agent\miniconda3\python.exe'
  )) { if (Test-Path $cand) { return $cand } }
  # PATH 上的 python 可能是 .cmd shim，Start-Process 无法直接执行，故只取 .exe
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

function Test-Live {
  foreach ($u in $liveUrls) {
    try {
      $r = Invoke-WebRequest -Uri $u -UseBasicParsing -TimeoutSec 2
      if ($r.StatusCode -eq 200) { return $true }
    } catch {}
  }
  return $false
}

$existing = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
  Where-Object { $_.CommandLine -like "*agent-fleet-v3*server_v3.py*" })

if (Test-Live) {
  Write-Host "已在运行: http://127.0.0.1:$port (procs=$($existing.Count))"
  Write-Host "打开 http://127.0.0.1:$port"
  exit 0
}

if ($existing.Count -gt 0) {
  Write-Host "清理 $($existing.Count) 个无响应实例后重启"
  $existing | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
  Start-Sleep -Seconds 1
}

Write-Host "启动 Agent Fleet v3 → http://127.0.0.1:$port（$py）"
Start-Process -FilePath $py -ArgumentList "`"$server`"" -WindowStyle Hidden -WorkingDirectory $root

# 最多等 60s（冷启动预热可能约 40s）
for ($i = 0; $i -lt 60; $i++) {
  Start-Sleep -Seconds 1
  if (Test-Live) {
    Write-Host "OK 已就绪 ( $($i+1)s )"
    Write-Host "浏览器打开: http://127.0.0.1:$port"
    exit 0
  }
}
Write-Host "启动超时，请查看 $root\server.err.log"
exit 1
