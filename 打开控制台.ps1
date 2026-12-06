# 打开 Agent Fleet 控制台（仅打开浏览器，不启动服务）
# 服务由计划任务 AgentFleet-V3-Watchdog 管理；若打不开再检查服务是否在运行
param([string]$Url = "http://127.0.0.1:8788")

$probe = $null
try { $probe = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 4 } catch {}

if (-not $probe) {
    Write-Host "[!] $Url 无响应，服务可能未启动。" -ForegroundColor Yellow
    Write-Host "    计划任务将在一分钟内自动拉起服务，请稍后重试。" -ForegroundColor DarkGray
    Write-Host "    也可手动运行: powershell -File watchdog.ps1" -ForegroundColor DarkGray
}

Start-Process $Url
