# mcp_relay.ps1 — 把客户机内监听 127.0.0.1 的 MCP 服务转发到虚拟网卡，供宿主机访问
#
# 典型场景：IDA 的 ida-mcp Nexus 监听 127.0.0.1:2513（仅 loopback），宿主机无法直连。
# 本脚本监听 0.0.0.0:<ListenPort>，把每个 TCP 连接的字节流【原样】转发到
# 127.0.0.1:<TargetPort>——不解析、不改写任何 MCP/HTTP 报文，Bearer 鉴权头透明穿过。
# 零第三方依赖，仅用 .NET System.Net.Sockets，PS 5.1 兼容。
#
# 启动（客户机内，经 vmctl mcpbridge start 自动完成）：
#   powershell -NoProfile -ExecutionPolicy Bypass -File Z:\D\v\mcp_relay.ps1 -ListenPort 25131 -TargetPort 2513 -BindIP 192.168.169.128

param(
    [int]$ListenPort = 25131,
    [int]$TargetPort = 2513,
    [string]$TargetHost = '127.0.0.1',
    [string]$BindIP = '0.0.0.0'
)

$ErrorActionPreference = 'Continue'
if ($ListenPort -lt 1 -or $ListenPort -gt 65535) { Write-Output 'ERR: ListenPort 越界'; exit 1 }
if ($TargetPort  -lt 1 -or $TargetPort  -gt 65535) { Write-Output 'ERR: TargetPort 越界'; exit 1 }

$Root = $PSScriptRoot
$StatusFile = Join-Path $Root 'mcp_relay_status.txt'
$LogFile    = Join-Path $Root 'mcp_relay.log'

function Write-Log($msg) {
    try { "$(Get-Date -Format 'o') $msg" | Out-File -LiteralPath $LogFile -Append -Encoding utf8 } catch { }
}
function Write-Status($msg) {
    try { "$(Get-Date -Format 'o') $msg" | Out-File -LiteralPath $StatusFile -Encoding utf8 } catch { }
}

$endpoint = [System.Net.IPAddress]::Parse($BindIP)
$listener = New-Object System.Net.Sockets.TcpListener($endpoint, $ListenPort)
try {
    $listener.Start()
    Write-Status "LISTENING ${BindIP}:${ListenPort} -> ${TargetHost}:${TargetPort}"
    Write-Log "START listen=${BindIP}:${ListenPort} target=${TargetHost}:${TargetPort}"
} catch {
    $err = "START_FAILED: $($_.Exception.Message)"
    Write-Status $err
    Write-Log $err
    exit 1
}

# 单个连接：双向异步泵字节流。任一方向 EOF/出错即关闭整条连接。
# 用 BeginRead/WaitAny，避免一侧阻塞把另一侧卡死（MCP 的 SSE 长连接会长时间无数据）。
function Relay-Connection([System.Net.Sockets.TcpClient]$client) {
    $up = $null
    try {
        $up = New-Object System.Net.Sockets.TcpClient
        $up.Connect($TargetHost, $TargetPort)
        $a = $client.GetStream()
        $b = $up.GetStream()
        $ba = New-Object byte[] 8192
        $bb = New-Object byte[] 8192
        $arA = $a.BeginRead($ba, 0, $ba.Length, $null, $null)
        $arB = $b.BeginRead($bb, 0, $bb.Length, $null, $null)
        $on = $true
        while ($on) {
            $idx = [System.Threading.WaitHandle]::WaitAny(@($arA.AsyncWaitHandle, $arB.AsyncWaitHandle))
            try {
                if ($idx -eq 0) {
                    $n = $a.EndRead($arA)
                    if ($n -le 0) { break }
                    $b.Write($ba, 0, $n); $b.Flush()
                    $arA = $a.BeginRead($ba, 0, $ba.Length, $null, $null)
                } elseif ($idx -eq 1) {
                    $n = $b.EndRead($arB)
                    if ($n -le 0) { break }
                    $a.Write($bb, 0, $n); $a.Flush()
                    $arB = $b.BeginRead($bb, 0, $bb.Length, $null, $null)
                } else {
                    break
                }
            } catch {
                Write-Log "RELAY_ERR: $($_.Exception.Message)"
                $on = $false
            }
        }
        Write-Log 'CONN_CLOSED'
    } catch {
        Write-Log "CONNECT_ERR: $($_.Exception.Message)"
    } finally {
        if ($up) { try { $up.Close() } catch { } }
        try { $client.Close() } catch { }
    }
}

# MCP 客户端通常是单条长连接；顺序处理即可，避免并发连接互相干扰。
while ($true) {
    try {
        $client = $listener.AcceptTcpClient()
    } catch {
        Write-Log "ACCEPT_ERR: $($_.Exception.Message)"
        Start-Sleep -Milliseconds 200
        continue
    }
    Write-Log ("CONN_ACCEPT from " + $client.Client.RemoteEndPoint)
    Relay-Connection $client
}
