# 一键启动 Agent Fleet 控制台：确保服务就绪后打开浏览器
# 用法：双击桌面快捷方式，或 powershell -File 启动控制台.ps1
param([string]$Url = "http://127.0.0.1:8788")

function Test-Ready {
    try {
        $r = Invoke-WebRequest -Uri "$Url/api/ready" -UseBasicParsing -TimeoutSec 3
        return [bool]($r.Content | ConvertFrom-Json).ready
    }
    catch {
        return $false
    }
}

function Notify($title, $msg) {
    try {
        $ws = New-Object -ComObject WScript.Shell
        $null = $ws.Popup($msg, 0, $title, 48)
    }
    catch {
        # 弹窗失败则静默忽略，不影响主流程
    }
}

if (Test-Ready) {
    Write-Host "[OK] 服务已就绪，打开浏览器" -ForegroundColor Green
}
else {
    Write-Host "[i] 服务未就绪，触发看门狗启动服务…" -ForegroundColor Yellow
    $triggered = $false
    try {
        Start-ScheduledTask -TaskName 'AgentFleet-V3-Watchdog' -ErrorAction Stop | Out-Null
        $triggered = $true
    }
    catch {
        # 计划任务不可用时，直接以后台方式运行看门狗（内部用 pythonw，不受会话清理影响）
        try {
            $watchdog = Join-Path $PSScriptRoot 'watchdog.ps1'
            Start-Process -FilePath 'powershell.exe' -ArgumentList @('-NoProfile','-ExecutionPolicy','Bypass','-WindowStyle','Hidden','-File',$watchdog)
            $triggered = $true
        }
        catch {
            $triggered = $false
        }
    }
    if (-not $triggered) {
        $watchdog = Join-Path $PSScriptRoot 'watchdog.ps1'
        $msg = '无法触发启动服务。请手动运行: powershell -File "' + $watchdog + '"'
        Notify "Agent Fleet 控制台" $msg
        Start-Process $Url
        exit 1
    }
    Write-Host "[i] 等待服务就绪（最多 90 秒）…" -ForegroundColor DarkGray
    $deadline = (Get-Date).AddSeconds(90)
    $ok = $false
    while ((Get-Date) -lt $deadline) {
        if (Test-Ready) { $ok = $true; break }
        Start-Sleep -Seconds 3
    }
    if ($ok) {
        Write-Host "[OK] 服务已就绪，打开浏览器" -ForegroundColor Green
    }
    else {
        Write-Host "[!] 90 秒内未就绪，仍打开页面（页面会自动重连）" -ForegroundColor Yellow
        Notify "Agent Fleet 控制台" "服务启动较慢，页面打开后会自动重连。若持续无法获取数据，请检查计划任务 AgentFleet-V3-Watchdog 是否被禁用。"
    }
}

Start-Process $Url
