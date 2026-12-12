# -*- coding: utf-8 -*-
"""
vmtunnel.py — 把客户机内 127.0.0.1 上的 MCP 服务转发到宿主机（零第三方依赖）

场景：IDA 的 ida-mcp Nexus 在客户机里监听 http://127.0.0.1:2513。该地址是
loopback，宿主机无法直接连接；客户机虚拟网卡 IP（如 192.168.169.128）宿主机
可达。本模块：

  1) 部署并启动 guest/mcp_relay.ps1 —— 在客户机内把 0.0.0.0:<listen_port> 的
     TCP 连接【原样字节流】转发到 127.0.0.1:<target_port>，不解析 MCP/HTTP，
     Bearer 鉴权头透明穿过；
  2) 在宿主机提供本地 TCP 监听（默认 127.0.0.1），把连进来的客户端透明转发到
     客户机 relay，从而让 WorkBuddy/任意 MCP 客户端像连本地服务一样连到
     客户机里的 IDA MCP。

设计约束（与 vmcore 一致）：零第三方依赖、复用 VM 通道、所有输出脱敏、
端口/主机严格校验、不把 token 写进日志或返回值。
"""

from __future__ import annotations

import re
import socket
import threading
import time

from vmcore import VM, VMError, _brief

# 配置默认值
TUNNEL_DEFAULTS = {
    "target_host": "127.0.0.1",
    "target_port": 2513,
    "listen_port": 25131,     # 客户机 relay 监听端口
    "local_port": 25131,      # 宿主机本地监听端口
    "local_host": "127.0.0.1",
    "guest_host": "",          # 留空则从 config.guest_ip 自动取
    "bind_ip": "0.0.0.0",      # relay 在客户机的绑定地址
}
_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,253}$")


class TunnelError(VMError):
    """隧道领域错误，继承 VMError 以便 MCP/CLI 既有错误处理直接复用。"""


def _port(value, what: str) -> int:
    if isinstance(value, bool):
        raise TunnelError(f"{what} 必须是端口整数：{value!r}")
    # 非整数 float 必须拒绝，不能静默截断：2513.9 -> 2513 会连错端口。
    # 与 vmcore._safe_port / vmware_ext._as_int_exact 的严格口径保持一致。
    # NaN/inf 的 is_integer() 为 False，也在此一并拦下。
    if isinstance(value, float) and not value.is_integer():
        raise TunnelError(f"{what} 必须是整数，不能是小数：{value!r}")
    if isinstance(value, str) and not re.fullmatch(r"[0-9]+", value.strip()):
        raise TunnelError(f"{what} 必须是端口整数：{value!r}")
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        raise TunnelError(f"{what} 必须是端口整数：{value!r}")
    if not 1 <= n <= 65535:
        raise TunnelError(f"{what} 必须在 1~65535：{n}")
    return n


