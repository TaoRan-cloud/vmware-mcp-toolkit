# diag_agent.ps1 — 诊断 agent.ps1 能否被正常解析与执行
Write-Output ("agent.ps1 存在: " + (Test-Path 'Z:\D\v\agent.ps1'))
Write-Output ("r.ps1 存在    : " + (Test-Path 'Z:\D\v\r.ps1'))

foreach ($f in @('Z:\D\v\r.ps1', 'Z:\D\v\agent.ps1')) {
    try {
        $raw = Get-Content -Raw -LiteralPath $f
        $null = [scriptblock]::Create($raw)
        Write-Output ("PARSE OK   : " + $f)
    } catch {
        Write-Output ("PARSE FAIL : " + $f)
        Write-Output ("  原因: " + $_.Exception.Message)
    }
}

Write-Output ""
Write-Output "=== 试运行 agent.ps1 -Once ==="
try {
    & 'Z:\D\v\agent.ps1' -Once
    Write-Output "agent -Once 执行完成"
} catch {
    Write-Output ("agent -Once 抛错: " + $_.Exception.Message)
}

Write-Output ""
Write-Output "=== 标志文件 ==="
foreach ($n in @('agent.started', 'agent.lock', 'heartbeat.txt', 'agent.err')) {
    $p = Join-Path 'Z:\D\v' $n
    Write-Output ("  $n : " + (Test-Path $p))
}
