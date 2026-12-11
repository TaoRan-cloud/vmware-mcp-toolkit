# r.ps1 — 客户机侧任务执行器（一次性扫描）
# 由 r.cmd 调用，也被 agent.ps1 循环调用。
# 目录约定（全部在共享盘上，主机可读写）：
#   <Root>\in\    主机投递的 *.ps1 任务
#   <Root>\run\   正在执行的任务（先搬过来，避免重复执行）
#   <Root>\out\   <job>.txt 输出 + <job>.done 完成标记（内容是退出码）
#   <Root>\heartbeat.txt  心跳，主机靠它的新鲜度判断代理是否活着

$ErrorActionPreference = 'Continue'

$Root   = $PSScriptRoot
$InDir  = Join-Path $Root 'in'
$RunDir = Join-Path $Root 'run'
$OutDir = Join-Path $Root 'out'

foreach ($d in @($InDir, $RunDir, $OutDir)) {
    if (-not (Test-Path -LiteralPath $d)) {
        New-Item -ItemType Directory -Path $d -Force | Out-Null
    }
}

$jobs = @()
try {
    $jobs = @(Get-ChildItem -LiteralPath $InDir -Filter *.ps1 -File -ErrorAction Stop | Sort-Object Name)
} catch { }

foreach ($job in $jobs) {
    $name = [IO.Path]::GetFileNameWithoutExtension($job.Name)
    $log  = Join-Path $OutDir ($name + '.txt')
    $done = Join-Path $OutDir ($name + '.done')
    # 保留 .ps1 后缀，否则 & 调用时 PowerShell 不认
    $run  = Join-Path $RunDir $job.Name

    # 抢占任务：搬到 run\ 失败说明别的实例正在处理
    try {
        Move-Item -LiteralPath $job.FullName -Destination $run -Force -ErrorAction Stop
    } catch {
        continue
    }

    "=== job: $name | start: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" |
        Out-File -LiteralPath $log -Encoding utf8

    $code = 0
    try {
        & $run *>&1 | Out-File -LiteralPath $log -Append -Encoding utf8
        if (-not $?) { $code = 1 }
    } catch {
        ("ERROR: " + $_.Exception.Message) |
            Out-File -LiteralPath $log -Append -Encoding utf8
        $code = 1
    }

    "=== exit: $code | end: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" |
        Out-File -LiteralPath $log -Append -Encoding utf8

    # 先写完成标记，主机看到 .done 才读 .txt
    "$code" | Out-File -LiteralPath $done -Encoding utf8
    Remove-Item -LiteralPath $run -Force -ErrorAction SilentlyContinue
}

# 记录"最近一次执行"，仅作参考。
# 注意：不要写 heartbeat.txt —— 那是代理专用的存活信号，
# 否则一次手动执行就会让主机误判"代理在运行"。
"$(Get-Date -Format 'o')" | Out-File -LiteralPath (Join-Path $Root 'lastrun.txt') -Encoding utf8
