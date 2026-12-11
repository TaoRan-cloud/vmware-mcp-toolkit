# http_server.ps1 — 客户机常驻 HTTP 执行通道（备用）
# 监听 http://<guest-ip>:8080/vmmcp/，POST body 为 PowerShell 脚本，回传 stdout + exitcode。
# 用途：direct(vmrun)/agent(共享盘)/VNC 任一通道卡死时，作为独立兜底通道。
# 鉴权：请求头 X-VMMCP-Token 必须匹配 config.json 的 http.token。
# 设计：单进程循环；每次请求独立执行，异常不影响后续；结果写 status 文件供宿主探活。

param(
    [int]$Port = 8080,
    [string]$Token = 'vmmcp-secret',
    [string]$BindIP = '192.168.<网段>.<客户机IP>',
    [string]$RunnerPath = ''   # r.ps1 的 UNC 路径（共享盘上），供 @trigger@ 扫描任务
)

$ErrorActionPreference = 'Continue'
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

Write-Log "START port=$Port bind=$BindIP"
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
        $resp = $ctx.Response

        # 鉴权
        $tok = $req.Headers['X-VMMCP-Token']
        if ($tok -ne $Token) {
            $bytes = [Text.Encoding]::UTF8.GetBytes('UNAUTHORIZED')
            $resp.StatusCode = 401
            $resp.ContentType = 'text/plain; charset=utf-8'
            $resp.ContentLength64 = $bytes.Length
            $resp.OutputStream.Write($bytes, 0, $bytes.Length)
            $resp.Close()
            Write-Log "REJECT 401 from $($req.RemoteEndPoint.Address)"
            continue
        }

        # 读取脚本体
        $reader = New-Object System.IO.StreamReader($req.InputStream, $req.ContentEncoding)
        $code = $reader.ReadToEnd()
        $reader.Close()

        # 执行：把 stdout/stderr 合并捕获，退出码通过末尾标记输出
        # 特殊命令 @trigger@：触发 r.ps1 扫描共享盘任务（与 direct/agent 通道语义一致，
        # 避免宿主 submit 的任务被重复执行）。
        $output = ''
        $exitCode = 0
        try {
            if ($code.Trim() -eq '@trigger@') {
                # 用安装时传入的共享盘 r.ps1（UNC 路径），它靠 $PSScriptRoot 定位 in/run/out
                $runner = if ($RunnerPath) { $RunnerPath } else { Join-Path $Root 'r.ps1' }
                if (-not (Test-Path -LiteralPath $runner)) { throw "找不到 r.ps1: $runner" }
                $output = (& $runner 2>&1 | Out-String)
            } else {
                $sb = [scriptblock]::Create($code)
                $output = (& $sb 2>&1 | Out-String)
                if (-not $?) { $exitCode = 1 }
            }
        } catch {
            $output += "ERROR: $($_.Exception.Message)`n"
            $exitCode = 1
        }

        # 响应体首行是退出码标记，其余是输出
        $payload = "VMMCP_EXIT=$exitCode`n" + $output
        $bytes = [Text.Encoding]::UTF8.GetBytes($payload)
        $resp.StatusCode = 200
        $resp.ContentType = 'text/plain; charset=utf-8'
        $resp.ContentLength64 = $bytes.Length
        $resp.OutputStream.Write($bytes, 0, $bytes.Length)
        $resp.Close()
        Write-Status "SERVED $(Get-Date -Format 'HH:mm:ss') exit=$exitCode"
    } catch {
        Write-Log "HANDLE_ERR: $($_.Exception.Message)"
        try { $ctx.Response.Close() } catch { }
    }
}

$listener.Stop()
$listener.Close()
Write-Log "STOPPED"
