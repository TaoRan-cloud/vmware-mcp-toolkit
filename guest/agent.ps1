# agent.ps1 — 客户机常驻代理
# 装一次，之后主机只往共享盘投递任务文件，不再需要任何键盘交互。
# 停止方式：主机侧 vmctl agent stop（写 stop.flag），或删除 <Root>\stop.flag。
#
# 参数：
#   -IntervalSeconds  轮询间隔，默认 2 秒
#   -Once             只扫描一次就退出（诊断用）

param(
    [int]$IntervalSeconds = 2,
    [switch]$Once
)

$Root  = $PSScriptRoot
$ErrF  = Join-Path $Root 'agent.err'

# 顶层错误捕获：隐藏窗口里出错时，至少能在 agent.err 里看到原因
trap {
    ("AGENT FATAL @ $(Get-Date -Format 'o')`r`n" + ($_ | Out-String) + "`r`n" + $_.ScriptStackTrace) |
        Out-File -LiteralPath $ErrF -Append -Encoding utf8
    break
}

$StopF  = Join-Path $Root 'stop.flag'
$LockF  = Join-Path $Root 'agent.lock'
$RunPs1 = Join-Path $Root 'r.ps1'

# 单实例保护
if (Test-Path -LiteralPath $LockF) {
    $oldPid = Get-Content -LiteralPath $LockF -Raw -ErrorAction SilentlyContinue
    if ($oldPid) {
        $oldPid = $oldPid.Trim()
        if ($oldPid -and (Get-Process -Id $oldPid -ErrorAction SilentlyContinue)) {
            exit
        }
    }
}
$PID | Out-File -LiteralPath $LockF -Encoding utf8

# 清掉残留的停止标记
if (Test-Path -LiteralPath $StopF) {
    Remove-Item -LiteralPath $StopF -Force -ErrorAction SilentlyContinue
}

"$(Get-Date -Format 'o')" | Out-File -LiteralPath (Join-Path $Root 'agent.started') -Encoding utf8

while ($true) {
    try {
        & $RunPs1
    } catch {
        ("AGENT LOOP ERROR @ $(Get-Date -Format 'o')`r`n" + ($_ | Out-String)) |
            Out-File -LiteralPath $ErrF -Append -Encoding utf8
    }

    # 只有长期驻留的代理才写 heartbeat.txt（-Once 诊断模式不写，
    # 否则一次诊断就会让主机误判"代理在运行"）
    if (-not $Once) {
        "$(Get-Date -Format 'o')" | Out-File -LiteralPath (Join-Path $Root 'heartbeat.txt') -Encoding utf8
    }

    if ($Once) { break }
    if (Test-Path -LiteralPath $StopF) { break }
    Start-Sleep -Seconds $IntervalSeconds
}

if (-not $Once) {
    Remove-Item -LiteralPath $StopF -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath (Join-Path $Root 'agent.started') -Force -ErrorAction SilentlyContinue
}
Remove-Item -LiteralPath $LockF -Force -ErrorAction SilentlyContinue
