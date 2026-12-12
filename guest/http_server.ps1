# http_server.ps1 — 客户机常驻 HTTP 执行通道（备用）
# 监听 http://<guest-ip>:8080/vmmcp/，POST body 为 PowerShell 脚本，回传 stdout + exitcode。
# 用途：direct(vmrun)/agent(共享盘)/VNC 任一通道卡死时，作为独立兜底通道。
# 鉴权：请求头 X-VMMCP-Token 必须匹配 config.json 的 http.token（大小写敏感）。
# 设计：单进程循环；每次请求独立子进程执行，异常/失控脚本不影响后续；结果写 status 文件供宿主探活。

param(
    [int]$Port = 8080,
    [string]$Token = 'vmmcp-secret',
    [string]$BindIP = '192.168.169.128',
    [string]$RunnerPath = '',   # r.ps1 的 UNC 路径（共享盘上），供 @trigger@ 扫描任务
    [int]$ExecTimeoutSec = 30,  # 单个脚本的执行上限，超时强杀；应略短于主机侧 http.timeout
    [int]$MaxBodyKB = 1024      # 单请求脚本体上限，避免超大 body 吃光客户机内存
)

$ErrorActionPreference = 'Continue'
# 参数边界：非法端口/超时/body 上限会让监听失败或失去保护意义，启动时就纠正。
if ($Port -lt 1 -or $Port -gt 65535) { $Port = 8080 }
if ($ExecTimeoutSec -lt 1 -or $ExecTimeoutSec -gt 86400) { $ExecTimeoutSec = 30 }
if ($MaxBodyKB -lt 1 -or $MaxBodyKB -gt 1048576) { $MaxBodyKB = 1024 }
$Root = $PSScriptRoot
$StatusFile = Join-Path $Root 'http_status.txt'
$LogFile    = Join-Path $Root 'http_server.log'

function Write-Log($msg) {
    try {
        "$(Get-Date -Format 'o') $msg" | Out-File -LiteralPath $LogFile -Append -Encoding utf8
    } catch { }
}
function Write-Status($msg) {
    try {
        "$(Get-Date -Format 'o') $msg" | Out-File -LiteralPath $StatusFile -Encoding utf8
    } catch { }
}
function Write-Response($ctx, [int]$status, [string]$text) {
    try {
        $bytes = [Text.Encoding]::UTF8.GetBytes($text)
        $resp = $ctx.Response
        $resp.StatusCode = $status
        $resp.ContentType = 'text/plain; charset=utf-8'
        $resp.ContentLength64 = $bytes.Length
        $resp.OutputStream.Write($bytes, 0, $bytes.Length)
        $resp.Close()
    } catch {
        Write-Log "RESPONSE_ERR: $($_.Exception.Message)"
    }
}

# 用独立子进程执行脚本并返回 {code, output}。
# 不能直接 & { ... }：scriptblock 里的 `exit N` 会终止整个常驻服务（本机 5.1 实测）。
# 也不读父进程的 $LASTEXITCODE / 管道后的 $?：后者只反映 Out-File，会把失败误判为成功；
# 子进程的 ExitCode 才是脚本真实退出码。
function Invoke-PSFile([string]$file, [int]$timeoutSec) {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = 'powershell.exe'
    $psi.Arguments = '-NoProfile -ExecutionPolicy Bypass -File "' + $file + '"'
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true

    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $psi
    try {
        $proc.Start() | Out-Null
        # 必须异步排空两个管道，否则输出稍多就会把子进程写阻塞在管道上。
        $stdoutTask = $proc.StandardOutput.ReadToEndAsync()
        $stderrTask = $proc.StandardError.ReadToEndAsync()
        $waitMs = [Math]::Max(1000, $timeoutSec * 1000)
        if (-not $proc.WaitForExit($waitMs)) {
            try { $proc.Kill() } catch { }
            $proc.WaitForExit(5000) | Out-Null
            return @{ code = 124; output = "ERROR: 脚本执行超过 ${timeoutSec}s，已强制终止。可增大 http.timeout 或调大 ExecTimeoutSec。`n" }
        }
        return @{ code = $proc.ExitCode; output = ($stdoutTask.Result + $stderrTask.Result) }
    } catch {
        return @{ code = 1; output = "ERROR: $($_.Exception.Message)`n" }
    } finally {
        $proc.Dispose()
    }
}

