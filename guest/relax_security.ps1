# relax_security.ps1 — 调试虚拟机一键取消防护（幂等，可回滚）
# 关闭项：Windows 防火墙（3 profile）、Defender 实时/云保护/SmartScreen、UAC、IE ESC。
# 每次执行会把原值备份到 C:\ProgramData\VMMCP\security_backup.json，供 restore 用。
# 参数 -Restore 可按备份还原。

param([switch]$Restore)

$ErrorActionPreference = 'Continue'
$Root = 'C:\ProgramData\VMMCP'
New-Item -ItemType Directory -Path $Root -Force | Out-Null
$BackupFile = Join-Path $Root 'security_backup.json'
$log = Join-Path $Root 'relax_security.log'
function L($m) { "$(Get-Date -Format 'o') $m" | Out-File -LiteralPath $log -Append -Encoding utf8 }

function Get-Val($path, $name) {
    try {
        $it = Get-ItemProperty -LiteralPath $path -Name $name -ErrorAction Stop
        return [string]$it.$name
    } catch { return $null }
}
function Set-Val($path, $name, $value, $type = 'DWord') {
    try {
        if (-not (Test-Path -LiteralPath $path)) { New-Item -Path $path -Force | Out-Null }
        New-ItemProperty -LiteralPath $path -Name $name -Value $value -PropertyType $type -Force | Out-Null
        return $true
    } catch { L "  SET_FAIL $path\$name : $($_.Exception.Message)"; return $false }
}

# ---------- 还原模式 ----------
if ($Restore) {
    L '=== RESTORE start ==='
    if (-not (Test-Path $BackupFile)) { Write-Output 'NO_BACKUP'; exit 1 }
    $b = Get-Content $BackupFile -Raw -Encoding utf8 | ConvertFrom-Json
    foreach ($fw in $b.firewall) {
        try { Set-NetFirewallProfile -Name $fw.Name -Enabled ([bool]$fw.Enabled) -ErrorAction Stop; L "  防火墙 $($fw.Name)=$($fw.Enabled)" } catch { }
    }
    foreach ($e in $b.registry) {
        if ($null -eq $e.Value) {
            Remove-ItemProperty -LiteralPath $e.Path -Name $e.Name -ErrorAction SilentlyContinue
        } else {
            Set-Val $e.Path $e.Name $e.Value $e.Type | Out-Null
        }
        L "  还原 $($e.Path)\$($e.Name)=$($e.Value)"
    }
    Write-Output 'RESTORED（部分设置如 UAC 需重启客户机生效）'
    exit 0
}

# ---------- 关闭模式（备份 + 关闭）----------
L '=== RELAX start ==='
$backup = @{ firewall = @(); registry = @() }

# 1) 防火墙三个 profile
Get-NetFirewallProfile | ForEach-Object {
    $backup.firewall += @{ Name = $_.Name; Enabled = [bool]$_.Enabled }
    try { Set-NetFirewallProfile -Name $_.Name -Enabled False -ErrorAction Stop; L "  防火墙 $($_.Name) -> OFF" }
    catch { L "  防火墙 $($_.Name) 失败: $($_.Exception.Message)" }
}

# 2) 注册表类防护项（路径, 名称, 关闭值）
$items = @(
    @{ P='HKLM:\SOFTWARE\Microsoft\Windows Defender'; N='DisableAntiSpyware'; V=1; T='DWord' },
    @{ P='HKLM:\SOFTWARE\Microsoft\Windows Defender\Real-Time Protection'; N='DisableRealtimeMonitoring'; V=1; T='DWord' },
    @{ P='HKLM:\SOFTWARE\Microsoft\Windows Defender\Real-Time Protection'; N='DisableBehaviorMonitoring'; V=1; T='DWord' },
    @{ P='HKLM:\SOFTWARE\Microsoft\Windows Defender\Real-Time Protection'; N='DisableOnAccessProtection'; V=1; T='DWord' },
    @{ P='HKLM:\SOFTWARE\Microsoft\Windows Defender\Cloud Protection'; N='DisableCloudProtection'; V=1; T='DWord' },
    @{ P='HKLM:\SOFTWARE\Policies\Microsoft\Windows\System'; N='EnableSmartScreen'; V=0; T='DWord' },
    @{ P='HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System'; N='EnableLUA'; V=0; T='DWord' },
    @{ P='HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System'; N='ConsentPromptBehaviorAdmin'; V=0; T='DWord' },
    @{ P='HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Internet Settings\ZoneMap'; N='IEHarden'; V=0; T='DWord' }
)
foreach ($it in $items) {
    $old = Get-Val $it.P $it.N
    $backup.registry += @{ Path=$it.P; Name=$it.N; Value=$old; Type=$it.T }
    if (Set-Val $it.P $it.N $it.V $it.T) { L "  $($it.N): $old -> $($it.V)" }
}

# IE ESC（管理员 + 用户），Server 上默认开，挡下载/脚本
foreach ($sid in @('Administrators','Users')) {
    $p = "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\IE ESC"
    $n = "DisableIEESC_$sid"
    $old = Get-Val $p $n
    $backup.registry += @{ Path=$p; Name=$n; Value=$old; Type='DWord' }
    Set-Val $p $n 1 'DWord' | Out-Null
    L "  IE ESC $sid -> OFF"
}

# 保存备份（原子发布：先写同目录 .tmp 再 Move-Item 覆盖，避免中途中断
# 留下半截 JSON —— restore 模式 ConvertFrom-Json 会静默得到空对象，
# 表现为"还原成功但什么都没还原"）
$bkTmp = "$BackupFile.tmp"
try {
    $backup | ConvertTo-Json -Depth 6 | Out-File -LiteralPath $bkTmp -Encoding utf8
    Move-Item -LiteralPath $bkTmp -Destination $BackupFile -Force
    L "备份已写入 $BackupFile"
} catch {
    Remove-Item -LiteralPath $bkTmp -Force -ErrorAction SilentlyContinue
    # 注意：走到这里防护设置已经被改过了，不能再回滚到"未改动"状态。
    # 明确告警并让用户可以从上面的详细日志/原值手工恢复，绝不能静默。
    L "严重：备份写入失败，restore 将无法自动还原！$($_.Exception.Message)"
    Write-Output "BACKUP_FAIL（请用日志中的原值手工恢复；restore 不可用）"
}

# 应用：停 Defender 服务（若存在）
foreach ($svc in @('WinDefend','WdNisSvc','SecurityHealthService')) {
    $s = Get-Service -Name $svc -ErrorAction SilentlyContinue
    if ($s) {
        try { Stop-Service -Name $svc -Force -ErrorAction SilentlyContinue; Set-Service -Name $svc -StartupType Disabled -ErrorAction Stop; L "  服务 $svc -> Disabled" }
        catch { L "  服务 $svc 失败: $($_.Exception.Message)" }
    }
}

$summary = "RELAXED firewall=OFF defender=OFF smartscreen=OFF uac=OFF ieesc=OFF backup=$BackupFile"
L $summary
Write-Output $summary
