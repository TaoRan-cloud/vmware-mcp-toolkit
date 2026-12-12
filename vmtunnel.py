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

import json
import ntpath
import re
import socket
import subprocess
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


def _power_guard(vm) -> dict | None:
    """虚拟机未开机时立即返回明确提示，避免桥接命令空等 agent/VNC 后误报。

    只在真实配置了 vmx 文件时启用（单元测试用假的 x.vmx，不应触发）。
    查询失败（unknown）时不阻断，交给原有通道逻辑处理。
    """
    from pathlib import Path
    try:
        if not Path(str((vm.cfg or {}).get("vmx") or "")).is_file():
            return None
        st = vm.power("status")
    except Exception:
        return None
    if isinstance(st, dict) and st.get("ok") and st.get("state") == "stopped":
        return {"ok": False, "power": "stopped",
                "hint": "虚拟机未开机：先执行 vmctl power start（或 vm_power action='start'）再试"}
    return None


class TunnelError(VMError):
    """隧道领域错误，继承 VMError 以便 MCP/CLI 既有错误处理直接复用。"""


def _merge_config(base, override) -> dict:
    """配置段 + 调用方覆盖：只给一个字段时不能把其余配置打回默认值。

    vmctl/vm_mcp 的 --bridge-port 等参数是「局部覆盖」，此前构造函数把传入
    dict 当成完整配置，导致 config.json 里的 python/module/remote_dir 等被静默丢弃。
    """
    out = dict(base) if isinstance(base, dict) else {}
    if isinstance(override, dict):
        out.update(override)
    return out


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
    src = _merge_config(cfg.get("mcp_tunnel") if isinstance(cfg, dict) else None, raw)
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
        """relay 脚本在客户机里的路径（走 UNC，不依赖交互会话的 Z: 映射）。"""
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
        guard = _power_guard(self.vm)
        if guard:
            return guard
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
        guard = _power_guard(self.vm)
        if guard:
            return guard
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
        guard = _power_guard(self.vm)
        if guard:
            return guard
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
        raw = _merge_config(
            (vm.cfg or {}).get("x64dbg_bridge") if isinstance(vm.cfg, dict) else None,
            config)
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
        guard = _power_guard(self.vm)
        if guard:
            return guard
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
            r = self.vm.run(ps, timeout=timeout, no_direct=not self.vm.direct_available())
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
        guard = _power_guard(self.vm)
        if guard:
            return guard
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
        r = self.vm.run(check, timeout=timeout, no_direct=not self.vm.direct_available())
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
        guard = _power_guard(self.vm)
        if guard:
            return guard
        port = self.cfg["bridge_port"]
        script = (
            "$p = Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" "
            "| Where-Object { $_.CommandLine -like '*mcp_stdio_bridge.py*' -and "
            f" $_.CommandLine -like '*--listen-port {port}*' }}\n"
            "$killed = 0\n"
            "foreach ($x in $p) { try { Stop-Process -Id $x.ProcessId -Force -ErrorAction Stop; $killed++ } catch {} }\n"
            "Write-Output ('KILLED=' + $killed)\n"
        )
        r = self.vm.run(script, timeout=timeout, no_direct=not self.vm.direct_available())
        out = self.vm._strip_markers(r.get("output", ""))
        return {"ok": r.get("ok", False), "output": self.vm._redact(out.strip())}


# ---------------------------------------------------------------------------
# HttpDebuggerBridge：把「独立 exe 型」stdio MCP（HTTP Debugger MCP Bridge）
# 通过 mcp_stdio_bridge.py 的 command 模式暴露成 TCP，宿主机 MCP 客户端直连。
# 与 X64dbgBridge 的差别：后者 spawn `python -m mcp_server.server`，本类 spawn
# 一个任意 exe（--command），无需客户机装 Python 包/模块。
# ---------------------------------------------------------------------------