Write-Log "START port=$Port bind=$BindIP exec_timeout=$ExecTimeoutSec max_body_kb=$MaxBodyKB"
$prefix = "http://${BindIP}:${Port}/vmmcp/"
$listener = $null
try {
    $listener = New-Object System.Net.HttpListener
    $listener.Prefixes.Add($prefix)
    $listener.Start()
    Write-Status "LISTENING $prefix"
    Write-Log "LISTENING $prefix"
} catch {
    $err = "START_FAILED: $($_.Exception.Message)"
    Write-Status $err
    Write-Log $err
    exit 1
}

# 主循环：处理请求，异常不影响服务
while ($listener.IsListening) {
    try {
        $ctx = $listener.GetContext()
    } catch {
        Write-Log "GETCONTEXT_ERR: $($_.Exception.Message)"
        Start-Sleep -Milliseconds 300
        continue
    }

    try {
        $req = $ctx.Request
        # 鉴权：用序数比较，避免 PowerShell 默认的 -ne 大小写不敏感导致弱口令碰撞
        $tok = $req.Headers['X-VMMCP-Token']
        if ($null -eq $tok -or -not [string]::Equals($tok, $Token, [StringComparison]::Ordinal)) {
            Write-Response $ctx 401 'UNAUTHORIZED'
            Write-Log "REJECT 401 from $($req.RemoteEndPoint.Address)"
            continue
        }

        # GET 是轻量探活：宿主 http_alive() 用它，不应触发一次空脚本执行。
        if ($req.HttpMethod -eq 'GET') {
            Write-Response $ctx 200 "VMMCP_OK vmmcp/$Port"
            continue
        }
        if ($req.HttpMethod -ne 'POST') {
            Write-Response $ctx 405 '只接受 GET（探活）或 POST（执行脚本）'
            continue
        }

        $limitBytes = [Math]::Max(1024, $MaxBodyKB) * 1024
        if ($req.ContentLength64 -gt $limitBytes) {
            Write-Response $ctx 413 "脚本体超过 ${MaxBodyKB} KB 上限，请拆分或用 vm_put 上传文件"
            continue
        }

        # 流式读 body 并设上限：不能盲用 ReadToEnd()，否则客户端持续发送就能
        # 把常驻服务的内存吃光，且卡住后续所有请求。
        $code = ''
        $tooLarge = $false
        $ms = New-Object System.IO.MemoryStream
        $buf = New-Object byte[] 8192
        try {
            while (($n = $req.InputStream.Read($buf, 0, $buf.Length)) -gt 0) {
                if (($ms.Length + $n) -gt $limitBytes) {
                    $tooLarge = $true
                    break
                }
                $ms.Write($buf, 0, $n)
            }
            if (-not $tooLarge) {
                $code = [Text.Encoding]::UTF8.GetString($ms.ToArray())
            }
        } finally {
            $ms.Dispose()
        }
        if ($tooLarge) {
            Write-Response $ctx 413 "脚本体超过 ${MaxBodyKB} KB 上限，请拆分或用 vm_put 上传文件"
            continue
        }

        # 特殊命令 @trigger@：触发 r.ps1 扫描共享盘任务（与 direct/agent 通道语义一致，
        # 避免宿主 submit 的任务被重复执行）。走同一个子进程执行器，防止 r.ps1 里的
        # exit 或长时间卡死打断/阻塞常驻服务。
        $tmpScript = $null
        try {
            if ($code.Trim() -eq '@trigger@') {
                $runner = if ($RunnerPath) { $RunnerPath } else { Join-Path $Root 'r.ps1' }
                if (-not (Test-Path -LiteralPath $runner)) { throw "找不到 r.ps1: $runner" }
                $res = Invoke-PSFile $runner $ExecTimeoutSec
            } else {
                $tmpScript = Join-Path ([IO.Path]::GetTempPath()) (
                    'vmmcp_exec_' + [guid]::NewGuid().ToString('N') + '.ps1')
                Set-Content -LiteralPath $tmpScript -Value $code -Encoding utf8
                $res = Invoke-PSFile $tmpScript $ExecTimeoutSec
            }
            $output = $res.output
            $exitCode = [int]$res.code
        } catch {
            $output = "ERROR: $($_.Exception.Message)`n"
            $exitCode = 1
        } finally {
            if ($tmpScript) { Remove-Item -LiteralPath $tmpScript -Force -ErrorAction SilentlyContinue }
        }

        # 响应体首行是退出码标记，其余是输出
        $payload = "VMMCP_EXIT=$exitCode`n" + $output
        Write-Response $ctx 200 $payload
        Write-Status "SERVED $(Get-Date -Format 'HH:mm:ss') exit=$exitCode"
    } catch {
        Write-Log "HANDLE_ERR: $($_.Exception.Message)"
        try { $ctx.Response.Close() } catch { }
    }
}

$listener.Stop()
$listener.Close()
Write-Log "STOPPED"
