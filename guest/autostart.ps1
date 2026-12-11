# autostart.ps1 — 开机/登录时自动拉起常驻代理（解决虚拟机重启后代理丢失的问题）
#
# 注册方式（主机侧）：python vmctl.py agent autostart
#   会在客户机 HKCU\...\Run 里写一条，登录时静默执行本脚本。
# 卸载方式（主机侧）：python vmctl.py agent noautostart
#
# 关键点：登录瞬间 Z:/D: 都未必就绪，所以先按候选路径轮询等待，再启动 agent.ps1。
#   候选顺序：
#     1) -Root 参数（主机按 config.json 的 share.guest_root_unc 传入，最可靠）
#     2) \\vmware-host\Shared Folders\D\v   （UNC，不依赖盘符映射）
#     3) D:\v                              （setup_tools.ps1 做的持久映射）
#     4) Z:\D\v                            （旧约定，网络盘）
# 日志写客户机本地 %APPDATA%，不依赖共享盘。

param([string]$Root = '')

$ErrorActionPreference = 'SilentlyContinue'

$LogDir = Join-Path $env:APPDATA 'vm-mcp'
if (-not (Test-Path -LiteralPath $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
}
$Log = Join-Path $LogDir 'autostart.log'
function Write-Log([string]$msg) {
    ("{0}  {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg) |
        Out-File -LiteralPath $Log -Append -Encoding utf8
}

Write-Log "autostart begin, waiting for share..."

$Candidates = @()
if ($Root) { $Candidates += $Root }
$Candidates += @(
    '\\vmware-host\Shared Folders\D\v',
    'D:\v',
    'Z:\D\v'
)

# 最多等 180 秒（每 3 秒一轮，逐候选试探），网络盘通常在几十秒内就绪
# 注意：候选盘符不存在时 Join-Path 会抛 DriveNotFoundException，所以一律用字符串拼接 + try。
$Found = $null
for ($i = 0; $i -lt 60; $i++) {
    foreach ($c in $Candidates) {
        if (-not $c) { continue }
        $probe = ($c.TrimEnd('\')) + '\agent.ps1'
        try {
            if (Test-Path -LiteralPath $probe -ErrorAction SilentlyContinue) {
                $Found = $c.TrimEnd('\')
                break
            }
        } catch { }
    }
    if ($Found) { break }
    Start-Sleep -Seconds 3
}

if (-not $Found) {
    Write-Log ("FAILED: agent.ps1 not reachable after 180s; tried: " + ($Candidates -join ' | '))
    exit 1
}

$Agent = $Found + '\agent.ps1'
$Hb = $Found + '\heartbeat.txt'
Write-Log "share ready: $Agent"

# 已有存活心跳就不重复拉起，避免多实例
if (Test-Path -LiteralPath $Hb) {
    $age = ((Get-Date) - (Get-Item -LiteralPath $Hb).LastWriteTime).TotalSeconds
    if ($age -lt 30) {
        Write-Log "agent already alive (heartbeat ${age}s), skip"
        exit 0
    }
}

# 清掉可能的残留停止标记，否则代理一起来就退出
$StopF = $Found + '\stop.flag'
if (Test-Path -LiteralPath $StopF) {
    Remove-Item -LiteralPath $StopF -Force -ErrorAction SilentlyContinue
}

Write-Log "starting agent from $Found ..."
try {
    Start-Process -FilePath 'powershell.exe' `
        -ArgumentList @('-NoProfile','-ExecutionPolicy','Bypass','-WindowStyle','Hidden','-File',"`"$Agent`"") `
        -WindowStyle Hidden | Out-Null
    Write-Log "agent process started"
} catch {
    Write-Log "FAILED to start agent: $($_.Exception.Message)"
    exit 1
}
