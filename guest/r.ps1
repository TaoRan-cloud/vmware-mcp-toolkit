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
        # 退出码必须用 $LASTEXITCODE：管道后 $? 只反映 Out-File 是否成功，
        # 会把脚本里 exit N / throw / Write-Error 统统误判成 0。
        # 先捕获到变量再落盘，最后按 ErrorRecord / LASTEXITCODE 判定真实退出码。
        $global:LASTEXITCODE = $null
        $output = & $run *>&1
        $output | Out-File -LiteralPath $log -Append -Encoding utf8
        if ($null -ne $global:LASTEXITCODE) {
            try { $code = [int]$global:LASTEXITCODE } catch { $code = 1 }
        } elseif ($null -ne $output -and @($output | Where-Object {
            $_ -is [System.Management.Automation.ErrorRecord] }).Count -gt 0) {
            # 脚本无输出时 $output 为 $null，直接进管道会报"参数不能为 null"。
            $code = 1
        }
    } catch {
        ("ERROR: " + $_.Exception.Message) |
            Out-File -LiteralPath $log -Append -Encoding utf8
        $code = 1
    }

    "=== exit: $code | end: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" |
        Out-File -LiteralPath $log -Append -Encoding utf8

    # 先清理 run\ 里的脚本，再发布 .done：
    # 主机 submit() 会检查 run/<job>.ps1 是否存在来判断"任务仍在运行"。
    # 若先写 .done 主机就立即返回，此时同名 job 重新提交会被误判为"仍在运行"。
    Remove-Item -LiteralPath $run -Force -ErrorAction SilentlyContinue

    # 原子发布完成标记：主机 _read_result 见到 .done 就立刻读退出码。
    # 直接 Out-File 到 .done 会让它在"文件已创建但内容还没写完"的窗口被读到，
    # 空内容按 0 解析 → 把正在写的任务误判成"成功退出 0"。
    # 先写同目录 .tmp 再 Move-Item 覆盖，主机读到的 .done 必是完整内容。
    $doneTmp = $done + '.tmp'
    try {
        "$code" | Out-File -LiteralPath $doneTmp -Encoding utf8
        Move-Item -LiteralPath $doneTmp -Destination $done -Force -ErrorAction Stop
    } catch {
        # 原子发布失败时退回直接写，至少让任务完成（主机读空按 0，好过永远等不到）
        Remove-Item -LiteralPath $doneTmp -Force -ErrorAction SilentlyContinue
        "$code" | Out-File -LiteralPath $done -Encoding utf8
    }
}

# 记录"最近一次执行"，仅作参考。
# 注意：不要写 heartbeat.txt —— 那是代理专用的存活信号，
# 否则一次手动执行就会让主机误判"代理在运行"。
"$(Get-Date -Format 'o')" | Out-File -LiteralPath (Join-Path $Root 'lastrun.txt') -Encoding utf8