HTTPDBG_BRIDGE_DEFAULTS = {
    "bridge_port": 25133,        # 客户机桥接器监听端口（宿主机直连，避开 x64dbg 25132）
    "bind_ip": "0.0.0.0",
    "python": "C:\\Python312\\python.exe",  # 客户机 python.exe，用于运行桥接脚本
    "command": r"D:\Program Files\HTTP Debugger\HTTPDebuggerMcp.exe",
    "cmd_args": [],              # 传给 command 的参数列表（默认空）
    "remote_dir": "httpdbg-mcp",  # 共享盘下存放桥接脚本/日志的子目录
}


class HttpDebuggerBridge:
    """管理客户机内任意 exe 型 stdio MCP 的 stdio→TCP 桥接器。

    典型目标：HTTP Debugger 的 HTTPDebuggerMcp.exe（v10 MCP Bridge，stdio）。
    客户机需已运行 HTTP Debugger 并启用其 MCP；桥接器只负责把 exe 的 stdio
    透传到 TCP，不解析 MCP 报文。
    """

    def __init__(self, vm: VM, config=None):
        if not isinstance(vm, VM):
            raise TunnelError("HttpDebuggerBridge 需要一个 VM 实例")
        self.vm = vm
        self.cfg = dict(HTTPDBG_BRIDGE_DEFAULTS)
        raw = _merge_config(
            (vm.cfg or {}).get("httpdbg_bridge") if isinstance(vm.cfg, dict) else None,
            config)
        for k in ("command", "remote_dir", "python"):
            if k in raw and isinstance(raw[k], str) and raw[k].strip():
                self.cfg[k] = raw[k].strip()
        if not str(raw.get("command") or "").strip():
            # 未显式配置 command 时，从 share.guest_root_unc 推导客户机共享 D 盘路径。
            # 绿色版 HTTP Debugger 就在共享盘根目录的 Program Files 下，避免用户
            # 把宿主机 D:\ 路径误填到客户机导致 NO_EXE。
            share = (vm.cfg or {}).get("share") or {}
            unc = share.get("guest_root_unc") if isinstance(share, dict) else None
            if isinstance(unc, str) and unc.strip():
                parent = unc.strip().rstrip("\\").rsplit("\\", 1)[0]
                if parent:
                    self.cfg["command"] = (
                        parent + "\\Program Files\\HTTP Debugger\\HTTPDebuggerMcp.exe")
        if "bridge_port" in raw:
            self.cfg["bridge_port"] = _port(raw["bridge_port"], "httpdbg_bridge.bridge_port")
        if "bind_ip" in raw:
            self.cfg["bind_ip"] = _host(raw["bind_ip"], "httpdbg_bridge.bind_ip")
        # cmd_args：exe 的参数列表。拒绝非字符串/控制字符，避免注入 PowerShell。
        if "cmd_args" in raw:
            ca = raw["cmd_args"]
            if isinstance(ca, (list, tuple)) and all(
                    isinstance(x, str) and "\n" not in x and "\r" not in x and "\x00" not in x
                    for x in ca):
                self.cfg["cmd_args"] = [str(x) for x in ca]
            else:
                raise TunnelError("httpdbg_bridge.cmd_args 必须是无控制字符的字符串列表")

    def _unc(self) -> str:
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

    @staticmethod
    def _mcp_hint(error: str) -> str:
        """把 MCP 握手的错误分类翻译成可执行的排查建议。"""
        hints = {
            "application_not_running":
                "客户机 HTTP Debugger 未运行：从共享 D 盘启动 HTTPDebuggerUI.exe，"
                "并确认 HTTPDebuggerPro 服务正在运行",
            "mcp_disabled":
                "客户机 MCP 未启用：设置 "
                r"HKCU\SOFTWARE\MadeForNet\HTTPDebuggerPro\Settings\McpServerEnabled=1"
                " 后重启 HTTPDebuggerUI.exe",
            "pipe_unavailable":
                "MCP 命名管道 \\\\.\\pipe\\HttpDebuggerMcp 不可用："
                "确认 UI 与服务运行在同一 Windows 账户下",
            "pipe_busy":
                "MCP 管道被占用：关闭其他 MCP 客户端后重试",
        }
        return hints.get(error, f"MCP 握手失败：{error}")

    def _probe_mcp(self, timeout: float = 4.0) -> dict:
        """对已监听的桥接端口做一次 MCP initialize 握手。

        端口可达不代表 MCP 可用：HTTP Debugger 未启动、MCP 开关关闭、命名管道
        被占用时，桥接器仍会接受 TCP 连接，但 exe 会返回 application_not_running
        等 JSON-RPC 错误。这里主动握手一次，返回分类错误供 start/status 提示。
        """
        gh = self._guest_host()
        try:
            s = socket.create_connection((gh, self.cfg["bridge_port"]), timeout=timeout)
        except OSError as e:
            return {"ok": False, "error": f"connect_failed: {_brief(e)}"}
        s.settimeout(timeout)
        req = {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                       "clientInfo": {"name": "vmctl-httpdbg-probe", "version": "1"}},
        }
        try:
            s.sendall((json.dumps(req, separators=(",", ":")) + "\n").encode("utf-8"))
            buf = b""
            deadline = time.time() + timeout
            while time.time() < deadline and b"\n" not in buf:
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
            line = buf.split(b"\n", 1)[0].decode("utf-8", "replace").strip()
            if not line:
                return {"ok": False, "error": "no_response"}
            resp = json.loads(line)
        except (OSError, ValueError) as e:
            return {"ok": False, "error": f"probe_failed: {_brief(e)}"}
        finally:
            s.close()
        if isinstance(resp, dict) and "result" in resp:
            return {"ok": True, "error": ""}
        err_raw = resp.get("error") if isinstance(resp, dict) else None
        err = err_raw if isinstance(err_raw, dict) else {}
        data = err.get("data")
        category = data.get("category") if isinstance(data, dict) else None
        message = err.get("message")
        # 有些实现把类别直接放在 data 字符串里（而非 data.category）。
        # 分类标识优先于自由文本 message，便于 _mcp_hint 映射到可执行提示。
        if category is None and isinstance(data, str) and data:
            category = data
        # error 字段可能是字符串/列表/数字等非标准形态；保留其文本供分类与提示，
        # 保证本探测函数对任意 JSON-RPC 畸形响应都返回 dict，绝不向外抛栈。
        if category is None and not message and err_raw:
            message = str(err_raw)
        return {"ok": False,
                "error": str(category or message or "mcp_error")}

    def install(self, timeout: float = 60) -> dict:
        """把桥接脚本从项目 guest/ 发布到共享盘。"""
        from pathlib import Path
        guest_src = Path(__file__).resolve().parent / "guest" / "mcp_stdio_bridge.py"
        if not guest_src.is_file():
            return {"ok": False, "hint": "找不到 guest/mcp_stdio_bridge.py"}
        dst_dir = self.vm.host_root / self.cfg["remote_dir"]
        try:
            dst_dir.mkdir(parents=True, exist_ok=True)
            dst = dst_dir / "mcp_stdio_bridge.py"
            data = guest_src.read_bytes()
            if not dst.is_file() or dst.read_bytes() != data:
                self.vm._write_bytes_atomic(dst, data)
            return {"ok": True, "remote": self._bridge_remote(),
                    "hint": "桥接脚本已发布到共享盘；客户机需已运行 HTTP Debugger 并启用 MCP"}
        except OSError as e:
            return {"ok": False, "hint": f"发布桥接脚本失败：{e}"}

    def status(self, timeout: float = 30) -> dict:
        """探测桥接器：客户机进程 + 端口 + 宿主机可达性 + MCP 握手健康度。"""
        guard = _power_guard(self.vm)
        if guard:
            return guard
        port = self.cfg["bridge_port"]
        gh = self._guest_host()
        result = {
            "ok": False,
            "endpoint": f"{gh}:{port}",
            "guest_process": False,
            "host_reachable": False,
            "mcp_ok": False,
            "mcp_error": "",
            "hint": "",
        }
        ps = (
            "$p = Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" "
            "| Where-Object { $_.CommandLine -like '*mcp_stdio_bridge.py*' -and "
            f" $_.CommandLine -like '*--listen-port {port}*' }}\n"
            "if ($p) { Write-Output 'RUNNING' } else { Write-Output 'STOPPED' }\n"
        )
        try:
            r = self.vm.run(ps, timeout=timeout, no_direct=not self.vm.direct_available())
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
        if not result["host_reachable"]:
            result["ok"] = False
            if result["guest_process"]:
                result["hint"] = "客户机桥接进程在跑但宿主机连不上：检查 guest_ip/防火墙"
            else:
                result["hint"] = "桥接器未启动：先执行 httpdbg start"
            return result
        probe = self._probe_mcp(timeout=min(timeout, 5.0))
        result["mcp_ok"] = bool(probe.get("ok"))
        result["mcp_error"] = str(probe.get("error") or "")
        result["ok"] = result["mcp_ok"]
        if result["ok"]:
            result["hint"] = (f"桥接就绪：MCP 客户端连接 http://{gh}:{port} "
                              "（stdio-over-TCP，换行分隔 JSON-RPC）")
        else:
            result["hint"] = self._mcp_hint(result["mcp_error"])
        return result

    def start(self, timeout: float = 60, force: bool = False) -> dict:
        """发布脚本并在客户机后台拉起桥接器（幂等）。"""
        guard = _power_guard(self.vm)
        if guard:
            return guard
        inst = self.install(timeout=timeout)
        if not inst.get("ok"):
            return inst
        port = self.cfg["bridge_port"]
        command = self.cfg["command"]
        py = self.cfg["python"]
        bridge = self._bridge_remote()
        log = self._log_remote()
        bind = self.cfg["bind_ip"]
        py_lit = self.vm._ps_literal(py)
        cmd_lit = self.vm._ps_literal(command)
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
        # python 与 exe 路径可能含空格/单引号，统一用 _ps_literal 转义。
        # launch_cmd 整段再包一层 _ps_literal，交给 WMI Create 时保持为单一命令行。
        # cmd_args：每个参数作为桥接器的 --cmd-arg 传入。Windows CreateProcess
        # 命令行里用双引号包裹参数，值内的双引号用反斜杠转义（\"）。
        arg_parts = ""
        for value in self.cfg.get("cmd_args") or []:
            safe = value.replace('"', '\\"')
            arg_parts += f' --cmd-arg "{safe}"'
        launch_cmd = (
            f'"{py}" "{bridge}" --listen-port {port} '
            f'--command "{command}"{arg_parts} --bind-ip {bind} --log-file "{log}"'
        )
        lit = self.vm._ps_literal(launch_cmd)
        check += (
            f"if (-not (Test-Path -LiteralPath {py_lit})) {{ Write-Output 'NO_PYTHON'; exit 0 }}\n"
            f"if (-not (Test-Path -LiteralPath {cmd_lit})) {{ Write-Output 'NO_EXE'; exit 0 }}\n"
            f"$cmdline = {lit}\n"
            "$res = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
            "-Arguments @{ CommandLine = $cmdline }\n"
            "Start-Sleep -Seconds 2\n"
            "Write-Output ('STARTED=' + $res.ProcessId)\n"
        )
        r = self.vm.run(check, timeout=timeout, no_direct=not self.vm.direct_available())
        out = self.vm._strip_markers(r.get("output", ""))
        if "NO_PYTHON" in out:
            return {"ok": False, "hint": f"客户机未找到 Python：{py}；请配置 httpdbg_bridge.python"}
        if "NO_EXE" in out:
            return {"ok": False, "hint": f"客户机未找到 MCP exe：{command}；请配置 httpdbg_bridge.command"}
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
        probe = {"ok": False, "error": "not_reachable"} if not reachable else self._probe_mcp()
        return {
            "ok": bool(reachable and probe.get("ok")),
            "reachable": bool(reachable),
            "mcp_ok": bool(probe.get("ok")),
            "mcp_error": str(probe.get("error") or ""),
            "endpoint": f"{gh}:{port}",
            "launch_output": self.vm._redact(out.strip()),
            "hint": (f"桥接就绪：MCP 客户端连接 http://{gh}:{port}" if probe.get("ok") else
                     (self._mcp_hint(str(probe.get("error") or "")) if reachable else
                      "启动命令已下发但端口未监听，检查 bridge.log 及 HTTP Debugger 是否已启用 MCP")),
        }

    def _guest_preflight_script(self) -> str:
        """客户机预检：MCP 开关、服务路径/状态、UI 进程、命名管道。"""
        command = self.cfg["command"]
        base_dir = ntpath.dirname(command)
        svc_exe = ntpath.join(base_dir, "HTTPDebuggerSvc.exe")
        cmd_lit = self.vm._ps_literal(command)
        svc_lit = self.vm._ps_literal(svc_exe)
        lines = [
            f"$mcp={cmd_lit}",
            f"$svc={svc_lit}",
            "if (-not (Test-Path -LiteralPath $mcp)) { Write-Output 'NO_EXE'; exit 0 }",
            "$reg='HKCU:\\SOFTWARE\\MadeForNet\\HTTPDebuggerPro\\Settings'",
            "New-Item -Path $reg -Force | Out-Null",
            "New-ItemProperty -Path $reg -Name McpServerEnabled -Value 1 "
            "-PropertyType DWord -Force | Out-Null",
            "$s=Get-WmiObject Win32_Service -Filter \"Name='HTTPDebuggerPro'\"",
            "if (-not $s) { Write-Output 'SERVICE=MISSING' } else {",
            "  $bp='\"' + $svc + '\"'",
            "  if ($s.PathName.Trim('\"') -ne $svc) {",
            "    & sc.exe config HTTPDebuggerPro binPath= $bp | Out-Null",
            "    Write-Output 'SERVICE_PATH_FIXED'",
            "  }",
            "  if ($s.State -ne 'Running') {",
            "    Start-Service -Name HTTPDebuggerPro -ErrorAction SilentlyContinue",
            "    Start-Sleep -Seconds 2",
            "    $s=Get-WmiObject Win32_Service -Filter \"Name='HTTPDebuggerPro'\"",
            "  }",
            "  Write-Output ('SERVICE=' + $s.State)",
            "}",
            "$u=Get-Process -Name HTTPDebuggerUI -ErrorAction SilentlyContinue",
            "if ($u) { Write-Output 'UI=RUNNING' } else { Write-Output 'UI=STOPPED' }",
            "try {",
            "  $c=New-Object System.IO.Pipes.NamedPipeClientStream('.','HttpDebuggerMcp',"
            "[System.IO.Pipes.PipeDirection]::InOut)",
            "  $c.Connect(1500)",
            "  if ($c.IsConnected) { Write-Output 'PIPE=OK' } else { Write-Output 'PIPE=FAIL' }",
            "  $c.Close()",
            "} catch { Write-Output 'PIPE=FAIL' }",
        ]
        return "\n".join(lines)

    @staticmethod
    def _pipe_check_script() -> str:
        """轻量复查：只看 UI 进程与 MCP 命名管道，不重复写注册表/服务。"""
        return (
            "try {\n"
            "  $c=New-Object System.IO.Pipes.NamedPipeClientStream('.','HttpDebuggerMcp',"
            "[System.IO.Pipes.PipeDirection]::InOut)\n"
            "  $c.Connect(1000)\n"
            "  if ($c.IsConnected) { Write-Output 'PIPE=OK' } else { Write-Output 'PIPE=FAIL' }\n"
            "  $c.Close()\n"
            "} catch { Write-Output 'PIPE=FAIL' }\n"
            "$u=Get-Process -Name HTTPDebuggerUI -ErrorAction SilentlyContinue\n"
            "if ($u) { Write-Output 'UI=RUNNING' } else { Write-Output 'UI=STOPPED' }\n"
        )

    def _interactive_ui_path(self) -> str:
        """把 UNC 的 UI 路径换算成客户机交互会话习惯的 Z: 映射盘路径。

        绿色版装在共享 D 盘：UNC 下是 `\\\\vmware-host\\Shared Folders\\D\\...`，
        VMware Tools 默认在交互会话把它映射成 `Z:\\D\\...`（用户日常也是这么启动的）。
        vmrun -interactive 拉起的是 Session 1 的 GUI，用该路径最稳；服务/桥接脚本
        跑在 Session 0，且 vmrun 独立会话不继承交互用户的盘符映射，仍必须用 UNC。

        注意：Z: 来自 VMware「映射网络驱动器」选项，用户可以在虚拟机设置里关掉；
        关掉后 UNC 仍可用，但 UI 交互启动需要先恢复映射。_launch_guest_ui 会尝试
        自动补映射，失败时给出明确提示。share.guest_root 显式配置时以其盘符为准；
        command 已是盘符路径则原样返回。
        """
        command = self.cfg["command"]
        ui_exe = ntpath.join(ntpath.dirname(command), "HTTPDebuggerUI.exe")
        return self._interactive_path(ui_exe)

    def _interactive_path(self, path: str) -> str:
        """把客户机 UNC 路径换算成交互会话的 Z: 路径；已是盘符则原样返回。"""
        path = str(path).replace("/", "\\")
        if not path.startswith("\\\\"):
            return path
        # VMware 把主机共享文件夹挂到客户机 Z:\，不依赖本工具的 share 配置。
        # 只有显式配置 share.guest_root 的盘符才覆盖。
        share = (self.vm.cfg or {}).get("share") or {}
        drv = share.get("guest_root") if isinstance(share, dict) else None
        drv_letter = ntpath.splitdrive(drv)[0] if isinstance(drv, str) else ""
        if not drv_letter:
            drv_letter = "Z:"
        for unc_prefix in ("\\\\vmware-host\\Shared Folders\\",
                           "\\\\.host\\Shared Folders\\"):
            if path.lower().startswith(unc_prefix.lower()):
                return drv_letter + "\\" + path[len(unc_prefix):]
        return path

    def _unc_share_root(self) -> str:
        """从 UNC command 截取共享根，如 \\vmware-host\\Shared Folders\\D。"""
        command = self.cfg["command"]
        if not command.startswith("\\\\"):
            return ""  # 已配置盘符路径：不需要补映射
        parts = command.strip("\\").split("\\")
        if len(parts) >= 3 and parts[1].lower() == "shared folders":
            return "\\\\" + "\\".join(parts[:3])
        if len(parts) >= 2:  # 非 VMware UNC：退化为 \\server\share
            return "\\\\" + "\\".join(parts[:2])
        return ""

    def _interactive_launch_script(self) -> tuple[str, str]:
        """生成 Session 1 的 PowerShell：必要时补 Z: 映射，再启动绿色版 UI。

        返回 (脚本, UI 路径)。只在交互会话里检查/映射盘符；Session 0 的服务与
        桥接脚本依旧使用 UNC，不受影响。用户关闭 VMware 的盘符映射后，这里
        用 net use 补回同一 UNC 根，避免 vmrun 直接启动 Z: 路径时静默失败。
        """
        ui_exe = self._interactive_ui_path()
        ui_lit = self.vm._ps_literal(ui_exe)
        drive, tail = ntpath.splitdrive(ui_exe)
        first = tail.strip("\\").split("\\", 1)[0] if tail else ""
        root = drive + "\\" + first if drive and first else (drive + "\\" if drive else "")
        unc_root = self._unc_share_root()
        lines: list[str] = []
        if root and unc_root and drive:
            root_lit = self.vm._ps_literal(root)
            unc_lit = self.vm._ps_literal(unc_root)
            lines.extend([
                f"if (-not (Test-Path -LiteralPath {root_lit})) {{",
                f"  & net.exe use {drive} {unc_lit} /persistent:yes | Out-Null",
                "}",
            ])
        lines.extend([
            f"if (-not (Test-Path -LiteralPath {ui_lit})) {{ Write-Output 'UI_MISSING'; exit 2 }}",
            f"Start-Process -FilePath {ui_lit}",
            "Write-Output 'UI_LAUNCHED'",
        ])
        return "\n".join(lines), ui_exe

    def _launch_guest_ui(self, timeout: float = 30) -> dict:
        """用 VMware 交互会话从共享盘拉起绿色版 UI（不复制文件）。"""
        script, ui_exe = self._interactive_launch_script()
        g = self.vm.cfg.get("guest") or {}
        if not isinstance(g, dict) or not g.get("user") or not g.get("password"):
            return {"ok": False, "hint": "未配置 guest 凭据，无法交互启动 UI；"
                    "请在客户机手动运行共享盘上的 HTTPDebuggerUI.exe"}
        try:
            from vmcore import find_vmrun
            vmrun = find_vmrun()
        except Exception as e:
            return {"ok": False, "hint": f"找不到 vmrun：{_brief(e)}"}
        if not vmrun.is_file():
            return {"ok": False, "hint": "找不到 vmrun，无法启动客户机 UI"}
        vmx = str(self.vm.cfg.get("vmx") or "")
        # 与 vmcore._vmrun_direct 同样用 -EncodedCommand：脚本里含 UNC 反斜杠、
        # 空格与可能的单引号，直接当参数传会被 vmrun/PowerShell 二次拆分。
        import base64
        enc = base64.b64encode(script.encode("utf-16le")).decode("ascii")
        ps = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
        cmd = [str(vmrun), "-T", "ws", "-gu", str(g["user"]), "-gp", str(g["password"]),
               "runProgramInGuest", vmx, "-interactive", "-noWait", ps,
               "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc]
        deadline = time.time() + min(timeout, 20)
        last_raw = ""
        while time.time() < deadline:
            try:
                p = subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                                   timeout=timeout)
            except subprocess.TimeoutExpired:
                return {"ok": False, "hint": "启动客户机 UI 超时；检查 VMware 窗口/登录会话"}
            except OSError as e:
                return {"ok": False, "hint": f"启动客户机 UI 失败：{_brief(e)}"}
            raw = self.vm._redact(((p.stdout or "") + (p.stderr or "")).strip())
            if p.returncode == 0:
                return {"ok": True, "ui": ui_exe, "raw": raw}
            if "logged in interactively" not in raw.lower():
                return {"ok": False, "hint": f"启动客户机 UI 失败：{raw or 'vmrun 返回非零'}"}
            # 客户机刚开机时控制台会话还没完成登录，vmrun -interactive 会报这个错。
            # 等一会儿再试，避免用户手动重复执行 setup。
            last_raw = raw
            time.sleep(2)
        return {"ok": False,
                "hint": "客户机控制台会话尚未就绪（vmrun -interactive 要求用户已登录）；"
                        "确认 guest 已登录后重试 setup。" + (last_raw[:200] if last_raw else "")}

    def setup(self, timeout: float = 90, start_ui: bool = True) -> dict:
        """绿色版共享 D 盘一键准备：开 MCP 开关 → 修服务路径 → 起服务/UI → 建桥。"""
        guard = _power_guard(self.vm)
        if guard:
            return guard
        try:
            r = self.vm.run(self._guest_preflight_script(), timeout=timeout, no_direct=not self.vm.direct_available())
            out = self.vm._strip_markers(r.get("output", ""))
        except Exception as e:
            return {"ok": False, "hint": f"客户机预检失败：{_brief(e)}"}
        pre = {}
        for key in ("SERVICE", "UI", "PIPE"):
            m = re.search(rf"^{key}=([A-Za-z_]+)$", out, re.M)
            pre[key] = m.group(1) if m else "UNKNOWN"
        pre["path_fixed"] = "SERVICE_PATH_FIXED" in out
        if "NO_EXE" in out:
            return {"ok": False, "preflight": pre,
                    "hint": f"客户机找不到 MCP exe：{self.cfg['command']}；"
                            "请配置 httpdbg_bridge.command"}
        steps = []
        if start_ui and pre["UI"] == "STOPPED":
            launched = self._launch_guest_ui(timeout=min(timeout, 30))
            steps.append(launched)
            if not launched.get("ok"):
                return {"ok": False, "preflight": pre, "steps": steps,
                        "hint": launched.get("hint", "启动客户机 UI 失败")}
            # UI 冷启动后命名管道可能晚几秒才就绪，轮询等待，避免竞态误报失败。
            deadline = time.time() + min(timeout, 15)
            while time.time() < deadline:
                try:
                    r2 = self.vm.run(self._pipe_check_script(), timeout=min(timeout, 10),
                                     no_direct=not self.vm.direct_available())
                    out2 = self.vm._strip_markers(r2.get("output", ""))
                except Exception:
                    out2 = ""
                if "PIPE=OK" in out2:
                    pre["PIPE"] = "OK"
                    if "UI=RUNNING" in out2:
                        pre["UI"] = "RUNNING"
                    break
                time.sleep(1)
        bridge = self.start(force=True, timeout=timeout)
        steps.append({"ok": bool(bridge.get("ok")), "bridge": bridge})
        ok = bool(bridge.get("ok")) and pre["SERVICE"] == "Running" and pre["PIPE"] == "OK"
        hint = bridge.get("hint") or ""
        if not ok and not hint:
            hint = (f"预检结果：SERVICE={pre['SERVICE']} UI={pre['UI']} PIPE={pre['PIPE']}；"
                    "确认绿色版服务与 MCP 开关已启用")
        # 无人值守场景：setup 成功后直接把宿主机客户端该连的地址带出来，
        # 不必再去 UI 里选 Claude/Codex/其他模式——那三种只生成配置片段。
        try:
            endpoint = f"http://{self._guest_host()}:{self.cfg['bridge_port']}"
        except TunnelError:
            endpoint = ""
        return {
            "ok": ok, "preflight": pre, "steps": steps, "hint": hint,
            "endpoint": endpoint,
            "client_config": {
                "host_tcp": {
                    "url": endpoint,
                    "protocol": "stdio-over-TCP (newline-delimited JSON-RPC)",
                    "note": "宿主机 MCP 客户端连这里；三种 UI 模式无需选择",
                }
            } if endpoint else {},
        }

    def stop(self, timeout: float = 30) -> dict:
        """停止客户机桥接器进程。"""
        guard = _power_guard(self.vm)
        if guard:
            return guard
        port = self.cfg["bridge_port"]
        script = (
            "$p = Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" "
            "| Where-Object { $_.CommandLine -like '*mcp_stdio_bridge.py*' -and "
            f" $_.CommandLine -like '*--listen-port {port}*' }}\n"
            "$killed = 0\n"
            "foreach ($x in $p) { try { Stop-Process -Id $x.ProcessId -Force -ErrorAction Stop; $killed++ } catch {} }\n"
            "Write-Output ('KILLED=' + $killed)\n"
        )
        r = self.vm.run(script, timeout=timeout, no_direct=not self.vm.direct_available())
        out = self.vm._strip_markers(r.get("output", ""))
        return {"ok": r.get("ok", False), "output": self.vm._redact(out.strip())}


__all__ = ["McpTunnel", "TunnelError", "normalize_tunnel_config", "TUNNEL_DEFAULTS",
           "X64dbgBridge", "X64DBG_BRIDGE_DEFAULTS",
           "HttpDebuggerBridge", "HTTPDBG_BRIDGE_DEFAULTS"]
