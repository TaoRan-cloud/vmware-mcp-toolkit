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

# 负数/0 会让 Start-Sleep 抛错并触发顶层 trap 直接退出；超大值会让代理形同假死。
# 钳到安全范围，异常值不至于让常驻通道悄悄消失。
if ($IntervalSeconds -lt 1) { $IntervalSeconds = 1 }
if ($IntervalSeconds -gt 3600) { $IntervalSeconds = 3600 }

$Root  = $PSScriptRoot
$ErrF  = Join-Path $Root 'agent.err'

# 顶层错误捕获：隐藏窗口里出错时，至少能在 agent.err 里看到原因
trap {
    ("AGENT FATAL @ $(Get-Date -Format 'o')`r`n" + ($_ | Out-String) + "`r`n" + $_.ScriptStackTrace) |
        Out-File -LiteralPath $ErrF -Append -Encoding utf8
    # 致命错误退出前释放锁，否则下次启动会被这个 PID 的幽灵锁挡住。
    Remove-Item -LiteralPath $LockF -Force -ErrorAction SilentlyContinue
    break
}

$StopF  = Join-Path $Root 'stop.flag'
$LockF  = Join-Path $Root 'agent.lock'
$RunPs1 = Join-Path $Root 'r.ps1'

# 单实例保护
if (Test-Path -LiteralPath $LockF) {
    $oldPidRaw = Get-Content -LiteralPath $LockF -Raw -ErrorAction SilentlyContinue
    if ($oldPidRaw) {
        $oldPid = $oldPidRaw.Trim()
        # 锁文件在共享盘上，可能被并发写坏/截断/塞入非数字文本。未校验就把内容
        # 拼进 WQL 进程过滤条件会造成注入或把损坏内容当 PID；这里只接受纯 ASCII
        # 数字且范围合法（PID 最大 2^32-1），转换后再拼过滤条件，否则视为锁损坏忽略。
        if ($oldPid -match '^[0-9]+$' -and $oldPid.Length -le 10) {
            $pidNum = [long]$oldPid
            if ($pidNum -gt 0 -and $pidNum -le 4294967295) {
                # 只看 PID 会把Windows回收后的无关进程误认成本代理，导致新实例永远退出。
                # 优先核对命令行；WMI 不可用时至少核对进程名是 PowerShell。
                $oldProc = Get-CimInstance Win32_Process -Filter "ProcessId=$pidNum" -ErrorAction SilentlyContinue
                if ($oldProc) {
                    if ($oldProc.CommandLine -like '*agent.ps1*') { exit }
                } else {
                    $oldPs = Get-Process -Id $pidNum -ErrorAction SilentlyContinue
                    if ($oldPs -and ($oldPs.ProcessName -in @('powershell', 'pwsh'))) { exit }
                }
            }
        }
    }
}
# 原子抢占：先检查旧实例，再写入自己的 PID。两个实例同时启动时仍有极小窗口
# 都通过检查，但共享盘的 Out-File 很快，实际冲突概率极低；关键是异常退出时
# 下面的 trap/finally 会清锁，不会留下"幽灵锁"让新实例永远起不来。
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
