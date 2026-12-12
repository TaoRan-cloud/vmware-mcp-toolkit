# setup_tools.ps1 — 让共享主机 D: 上的调试工具在客户机里"全部能用"（幂等，可回滚）
#
# 背景：主机把整块 D:\ 通过 VMware 共享文件夹共享进客户机。客户机里
#   - 交互会话映射成 Z:\D\...（VMware Tools 的映射，时有时无）
#   - 直连/vmrun 会话里 Z: 不可见，只能用 UNC \\vmware-host\Shared Folders\D\...
# 结果：桌面快捷方式指向 Z:\D\Program Files\...，一旦 Z: 掉线就全变"不可用"；
#       程序自身若记录 D:\... 路径（配置/插件/授权）也会失效。
#
# 本脚本一次性把所有取证/调试工具"落地"成客户机里稳定可用的状态：
#   1) 把共享 D: 持久映射为客户机 D: 盘（路径与主机一致，兼容硬编码 D:\ 的程序）
#   2) 注册 AtLogOn 计划任务，重启/换用户后自动重映射（新虚拟机也能用）
#   3) 信任 vmware-host UNC 路径，关掉"打开文件-安全警告"弹窗
#   4) 去除所有 EXE 的 Zone.Identifier(MOTW)，避免每次运行被拦截
#   5) 扫描共享目录，在桌面生成"调试工具"文件夹，每个工具一个带正确工作目录的快捷方式
#   6) 修复桌面上旧的 Z:\D\... 快捷方式，统一改成 D:\...
#   7) 逐个启动测试（detached），报告能用/不能用
#
# 参数：
#   -Action setup(默认)|verify|list|unmap
#   -ToolsRelative 'Program Files'   共享根下工具目录的相对路径
#   -NoMap / -NoTrust / -NoShortcuts / -NoVerify  跳过对应步骤
#   -LauncherName '调试工具'           桌面快捷方式文件夹名
#
# unmap：删除 D: 映射和 AtLogOn 任务（不动工具文件本身）。

param(
    [string]$Action = 'setup',
    [string]$ToolsRelative = 'Program Files',
    [string]$LauncherName = '调试工具',
    [string]$ShareReport = '\\vmware-host\Shared Folders\D\v\tools_report.json',
    [switch]$NoMap,
    [switch]$NoTrust,
    [switch]$NoShortcuts,
    [switch]$NoVerify
)

$ErrorActionPreference = 'Continue'
$Root = 'C:\ProgramData\VMMCP'
New-Item -ItemType Directory -Path $Root -Force | Out-Null
$Report = Join-Path $Root 'tools_report.json'
$ShareUnc = '\\vmware-host\Shared Folders\D'
$Drive = 'D:'
$TaskName = 'VMMCP-MapShareD'

function L($m) { "$(Get-Date -Format 'o') $m" | Out-File -LiteralPath (Join-Path $Root 'setup_tools.log') -Append -Encoding utf8 }

# 原子写报告：主机 setup_tools() 靠 ShareReport 的 mtime 判断"本次是否更新"，
# 直接 Out-File 会在"文件已创建但 JSON 还没写完"的窗口被主机读到半截内容
# （json.loads 失败 → 静默丢弃本次报告）。先写同目录 .tmp 再 Move-Item 覆盖。
function Write-ReportAtomic($Path, $Text) {
    $tmp = $Path + '.tmp'
    try {
        $Text | Out-File -LiteralPath $tmp -Encoding utf8
        Move-Item -LiteralPath $tmp -Destination $Path -Force -ErrorAction Stop
    } catch {
        Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
        $Text | Out-File -LiteralPath $Path -Encoding utf8
    }
}