def _host(value, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TunnelError(f"{what} 不能为空")
    v = value.strip()
    if not _HOST_RE.fullmatch(v):
        raise TunnelError(f"{what} 只能包含字母/数字/点/连字符：{_brief(value)}")
    return v


def normalize_tunnel_config(raw=None, cfg=None) -> dict:
    """合并 config.mcp_tunnel 与默认值并严格校验；不修改传入对象。"""
    src = raw if isinstance(raw, dict) else (
        cfg.get("mcp_tunnel") if isinstance(cfg, dict) else None) or {}
    out = dict(TUNNEL_DEFAULTS)
    for k in ("target_host", "local_host", "bind_ip"):
        if k in src:
            out[k] = _host(src[k], f"mcp_tunnel.{k}")
    for k in ("target_port", "listen_port", "local_port"):
        if k in src:
            out[k] = _port(src[k], f"mcp_tunnel.{k}")
    if "guest_host" in src and src["guest_host"] not in (None, ""):
        out["guest_host"] = _host(src["guest_host"], "mcp_tunnel.guest_host")
    # 宿主机回环保护：local_host 默认且应始终保持 loopback，除非显式配 0.0.0.0
    return out


class McpTunnel:
    """管理一条 guest↔host 的 MCP TCP 转发隧道。"""

    def __init__(self, vm: VM, config=None):
        if not isinstance(vm, VM):
            raise TunnelError("McpTunnel 需要一个 VM 实例")
        self.vm = vm
        self.cfg = normalize_tunnel_config(config, vm.cfg)
        self._server = None
        self._thread = None
        self._stop = threading.Event()

    def _guest_host(self) -> str:
        """客户机 IP：显式配置 > config.guest_ip > 报错。"""
        h = self.cfg.get("guest_host") or self.vm.cfg.get("guest_ip")
        if not h:
            raise TunnelError("未配置 guest_ip：请在 config.json 设置 guest_ip "
                              "或 mcp_tunnel.guest_host")
        return _host(str(h), "guest_ip")

    def _relay_script_remote(self) -> str:
        """relay 脚本在客户机里的路径（走 UNC，不依赖 Z: 映射）。"""
        share = self.vm.cfg.get("share") or {}
        unc = share.get("guest_root_unc")
        return f"{unc}\\mcp_relay.ps1" if unc else ""

    def discover(self, timeout: float = 60) -> dict:
        """发现客户机内 IDA Nexus 正在监听的动态端口。

        新版 ida-mcp（Nexus）不再用固定 2513，而是每次启动分配动态端口，并把
        实例记录写到 %APPDATA%\\Hex-Rays\\IDA Pro\\nexus\\instances\\*.json。
        本方法读取这些记录，返回当前活跃实例（按 started_at 取最新）的 port /
        pid / idb_path，供 start(--target-port) 使用。绝不返回 token。
        """
        script = (
            "$dir = Join-Path $env:APPDATA 'Hex-Rays\\IDA Pro\\nexus\\instances'\n"
            "$items = @()\n"
            "if (Test-Path -LiteralPath $dir) {\n"
            "  Get-ChildItem -LiteralPath $dir -Filter '*.json' -ErrorAction SilentlyContinue | ForEach-Object {\n"
            "    try {\n"
            "      $j = Get-Content -LiteralPath $_.FullName -Raw -ErrorAction Stop | ConvertFrom-Json\n"
            "      if ($j.port -and $j.pid) {\n"
            "        $items += [pscustomobject]@{\n"
            "          port = [int]$j.port; pid = [int]$j.pid\n"
            "          idb = [string]$j.idb_path; started = [double]$j.started_at\n"
            "        }\n"
            "      }\n"
            "    } catch {}\n"
            "  }\n"
            "}\n"
            "if ($items.Count -eq 0) { Write-Output 'NO_INSTANCE'; exit 0 }\n"
            "$top = $items | Sort-Object started -Descending | Select-Object -First 1\n"
            "Write-Output ('PORT=' + $top.port)\n"
            "Write-Output ('PID=' + $top.pid)\n"
            "Write-Output ('IDB=' + $top.idb)\n"
        )
        r = self.vm.run(script, timeout=timeout)
        out = self.vm._strip_markers(r.get("output", ""))
        if "NO_INSTANCE" in out:
            return {"ok": False, "instances": 0,
                    "hint": "客户机未发现 IDA Nexus 实例：请先在客户机打开 IDA 并加载 "
                            "ida-mcp 插件（扩展管理器里的 Hex-Rays MCP），打开一个数据库。"}
        # 用 [0-9] 而非 \d：\d 匹配全角/阿拉伯数字，PID 会被 int() 静默转成
        # 正常数值（与项目 ASCII-only 策略冲突）；PORT 下游 _port() 虽会拒绝
        # 全角，但在正则层就挡住可保持口径一致。
        m_port = re.search(r"^PORT=([0-9]+)$", out, re.M)
        m_pid = re.search(r"^PID=([0-9]+)$", out, re.M)
        m_idb = re.search(r"^IDB=(.*)$", out, re.M)
        if not m_port:
            return {"ok": False, "instances": 0,
                    "hint": "读取到 Nexus 实例但无法解析端口；输出：" + _brief(out.strip())}
        try:
            port = _port(m_port.group(1), "nexus.port")
        except TunnelError as e:
            return {"ok": False, "instances": out.count("PORT="),
                    "hint": f"Nexus 实例端口非法：{e}"}
        pid = int(m_pid.group(1)) if m_pid else 0
        idb = m_idb.group(1).strip() if m_idb else ""
        return {
            "ok": True,
            "instances": out.count("PORT="),
            "target_port": port,
            "pid": pid,
            "idb": self.vm._redact(idb),
            "hint": f"发现 IDA Nexus 动态端口 {port}（PID {pid}），"
                    f"可用 mcpbridge start --target-port {port} 转发。",
        }

    def status(self) -> dict:
        """探测隧道三要素：客户机 relay 监听、目标 MCP 端口、宿主机本地监听。"""
        gh = self._guest_host()
        lp = self.cfg["listen_port"]
        result = {
            "ok": False,
            "guest_host": gh,
            "guest_relay_port": lp,
            "target": f"{self.cfg['target_host']}:{self.cfg['target_port']}",
            "local": f"{self.cfg['local_host']}:{self.cfg['local_port']}",
            "guest_relay_reachable": False,
            "host_listener_running": False,
            "hint": "",
        }

        def probe(host, port, timeout=2.0):
            s = socket.socket()
            s.settimeout(timeout)
            try:
                s.connect((host, port))
                return True
            except OSError:
                return False
            finally:
                s.close()

        # 本地监听既可能是本进程内 serve（self._server），也可能是另一个
        # CLI 进程起的 serve。用实际端口探测覆盖两种情形，避免跨进程调用
        # status 时把已运行的转发误报为未启动。
        result["host_listener_running"] = bool(self._server) or probe(
            self.cfg["local_host"], self.cfg["local_port"], timeout=1.0
        )
        result["guest_relay_reachable"] = probe(gh, lp)
        result["ok"] = result["guest_relay_reachable"]
        if not result["ok"]:
            result["hint"] = ("客户机 relay 未监听：先执行 mcpbridge start。"
                              "若已执行仍失败，检查客户机防火墙是否放行 "
                              f"TCP {lp}，以及 guest_ip 是否正确。")
        elif not result["host_listener_running"]:
            result["hint"] = ("客户机 relay 已就绪，但宿主机本地监听未启动："
                              "执行 mcpbridge serve 启动本地转发。")
        else:
            result["hint"] = "隧道就绪：MCP 客户端连接 " + result["local"]
        return result

    def start(self, timeout: float = 60, force: bool = False) -> dict:
        """在客户机部署并后台启动 relay（幂等：已监听则跳过）。

        force=True 时先停掉旧 relay 再启动——用于自动发现端口变化后刷新转发目标。
        """
        if force:
            self.stop(timeout=timeout)
        st = self.status()
        if st["guest_relay_reachable"]:
            return {"ok": True, "message": "客户机 relay 已在监听，无需重复启动",
                    **st}
        # ensure_layout 会把 guest/*.ps1（含 mcp_relay.ps1）发布到共享盘
        self.vm.ensure_layout()
        remote = self._relay_script_remote()
        if not remote:
            raise TunnelError("share.guest_root_unc 未配置，无法在客户机定位 relay 脚本")
        lp = self.cfg["listen_port"]
        tp = self.cfg["target_port"]
        th = self.cfg["target_host"]
        bip = self.cfg["bind_ip"]
        # 用 WMI 查是否已运行同参数进程，避免重复拉起
        check = (
            "$p = Get-CimInstance Win32_Process -Filter \"Name='powershell.exe'\" "
            f"| Where-Object {{ $_.CommandLine -like '*mcp_relay.ps1*' -and "
            f" $_.CommandLine -like '*-ListenPort {lp}*' }}\n"
            "if ($p) { Write-Output 'ALREADY'; exit 0 }\n"
            f"$args = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File \"{remote}\" "
            f"-ListenPort {lp} -TargetPort {tp} -TargetHost {th} -BindIP {bip}'\n"
            "Start-Process -FilePath powershell.exe -ArgumentList $args -WindowStyle Hidden | Out-Null\n"
            "Start-Sleep -Seconds 2\n"
            "Write-Output 'STARTED'\n"
        )
        r = self.vm.run(check, timeout=timeout)
        out = self.vm._strip_markers(r.get("output", ""))
        # 等待 relay 监听
        gh = self._guest_host()
        deadline = time.time() + 10
        reachable = False
        while time.time() < deadline:
            s = socket.socket()
            s.settimeout(1.0)
            try:
                s.connect((gh, lp))
                reachable = True
            except OSError:
                pass
            finally:
                s.close()
            if reachable:
                break
            time.sleep(0.3)
        return {
            "ok": reachable,
            "remote": remote,
            "launch_output": self.vm._redact(out.strip()),
            "guest_relay_reachable": reachable,
            "message": ("客户机 relay 已启动" if reachable else
                        "启动命令已下发但端口未监听，请检查客户机 firewall/脚本日志"),
        }

    def stop(self, timeout: float = 60) -> dict:
        """停止客户机 relay 进程（按脚本名 + 端口精确匹配）。"""
        lp = self.cfg["listen_port"]
        script = (
            "$p = Get-CimInstance Win32_Process -Filter \"Name='powershell.exe'\" "
            f"| Where-Object {{ $_.CommandLine -like '*mcp_relay.ps1*' -and "
            f" $_.CommandLine -like '*-ListenPort {lp}*' }}\n"
            "$killed = 0\n"
            "foreach ($x in $p) { try { Stop-Process -Id $x.ProcessId -Force -ErrorAction Stop; $killed++ } catch {} }\n"
            "Write-Output (\"KILLED=\" + $killed)\n"
        )
        r = self.vm.run(script, timeout=timeout)
        out = self.vm._strip_markers(r.get("output", ""))
        return {"ok": r.get("ok", False), "output": self.vm._redact(out.strip())}

    # ---- 宿主机本地透明代理 ----
    def _pump(self, a: socket.socket, b: socket.socket):
        try:
            while True:
                data = a.recv(65536)
                if not data:
                    break
                b.sendall(data)
        except OSError:
            pass
        finally:
            try:
                b.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def _client_thread(self, client: socket.socket):
        upstream = None
        try:
            upstream = socket.create_connection(
                (self._guest_host(), self.cfg["listen_port"]), timeout=10)
            t1 = threading.Thread(target=self._pump, args=(client, upstream), daemon=True)
            t2 = threading.Thread(target=self._pump, args=(upstream, client), daemon=True)
            t1.start(); t2.start()
            t1.join(); t2.join()
        except OSError:
            pass
        finally:
            for s in (client, upstream):
                if s:
                    try:
                        s.close()
                    except OSError:
                        pass

    def serve_forever(self):
        """阻塞运行宿主机本地监听，把连接转发到客户机 relay。"""
        host = self.cfg["local_host"]
        port = self.cfg["local_port"]
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            srv.bind((host, port))
            srv.listen(32)
        except OSError as e:
            raise TunnelError(f"宿主机本地监听 {host}:{port} 失败：{e}")
        self._server = srv
        try:
            while not self._stop.is_set():
                try:
                    client, _ = srv.accept()
                except OSError:
                    break
                threading.Thread(target=self._client_thread, args=(client,), daemon=True).start()
        finally:
            srv.close()
            self._server = None

    def stop_serve(self):
        self._stop.set()
        if self._server:
            try:
                self._server.close()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# x64dbg-mcp stdio→TCP 桥接
#
# x64dbg-mcp 是 stdio 协议（客户端 spawn 进程，用 stdin/stdout 交换换行分隔
# 的 JSON-RPC），不像 IDA Nexus 自带 HTTP 监听。宿主机无法 spawn 客户机进程，
# 所以在客户机里跑一个 Python 桥接器（guest/mcp_stdio_bridge.py）：监听 TCP，
# 每个连接 spawn 一个 mcp_server.server 子进程并双向透传字节流。
#
# 与 McpTunnel（IDA TCP relay）的区别：
#   * 需要客户机装 Python + x64dbg-mcp 包 + 桥接脚本；
#   * 桥接端口本身就是 MCP 端点，宿主机可直接连，无需 vmtunnel 的本地监听；
#   * 端口固定（默认 25132），无动态发现需求。
# ---------------------------------------------------------------------------

X64DBG_BRIDGE_DEFAULTS = {
    "bridge_port": 25132,        # 客户机桥接器监听端口（宿主机直连）
    "bind_ip": "0.0.0.0",
    "python": "C:\\Python312\\python.exe",
    "module": "mcp_server.server",
    "remote_dir": "x64dbg-mcp",  # 共享盘下存放桥接脚本/日志的子目录
}


class X64dbgBridge:
    """管理客户机内的 x64dbg-mcp stdio→TCP 桥接器。"""

    def __init__(self, vm: VM, config=None):
        if not isinstance(vm, VM):
            raise TunnelError("X64dbgBridge 需要一个 VM 实例")
        self.vm = vm
        self.cfg = dict(X64DBG_BRIDGE_DEFAULTS)
        raw = config if isinstance(config, dict) else (
            (vm.cfg or {}).get("x64dbg_bridge") if isinstance(vm.cfg, dict) else None) or {}
        for k in ("module", "remote_dir"):
            if k in raw and isinstance(raw[k], str) and raw[k].strip():
                self.cfg[k] = raw[k].strip()
        if "bridge_port" in raw:
            self.cfg["bridge_port"] = _port(raw["bridge_port"], "x64dbg_bridge.bridge_port")
        if "bind_ip" in raw:
            self.cfg["bind_ip"] = _host(raw["bind_ip"], "x64dbg_bridge.bind_ip")
        if "python" in raw and isinstance(raw["python"], str) and raw["python"].strip():
            self.cfg["python"] = raw["python"].strip()

    def _unc(self) -> str:
        """客户机访问共享盘目录的 UNC 根。"""
        share = self.vm.cfg.get("share") or {}
        unc = share.get("guest_root_unc")
        if not unc:
            raise TunnelError("share.guest_root_unc 未配置，无法定位共享盘")
        return f"{unc}\\{self.cfg['remote_dir']}"

    def _bridge_remote(self) -> str:
        return f"{self._unc()}\\mcp_stdio_bridge.py"

    def _log_remote(self) -> str:
        return f"{self._unc()}\\bridge.log"

    def _guest_host(self) -> str:
        h = (self.vm.cfg or {}).get("guest_ip")
        if not h:
            raise TunnelError("未配置 guest_ip，无法从宿主机连接桥接端口")
        return _host(str(h), "guest_ip")

    def install(self, timeout: float = 60) -> dict:
        """把桥接脚本从项目 guest/ 发布到共享盘（Python 包需另行安装）。"""
        src = None
        try:
            from pathlib import Path
            guest_src = Path(__file__).resolve().parent / "guest" / "mcp_stdio_bridge.py"
            if guest_src.is_file():
                src = guest_src
        except Exception:
            pass
        if not src:
            return {"ok": False, "hint": "找不到 guest/mcp_stdio_bridge.py"}
        dst_dir = self.vm.host_root / self.cfg["remote_dir"]
        try:
            dst_dir.mkdir(parents=True, exist_ok=True)
            dst = dst_dir / "mcp_stdio_bridge.py"
            data = src.read_bytes()
            if not dst.is_file() or dst.read_bytes() != data:
                self.vm._write_bytes_atomic(dst, data)
            return {"ok": True, "remote": self._bridge_remote(),
                    "hint": "桥接脚本已发布到共享盘；仍需客户机安装 x64dbg-mcp Python 包"}
        except OSError as e:
            return {"ok": False, "hint": f"发布桥接脚本失败：{e}"}

    def status(self, timeout: float = 30) -> dict:
        """探测桥接器：客户机进程 + 端口 + 宿主机可达性。"""
        port = self.cfg["bridge_port"]
        gh = self._guest_host()
        result = {
            "ok": False,
            "endpoint": f"{gh}:{port}",
            "guest_process": False,
            "host_reachable": False,
            "hint": "",
        }
        ps = (
            "$p = Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" "
            "| Where-Object { $_.CommandLine -like '*mcp_stdio_bridge.py*' -and "
            f" $_.CommandLine -like '*--listen-port {port}*' }}\n"
            "if ($p) { Write-Output 'RUNNING' } else { Write-Output 'STOPPED' }\n"
        )
        try:
            r = self.vm.run(ps, timeout=timeout, no_direct=True)
            out = self.vm._strip_markers(r.get("output", ""))
            result["guest_process"] = "RUNNING" in out
        except Exception:
            pass
        s = socket.socket()
        s.settimeout(2.0)
        try:
            s.connect((gh, port))
            result["host_reachable"] = True
        except OSError:
            pass
        finally:
            s.close()
        result["ok"] = result["host_reachable"]
        if result["ok"]:
            result["hint"] = (f"桥接就绪：MCP 客户端连接 http://{gh}:{port} "
                              "（stdio-over-TCP，换行分隔 JSON-RPC）")
        elif result["guest_process"]:
            result["hint"] = "客户机桥接进程在跑但宿主机连不上：检查 guest_ip/防火墙"
        else:
            result["hint"] = "桥接器未启动：先执行 x64dbg start"
        return result

    def start(self, timeout: float = 60, force: bool = False) -> dict:
        """发布脚本并在客户机后台拉起桥接器（幂等）。"""
        inst = self.install(timeout=timeout)
        if not inst.get("ok"):
            return inst
        port = self.cfg["bridge_port"]
        py = self.cfg["python"]
        bridge = self._bridge_remote()
        log = self._log_remote()
        bind = self.cfg["bind_ip"]
        module = self.cfg["module"]
        check = (
            "$p = Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" "
            "| Where-Object { $_.CommandLine -like '*mcp_stdio_bridge.py*' -and "
            f" $_.CommandLine -like '*--listen-port {port}*' }}\n"
        )
        if force:
            check += (
                "foreach ($x in $p) { Stop-Process -Id $x.ProcessId -Force -ErrorAction SilentlyContinue }\n"
                "Start-Sleep -Seconds 1\n"
            )
        else:
            check += "if ($p) { Write-Output 'ALREADY'; exit 0 }\n"
        # 先校验客户机 Python 与 mcp_server 模块是否就绪。
        # 命令行整段在 Python 侧拼好（用 PowerShell 单引号字面量转义路径中的引号），
        # 避免把 {py}/{bridge} 占位符误当成字面量传给 PowerShell。
        launch_cmd = (
            f'"{py}" "{bridge}" --listen-port {port} '
            f'--python "{py}" --module {module} --bind-ip {bind} '
            f'--log-file "{log}"'
        )
        lit = self.vm._ps_literal(launch_cmd)
        # py 与 launch_cmd 同源，必须同样用 _ps_literal 转义：手写 '{py}' 会被
        # 路径里的单引号提前闭合，导致语法破损甚至命令注入（launch_cmd 内部
        # 已转义，这两处若不同步就是防护缺口）。
        py_lit = self.vm._ps_literal(py)
        check += (
            f"if (-not (Test-Path -LiteralPath {py_lit})) {{ Write-Output 'NO_PYTHON'; exit 0 }}\n"
            f"$ver = & {py_lit} -c \"import mcp_server.server; print('OK')\" 2>&1\n"
            "if ($ver -notmatch 'OK') { Write-Output ('NO_MODULE: ' + ($ver -join ' ')); exit 0 }\n"
            f"$cmdline = {lit}\n"
            "$res = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
            "-Arguments @{ CommandLine = $cmdline }\n"
            "Start-Sleep -Seconds 3\n"
            "Write-Output ('STARTED=' + $res.ProcessId)\n"
        )
        r = self.vm.run(check, timeout=timeout, no_direct=True)
        out = self.vm._strip_markers(r.get("output", ""))
        if "NO_PYTHON" in out:
            return {"ok": False, "hint": f"客户机未找到 Python：{py}；请配置 x64dbg_bridge.python"}
        if "NO_MODULE" in out:
            return {"ok": False, "hint": "客户机缺少 x64dbg-mcp Python 包；请先离线安装 wheel（见 README）"}
        gh = self._guest_host()
        deadline = time.time() + 12
        reachable = False
        while time.time() < deadline:
            s = socket.socket()
            s.settimeout(1.0)
            try:
                s.connect((gh, port))
                reachable = True
            except OSError:
                pass
            finally:
                s.close()
            if reachable:
                break
            time.sleep(0.3)
        return {
            "ok": reachable,
            "endpoint": f"{gh}:{port}",
            "launch_output": self.vm._redact(out.strip()),
            "hint": (f"桥接就绪：MCP 客户端连接 http://{gh}:{port}" if reachable else
                     "启动命令已下发但端口未监听，检查 bridge.log"),
        }

    def stop(self, timeout: float = 30) -> dict:
        """停止客户机桥接器进程。"""
        port = self.cfg["bridge_port"]
        script = (
            "$p = Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" "
            "| Where-Object { $_.CommandLine -like '*mcp_stdio_bridge.py*' -and "
            f" $_.CommandLine -like '*--listen-port {port}*' }}\n"
            "$killed = 0\n"
            "foreach ($x in $p) { try { Stop-Process -Id $x.ProcessId -Force -ErrorAction Stop; $killed++ } catch {} }\n"
            "Write-Output ('KILLED=' + $killed)\n"
        )
        r = self.vm.run(script, timeout=timeout, no_direct=True)
        out = self.vm._strip_markers(r.get("output", ""))
        return {"ok": r.get("ok", False), "output": self.vm._redact(out.strip())}


__all__ = ["McpTunnel", "TunnelError", "normalize_tunnel_config", "TUNNEL_DEFAULTS",
           "X64dbgBridge", "X64DBG_BRIDGE_DEFAULTS"]
