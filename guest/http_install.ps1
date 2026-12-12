# http_install.ps1 — 在客户机安装 HTTP 备用通道常驻服务
# 通过 direct 通道以 UNC 路径执行。参数由同目录 http_config.json 提供。
$ErrorActionPreference = 'Stop'
$TaskName = 'VMMCP-HttpBridge'
$LocalRoot = 'C:\ProgramData\VMMCP'
$log = Join-Path $LocalRoot 'http_install.log'
function L($m) {
    try { "$(Get-Date -Format 'o') $m" | Out-File -LiteralPath $log -Append -Encoding utf8 } catch { }
}
New-Item -ItemType Directory -Path $LocalRoot -Force | Out-Null
L "INSTALL start"

try {
    # 源目录：本脚本所在位置（UNC 共享盘）
    $srcRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
    $cfgPath = Join-Path $srcRoot 'http_config.json'
    if (-not (Test-Path $cfgPath)) { throw "缺少配置文件: $cfgPath" }
    $cfg = Get-Content -LiteralPath $cfgPath -Raw -Encoding utf8 | ConvertFrom-Json

    $port  = [int]$cfg.port
    $token = [string]$cfg.token
    $bind  = [string]$cfg.bind_ip
    # 配置被手工篡改时端口可能越界，生成无效防火墙规则和监听地址。
    if ($port -lt 1 -or $port -gt 65535) { throw "http 端口非法: $port" }
    if (-not $token) { throw 'http token 不能为空' }
    if (-not $bind) { throw 'http bind_ip 不能为空' }
    # r.ps1 的 UNC 路径由主机侧按 guest_root_unc 下发；旧版本硬编码默认共享目录，
    # 用户改过共享路径时 @trigger@ 会找不到 r.ps1。旧配置缺失时仍回退默认值。
    $runnerPath = if ($cfg.PSObject.Properties['runner_path']) { [string]$cfg.runner_path } else { '' }
    if (-not $runnerPath) { $runnerPath = '\\vmware-host\Shared Folders\D\v\r.ps1' }
    # 客户机脚本执行上限由主机侧按 http.timeout 推导；旧配置缺失时回退 30s，
    # 避免单次卡死的脚本永久阻塞常驻服务。
    $execTimeout = if ($cfg.PSObject.Properties['exec_timeout']) { [int]$cfg.exec_timeout } else { 30 }
    # 主机侧 http.timeout 较小时会推导出 1~4 秒的上限；这里旧版硬钳到 5，
    # 会让客户机比主机晚超时，主机先 socket timeout 拿不到 124 退出码。
    if ($execTimeout -lt 1) { $execTimeout = 1 }
    $srcScript = Join-Path $srcRoot 'http_server.ps1'
    if (-not (Test-Path $srcScript)) { throw "缺少服务脚本: $srcScript" }

    # 1) 复制服务脚本到本地固定目录（不依赖共享盘/UNC 长期挂载）
    Copy-Item -LiteralPath $srcScript -Destination (Join-Path $LocalRoot 'http_server.ps1') -Force
    $localScript = Join-Path $LocalRoot 'http_server.ps1'
    L "服务脚本已复制到 $localScript"
    # 同时复制 r.ps1：@trigger@ 命令需要它扫描共享盘任务
    $srcRunner = Join-Path $srcRoot 'r.ps1'
    if (Test-Path $srcRunner) {
        Copy-Item -LiteralPath $srcRunner -Destination (Join-Path $LocalRoot 'r.ps1') -Force
        L "r.ps1 已复制到本地目录"
    }

    # 2) 防火墙放行（幂等）
    if (-not (Get-NetFirewallRule -DisplayName $TaskName -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -DisplayName $TaskName -Direction Inbound -Action Allow `
            -Protocol TCP -LocalPort $port -Profile Any | Out-Null
        L "防火墙规则已添加 port=$port"
    }

    # 3) 注册计划任务：SYSTEM 权限开机自启，崩溃后自动重启（幂等）
    # r.ps1 在共享盘上（_vmrun_direct 用 UNC 执行），@trigger@ 靠它扫描 in/run/out。
    # token 加引号：含空格的 token 原先会把计划任务参数切碎，服务永远鉴权失败。
    $argStr = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $localScript + '"' +
              ' -Port ' + $port +               ' -Token "' + $token + '" -BindIP "' + $bind + '"' +
              ' -RunnerPath "' + $runnerPath + '"' +
              ' -ExecTimeoutSec ' + $execTimeout
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $argStr -WorkingDirectory $LocalRoot
    $trigger = New-ScheduledTaskTrigger -AtStartup
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -RestartCount 3 `
        -RestartInterval (New-TimeSpan -Minutes 1)
    $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    }
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
        -Settings $settings -Principal $principal -Force | Out-Null
    L "计划任务已注册"

    # 4) 立即启动
    Start-ScheduledTask -TaskName $TaskName
    Start-Sleep -Seconds 3
    $state = (Get-ScheduledTask -TaskName $TaskName).State
    L "任务状态: $state"

    # 5) 探活：状态文件在本地目录
    $statusFile = Join-Path $LocalRoot 'http_status.txt'
    if (Test-Path $statusFile) {
        $st = (Get-Content -LiteralPath $statusFile -Raw).Trim()
        L "服务状态: $st"
        Write-Output "OK state=$state status=$st"
    } else {
        L "警告: 状态文件未生成"
        Write-Output "WARN state=$state no_status_file"
    }
} catch {
    $msg = "INSTALL_FAILED: $($_.Exception.Message)"
    L $msg
    Write-Output $msg
    exit 1
}