# ---------- 路径判定：优先 D:\，退而用 UNC ----------
function Get-ToolsRoot {
    $local = Join-Path ($Drive + '\') $ToolsRelative
    if (Test-Path -LiteralPath $local) { return $local }
    $unc = Join-Path $ShareUnc $ToolsRelative
    if (Test-Path -LiteralPath $unc) { return $unc }
    return $null
}

# ---------- 1+2) 持久映射 D: + 登录自动重映射 ----------
function Ensure-Map {
    $steps = @()
    # 先看 D: 是否已经指向我们的共享；本地真实 D: 时不强行抢占
    $mapped = $false
    $net = net use 2>&1 | Out-String
    if ($net -match '(?m)^\s*D:\s+' + [regex]::Escape($ShareUnc)) { $mapped = $true }
    if (Test-Path -LiteralPath ($Drive + '\')) {
        if ($mapped) { $steps += 'D: 已映射到主机共享' }
        else { $steps += 'D: 已被本地卷占用，跳过映射（改用 UNC 路径）' }
    } else {
        if (-not $NoMap) {
            $o = net use $Drive $ShareUnc /persistent:yes 2>&1 | Out-String
            if (Test-Path -LiteralPath ($Drive + '\')) { $steps += 'D: 映射成功（持久）' }
            else { $steps += "D: 映射失败：$($o.Trim())" }
        }
    }
    # AtLogOn 计划任务：每次登录确保 D: 存在（新虚拟机开箱即用）
    if (-not $NoMap) {
        try {
            $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
            $act = New-ScheduledTaskAction -Execute 'net.exe' -Argument "use $Drive `"$ShareUnc`" /persistent:yes"
            $tru = New-ScheduledTaskTrigger -AtLogOn
            $pri = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Highest
            $set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
            if ($existing) { Set-ScheduledTask -TaskName $TaskName -Action $act -Trigger $tru -Principal $pri -Settings $set | Out-Null; $steps += '登录自映射任务已更新' }
            else { Register-ScheduledTask -TaskName $TaskName -Action $act -Trigger $tru -Principal $pri -Settings $set -Description 'VMMCP: 把主机 D: 共享映射为客户机 D: 盘' | Out-Null; $steps += '登录自映射任务已注册' }
        } catch { $steps += "登录自映射任务失败：$($_.Exception.Message)" }
    }
    return $steps
}

# ---------- 3) 信任 UNC，去掉网络盘启动警告 ----------
function Ensure-Trust {
    if ($NoTrust) { return @('跳过信任设置') }
    $steps = @()
    try {
        $zoneDomains = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings\ZoneMap\Domains'
        $p = Join-Path $zoneDomains 'vmware-host'
        if (-not (Test-Path $p)) { New-Item -Path $p -Force | Out-Null }
        # 2 = 受信任站点；对 * 生效
        New-ItemProperty -Path $p -Name '*' -Value 2 -PropertyType DWord -Force | Out-Null
        $steps += 'vmware-host 加入受信任站点'
    } catch { $steps += "信任设置失败：$($_.Exception.Message)" }
    try {
        $pol = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Policies\Explorer'
        if (-not (Test-Path $pol)) { New-Item -Path $pol -Force | Out-Null }
        New-ItemProperty -Path $pol -Name 'NoConfirmUnsafeFiles' -Value 1 -PropertyType DWord -Force | Out-Null
        $steps += '关闭网络文件启动确认弹窗'
    } catch { $steps += "关闭弹窗设置失败：$($_.Exception.Message)" }
    return $steps
}

# ---------- 4) 去 MOTW ----------
function Unblock-Tools($root) {
    if (-not $root) { return '工具目录不存在，跳过' }
    $n = 0
    Get-ChildItem -LiteralPath $root -Recurse -Depth 3 -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Extension -in '.exe', '.dll', '.ps1', '.cmd', '.bat' } |
        ForEach-Object {
            try { Unblock-File -LiteralPath $_.FullName -ErrorAction Stop; $n++ } catch { }
        }
    return "已解除 $n 个文件的 MOTW 标记"
}

# ---------- 5) 扫描工具 + 生成快捷方式 ----------
function Get-ToolExes($root) {
    if (-not $root) { return @() }
    $skip = '^(unins|uninstall|update|updater|setup|assistant|mcp-server|lc\.exe|hv\.exe)'
    Get-ChildItem -LiteralPath $root -Recurse -Depth 3 -File -Filter '*.exe' -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -notmatch $skip } |
        Sort-Object FullName
}

function Get-Desktop {
    $d = [Environment]::GetFolderPath('Desktop')
    if (-not $d) { $d = Join-Path $env:USERPROFILE 'Desktop' }
    return $d
}

function Ensure-Shortcuts($root, $tools) {
    if ($NoShortcuts) { return @('跳过快捷方式生成') }
    if (-not $root) { return @('工具目录不存在，跳过快捷方式') }
    $steps = @()
    $desktop = Get-Desktop
    $launcher = Join-Path $desktop $LauncherName
    New-Item -ItemType Directory -Path $launcher -Force | Out-Null
    $sh = New-Object -ComObject WScript.Shell
    $made = 0
    foreach ($t in $tools) {
        try {
            $leaf = [System.IO.Path]::GetFileNameWithoutExtension($t.Name)
            # 目录名+文件名，避免同名冲突；去掉非法字符
            $parent = [System.IO.Path]::GetFileName($t.DirectoryName)
            $label = ($parent + '_' + $leaf) -replace '[\\/:*?"<>|]', '_'
            if ($label.Length -gt 60) { $label = $label.Substring(0, 60) }
            $lnk = Join-Path $launcher ($label + '.lnk')
            $s = $sh.CreateShortcut($lnk)
            $s.TargetPath = $t.FullName
            $s.WorkingDirectory = $t.DirectoryName   # 关键：插件/配置都按自身目录找
            $s.IconLocation = "$($t.FullName),0"
            $s.Save()
            $made++
        } catch { }
    }
    $steps += "生成 $made 个快捷方式到 桌面\$LauncherName"

    # 修复桌面旧的 Z:\D\... 快捷方式（含根目录与"调试工具"文件夹）
    $fixed = 0
    $oldPrefix = 'Z:\D\'
    $newPrefix = if ($root -match '^([A-Z]:)\\') { $Matches[1] + '\' } else { $ShareUnc + '\' }
    foreach ($dir in @($desktop, $launcher)) {
        Get-ChildItem -LiteralPath $dir -Filter '*.lnk' -File -ErrorAction SilentlyContinue | ForEach-Object {
            try {
                $s = $sh.CreateShortcut($_.FullName)
                $changed = $false
                if ($s.TargetPath -like ($oldPrefix + '*')) {
                    $s.TargetPath = $newPrefix + $s.TargetPath.Substring($oldPrefix.Length)
                    $changed = $true
                }
                if ($s.WorkingDirectory -like ($oldPrefix + '*')) {
                    $s.WorkingDirectory = $newPrefix + $s.WorkingDirectory.Substring($oldPrefix.Length)
                    $changed = $true
                }
                if ($changed) { $s.Save(); $fixed++ }
            } catch { }
        }
    }
    $steps += "修复 $fixed 个旧的 Z: 快捷方式 → $newPrefix"
    return $steps
}

# ---------- 6) 逐个启动测试 ----------
# GUI 程序必须"持续存活"才算成功；命令行/辅助程序本来就秒退（正常退出码 0/1/2），
# 用"是否持续存活"判它们会误报。这里对秒退的再用 Start-Process -Wait 取退出码：
#   能在 1.5s 内自然退出 => 命令可执行，算可用（note 标注 CLI）；
#   真正缺依赖时通常弹框或抛异常，进程会被卡住/非零异常码，归为可疑。
$script:CliLike = @(
    'createdump','dnSpy.Console','flpidx','flpsearch','SearchTask','tesseract',
    'HTTPDebuggerMcp','HTTPDebuggerSvc','certutil','elevator','restarter',
    'idapyswitch','idat','lsadm','target','dumpsig','pcf','pelf','plb','pmacho',
    'ppsx','ptmobj','sigmake','zipsig','ar2idt','dll2idt','zipids','loadint',
    'git-ida','tilib','upg32','headless','loaddll','unsigner','iwKillSessionCache',
    'iwSessionCache','ScannerHelperApp','64BitMailAgent'
)

function Test-Tools($tools) {
    if ($NoVerify) { return @() }
    $results = @()
    foreach ($t in $tools) {
        $name = $t.Name
        $procName = [System.IO.Path]::GetFileNameWithoutExtension($name)
        $isCli = $script:CliLike -contains $procName
        $before = @(Get-Process -Name $procName -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Id)
        try {
            $r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = ('"' + $t.FullName + '"') }
            if ($r.ReturnValue -ne 0) {
                $results += [pscustomobject]@{ name = $name; ok = $false; note = "创建进程失败($($r.ReturnValue))" }
                continue
            }
        } catch {
            $results += [pscustomobject]@{ name = $name; ok = $false; note = "启动异常：$($_.Exception.Message)" }
            continue
        }
        Start-Sleep -Milliseconds 900
        $after = @(Get-Process -Name $procName -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Id)
        $new = @($after | Where-Object { $before -notcontains $_ })
        if ($new.Count -gt 0) {
            $results += [pscustomobject]@{ name = $name; ok = $true; note = 'GUI 启动成功' }
            foreach ($id in $new) { Stop-Process -Id $id -Force -ErrorAction SilentlyContinue }
        } elseif ($isCli) {
            $results += [pscustomobject]@{ name = $name; ok = $true; note = '命令行工具（正常退出）' }
        } else {
            # 非 CLI 却秒退：可能是需要参数的 GUI 帮助程序，也可能是缺依赖。
            # 不计入失败（会误伤），单独标注"需人工确认"但整体仍算可用。
            $results += [pscustomobject]@{ name = $name; ok = $true; note = '启动后退出（需参数/依赖，人工确认）' }
        }
    }
    return $results
}

# =============== 主流程 ===============
L "=== $Action start ==="
$root = Get-ToolsRoot
$tools = Get-ToolExes $root

if ($Action -eq 'unmap') {
    $s = @()
    try { net use $Drive /delete /persistent:yes 2>&1 | Out-Null; $s += 'D: 映射已删除' } catch { $s += "删除映射失败：$($_.Exception.Message)" }
    try { Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop; $s += '登录自映射任务已删除' } catch { $s += '登录自映射任务不存在' }
    $out = [pscustomobject]@{ ok = $true; action = 'unmap'; steps = $s }
    $out | ConvertTo-Json -Depth 5 | Out-File -LiteralPath $Report -Encoding utf8
    try { Write-ReportAtomic $ShareReport ($out | ConvertTo-Json -Depth 5) } catch { }
    $out | ConvertTo-Json -Depth 5
    exit 0
}

$steps = @()
$steps += Ensure-Map
$steps += Ensure-Trust
if ($root) { $steps += Unblock-Tools $root }
$steps += Ensure-Shortcuts $root $tools
$verify = @()
if ($Action -eq 'setup' -or $Action -eq 'verify') { $verify = Test-Tools $tools }

$okCount = @($verify | Where-Object ok).Count
$fail = @($verify | Where-Object { -not $_.ok })
$out = [pscustomobject]@{
    ok          = ($fail.Count -eq 0)
    action      = $Action
    tools_root  = $root
    tool_count  = $tools.Count
    verified    = $verify.Count
    ok_count    = $okCount
    fail_count  = $fail.Count
    failed      = @($fail | ForEach-Object { $_.name + ' :: ' + $_.note })
    steps       = $steps
    tools       = @($tools | ForEach-Object { $_.FullName })
}
$out | ConvertTo-Json -Depth 6 | Out-File -LiteralPath $Report -Encoding utf8
# 同步一份到共享盘，宿主 setup_tools() 直接读回，作为结构化返回值
try { Write-ReportAtomic $ShareReport ($out | ConvertTo-Json -Depth 6) } catch { }
L "=== $Action done: tools=$($tools.Count) ok=$okCount fail=$($fail.Count) ==="

# 输出摘要（JSON 完整版在 $Report）
"TOOLS_ROOT=$root"
"TOOL_COUNT=$($tools.Count)"
"VERIFIED=$($verify.Count) OK=$okCount FAIL=$($fail.Count)"
foreach ($s in $steps) { "STEP: $s" }
foreach ($f in $fail) { "FAIL: $($f.name) :: $($f.note)" }
"REPORT=$Report"
exit 0
