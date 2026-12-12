# -*- coding: utf-8 -*-
"""
vmware_ext.py — VMware Workstation「生命周期 / 硬件配置 / Tools / 模板」扩展后端

设计约束（与 vmcore.py 一致）：
  * 零第三方依赖：只用标准库 subprocess / urllib / json / re。
  * 同一套返回约定：{ok, ...}，MCP/CLI 直接 json.dumps。

三个后端：
  1) VMCli  —— 本机 vmcli.exe。命令行语法全部按真实 `vmcli <module> <cmd> --help`
               实测校准（注意：网上流传的那份 vmware-mcp 用 -c/-s/-i/-e 选项，
               本机 17.x 的 vmcli 实际是位置参数，照抄会全部失败）。
               vmcli 的 query 输出是 YAML，这里做轻量解析成 dict/list。
  2) VMwareRest —— vmrest 服务（默认 127.0.0.1:8697，Basic Auth）。端点按 Broadcom
               官方文档：POST /api/vms body={name,parentId} 才是克隆；
               PUT /api/vms/{id}/power body 是字符串 "on"/"off"。服务未启动或没配
               凭据时给出明确提示，不影响其它工具。
  3) 工具函数 —— 把 VMCli/VMwareRest 的结果统一包装，供 vmcore.VM 直接调用。

本机路径探测：Program Files / Program Files (x86) / VMRUN_PATH / VMCLI_PATH 环境变量。
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

# vmcli.exe / vmrun.exe 常见安装位置
_CANDIDATE_DIRS = [
    r"C:\Program Files\VMware\VMware Workstation",
    r"C:\Program Files (x86)\VMware\VMware Workstation",
]


def _find_exe(name: str, env_var: str) -> str | None:
    """在环境变量、候选目录、PATH 里定位可执行文件。"""
    env = os.environ.get(env_var)
    if env and Path(env).is_file():
        return env
    for d in _CANDIDATE_DIRS:
        p = Path(d) / name
        if p.is_file():
            return str(p)
    found = shutil.which(name)
    return found


def find_vmcli() -> str | None:
    return _find_exe("vmcli.exe", "VMCLI_PATH")


def safe_rest_port(value, what: str = "VMREST_PORT") -> int:
    """REST 端口必须合法；无效环境变量不能悄悄回退，也不能拼出 http://host:70000。"""
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{what} 必须是 1~65535 的整数：{value!r}")
    if not 1 <= n <= 65535:
        raise ValueError(f"{what} 必须在 1~65535：{n}")
    return n


def find_vmrest_port(default: int = 8697) -> int:
    raw = os.environ.get("VMREST_PORT")
    if raw is None or str(raw).strip() == "":
        return default
    return safe_rest_port(raw)


def vmrest_cfg_path() -> Path | None:
    """凭据文件位置（Broadcom 文档：Windows 在 %USERPROFILE%\\vmrest.cfg）。"""
    for p in (Path(os.environ.get("USERPROFILE", "")) / "vmrest.cfg",
              Path.home() / "vmrest.cfg"):
        try:
            if p.is_file():
                return p
        except OSError:
            pass
    return None


# 自动拉起状态：避免每次请求都探测端口。0=未知/需探测，1=已确认在跑，-1=本次会话已尝试且失败
_VMREST_AUTOSTART = {"state": 0, "pid": None, "attempted": False}

# 只有这些方法的重试是天然幂等的。POST /vms 是克隆，超时后重试会造出两台 VM；
# PUT/DELETE 虽在 HTTP 语义上幂等，但服务端崩溃时机未知时同样可能留下半成品，
# 因此这里一律不自动重试写操作，交给调用方核实状态后再决定。
_RETRY_SAFE_METHODS = frozenset(("GET", "HEAD", "OPTIONS"))


def _no_request_was_sent(exc) -> bool:
    """能否确定请求根本没送达服务端。只有连接被拒 / DNS 失败可以确定。"""
    if isinstance(exc, ConnectionRefusedError):
        return True
    reason = getattr(exc, "reason", None)
    if isinstance(reason, ConnectionRefusedError):
        return True
    text = f"{exc} {reason}".lower()
    return ("refused" in text or "10061" in text
            or "getaddrinfo failed" in text or "name or service not known" in text)


def maybe_start_vmrest(port: int, timeout: float = 6.0) -> dict:
    """
    若 vmrest 未监听且凭据已配置，后台拉起服务并等待端口就绪。
    DETACHED_PROCESS 让它脱离 MCP 父进程，会话结束不会被清理。
    返回 {ok, message}；禁用/无凭据/失败都 ok=False + 说明。
    """
    if os.environ.get("VMREST_NO_AUTOSTART", "").strip() in ("1", "true", "yes"):
        return {"ok": False, "message": "已设 VMREST_NO_AUTOSTART，跳过自动拉起"}
    if not vmrest_cfg_path():
        return {"ok": False, "message": "未找到 vmrest.cfg（凭据未配置），无法自动拉起"}
    if _VMREST_AUTOSTART["state"] == 1:
        return {"ok": True, "message": "vmrest 已在运行"}
    if _VMREST_AUTOSTART["attempted"] and _VMREST_AUTOSTART["state"] == -1:
        return {"ok": False, "message": "本次会话已尝试自动拉起 vmrest 但失败"}

    import socket
    import time

    def listening():
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.4):
                return True
        except OSError:
            return False

    if listening():
        _VMREST_AUTOSTART["state"] = 1
        return {"ok": True, "message": "vmrest 已在运行"}

    exe = _find_exe("vmrest.exe", "VMREST_PATH")
    if not exe:
        return {"ok": False, "message": "找不到 vmrest.exe，无法自动拉起"}
    _VMREST_AUTOSTART["attempted"] = True
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        proc = subprocess.Popen([exe, "-p", str(port)], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                creationflags=flags, close_fds=True)
        _VMREST_AUTOSTART["pid"] = proc.pid
    except Exception as e:
        _VMREST_AUTOSTART["state"] = -1
        return {"ok": False, "message": f"启动 vmrest.exe 失败：{type(e).__name__}: {e}"}

    deadline = time.time() + timeout
    while time.time() < deadline:
        if listening():
            _VMREST_AUTOSTART["state"] = 1
            return {"ok": True, "message": f"已自动启动 vmrest（pid={proc.pid}）"}
        time.sleep(0.3)
    _VMREST_AUTOSTART["state"] = -1
    return {"ok": False, "message": f"vmrest 已启动（pid={proc.pid}）但 {timeout}s 内未监听端口 {port}"}


# --------------------------------------------------------------------------
# vmcli 输出的轻量 YAML 解析
# --------------------------------------------------------------------------
def _scalar(s: str):
    s = s.strip()
    if not s:
        return ""
    if s.lower() in ("true", "false"):
        return s.lower() == "true"
    if s.lower() in ("null", "~", "''", '""'):
        return "" if s.lower() in ("''", '""') else None
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    # 数字（含负数、小数）。带前导零的串（如 007、00:0C 的编号、08 月份）
    # 往往是标识符而非数量，转成 int 会丢信息，保留原字符串。
    if re.fullmatch(r"-?(0|[1-9]\d*)", s):
        return int(s)
    if re.fullmatch(r"-?(0|[1-9]\d*)\.\d+", s):
        return float(s)
    return s


def parse_vmcli_yaml(text: str):
    """把 vmcli query 的 YAML 输出解析成 dict/list。解析不了就原样返回字符串。

    支持：key: value / key: / 列表项 `- ...` / 缩进嵌套 / 列表内字典。
    够用即可——目标是让 AI 拿到结构化数据，而不是完美的 YAML 实现。
    """
    if not text or not text.strip():
        return {}
    lines = []
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        lines.append((indent, raw.strip()))

    def parse_block(i: int, indent: int):
        # 判断这一段是列表还是映射
        is_list = i < len(lines) and lines[i][1].startswith("- ")
        out = [] if is_list else {}
        while i < len(lines):
            ind, content = lines[i]
            if ind < indent:
                break
            if ind > indent:
                # 属于上一个键的嵌套块，外层循环已处理，这里防御性跳过
                i += 1
                continue
            if is_list:
                if not content.startswith("- "):
                    break
                item = content[2:].strip()
                if ":" in item:
                    # 列表内的字典：- key: value
                    d = {}
                    k, _, v = item.partition(":")
                    d[k.strip()] = _scalar(v) if v.strip() else None
                    j = i + 1
                    while j < len(lines) and lines[j][0] > indent:
                        jind, jc = lines[j]
                        if jind == indent + 2 and ":" in jc:
                            kk, _, vv = jc.partition(":")
                            d[kk.strip()] = _scalar(vv) if vv.strip() else None
                        j += 1
                    out.append(d)
                    i = j
                else:
                    out.append(_scalar(item))
                    i += 1
            else:
                if content.startswith("- "):
                    break
                if ":" not in content:
                    i += 1
                    continue
                k, _, v = content.partition(":")
                k = k.strip()
                v = v.strip()
                if v:
                    out[k] = _scalar(v)
                    i += 1
                else:
                    # 嵌套块：看下一行
                    j = i + 1
                    if j < len(lines) and lines[j][0] > indent:
                        child, j = parse_block(j, lines[j][0])
                        out[k] = child
                        i = j
                    else:
                        out[k] = None
                        i += 1
        return out, i

    try:
        data, _ = parse_block(0, lines[0][0])
        return data
    except Exception:
        return text.strip()


# --------------------------------------------------------------------------
# VMCli —— 本机 vmcli.exe 封装
# --------------------------------------------------------------------------
class VMCli:
    """零依赖封装 vmcli.exe。所有子命令参数按本机 help 实测校准。"""

    def __init__(self, vmcli_path: str | None = None, vmx: str | None = None,
                 verbose: bool = False):
        self.path = vmcli_path or find_vmcli()
        self.vmx = vmx
        self.verbose = verbose

    @property
    def available(self) -> bool:
        return bool(self.path and Path(self.path).is_file())

    def _run(self, module: str, command: str, *args,
             vmx: str | None = "__default__", parse: bool = False,
             timeout: float = 90) -> dict:
        """调用 `vmcli [vmx] <module> <command> <args...>`。

        vmx=None 表示不传 vmx（VM Create / VMTemplate Deploy 这类全局命令）；
        vmx="__default__" 表示用 self.vmx。
        """
        if not self.available:
            return {"ok": False, "error": "找不到 vmcli.exe，请确认 VMware Workstation 已安装"}
        target = self.vmx if vmx == "__default__" else vmx
        cmd = [self.path]
        if target:
            cmd.append(str(target))
        cmd += [module, command] + [str(a) for a in args]
        if self.verbose:
            print("[vmcli]", " ".join(cmd), file=__import__("sys").stderr, flush=True)
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"vmcli 超时（{timeout}s）",
                    "command": f"{module} {command}"}
        except OSError as e:
            # 可执行文件损坏/被占用/权限不足时 subprocess 抛 OSError；
            # 若漏掉，MCP 的 call_tool 会把 traceback 回给客户端。
            return {"ok": False, "error": f"vmcli 启动失败：{type(e).__name__}: {e}",
                    "command": f"{module} {command}"}
        out = ((p.stdout or "") + (p.stderr or "")).strip()
        rc = p.returncode
        if rc is None:
            rc = -1
        if rc > 2 ** 31:
            rc -= 2 ** 32
        result = {"ok": rc == 0, "rc": rc, "command": f"{module} {command}"}
        if out:
            # vmcli 失败时常把错误写到 stdout，成功时 stdout 是 YAML
            result["output"] = out
            if rc == 0 and parse:
                result["data"] = parse_vmcli_yaml(out)
        return result

    # ---------------- 通用电源（与 vmrun 等价，此处作为补充） ----------------
    def power_query(self): return self._run("Power", "query", parse=True)
    def power_start(self): return self._run("Power", "Start")
    def power_stop(self): return self._run("Power", "Stop")
    def power_pause(self): return self._run("Power", "Pause")
    def power_unpause(self): return self._run("Power", "Unpause")
    def power_reset(self): return self._run("Power", "Reset")
    def power_suspend(self): return self._run("Power", "Suspend")

    # ---------------- 芯片组（CPU / 内存） ----------------
    def chipset_query(self): return self._run("Chipset", "query", parse=True)
    def chipset_set_cpu(self, count: int): return self._run("Chipset", "SetVCpuCount", count)
    def chipset_set_memory(self, size_mb: int): return self._run("Chipset", "SetMemSize", size_mb)
    def chipset_set_cores(self, cores: int): return self._run("Chipset", "SetCoresPerSocket", cores)
    def chipset_set_threads(self, threads: int):
        return self._run("Chipset", "SetSimultaneousThreads", threads)

    # ---------------- 磁盘 ----------------
    def disk_query(self): return self._run("Disk", "query", parse=True)
    def disk_create(self, filepath: str, size_gb: int, disk_type: int = 0,
                    adapter: str = "scsi", require_confirm: bool = True):
        return self._run("Disk", "Create", "-f", filepath, "-a", adapter,
                         "-s", size_gb, "-t", disk_type)
    def disk_extend(self, disk_label: str, new_size_gb: int):
        # vmcli Disk Extend 要的是扇区数不是 GB，1GB=2097152 扇区（512B）
        sectors = int(new_size_gb) * 2097152
        return self._run("Disk", "Extend", disk_label, sectors)
    def disk_purge(self, disk_label: str): return self._run("Disk", "Purge", disk_label)
    def disk_present(self, disk_label: str): return self._run("Disk", "IsPresent", disk_label)

    # ---------------- 网卡（Ethernet） ----------------
    def nic_query(self): return self._run("Ethernet", "query", parse=True)
    def nic_set_connection(self, label: str, conn_type: str):
        return self._run("Ethernet", "SetConnectionType", label, conn_type)
    def nic_set_network(self, label: str, name: str):
        return self._run("Ethernet", "SetNetworkName", label, name)
    def nic_set_present(self, label: str, present: bool):
        return self._run("Ethernet", "SetPresent", label, str(present).lower())
    def nic_set_connected(self, label: str, connected: bool):
        return self._run("Ethernet", "SetStartConnected", label, str(connected).lower())
    def nic_set_device(self, label: str, device: str):
        return self._run("Ethernet", "SetVirtualDevice", label, device)
    def nic_purge(self, label: str): return self._run("Ethernet", "Purge", label)

    # ---------------- 共享文件夹（HGFS） ----------------
    def hgfs_query(self): return self._run("HGFS", "query", parse=True)
    def hgfs_set_enabled(self, label: str, enabled: bool):
        return self._run("HGFS", "SetEnabled", label, str(enabled).lower())
    def hgfs_set_path(self, label: str, path: str):
        return self._run("HGFS", "SetHostPath", label, path)
    def hgfs_set_name(self, label: str, name: str):
        return self._run("HGFS", "SetGuestName", label, name)
    def hgfs_set_read(self, label: str, read: bool):
        return self._run("HGFS", "SetReadAccess", label, str(read).lower())
    def hgfs_set_write(self, label: str, write: bool):
        return self._run("HGFS", "SetWriteAccess", label, str(write).lower())
    def hgfs_set_present(self, label: str, present: bool):
        return self._run("HGFS", "SetPresent", label, str(present).lower())

    # ---------------- 串口 / SATA / NVMe ----------------
    def serial_query(self): return self._run("Serial", "Query", parse=True)
    def serial_set_present(self, label: str, present: bool):
        return self._run("Serial", "SetPresent", label, str(present).lower())
    def serial_purge(self, label: str): return self._run("Serial", "Purge", label)

    def sata_query(self): return self._run("Sata", "query", parse=True)
    def sata_set_present(self, label: str, present: bool):
        return self._run("Sata", "SetPresent", label, str(present).lower())
    def sata_purge(self, label: str): return self._run("Sata", "Purge", label)

    def nvme_query(self): return self._run("Nvme", "query", parse=True)
    def nvme_set_present(self, label: str, present: bool):
        return self._run("Nvme", "SetPresent", label, str(present).lower())
    def nvme_purge(self, label: str): return self._run("Nvme", "Purge", label)

    # ---------------- VProbes ----------------
    def vprobes_query(self): return self._run("VProbes", "Query", parse=True)
    def vprobes_set_enabled(self, enabled: bool):
        return self._run("VProbes", "SetEnabled", str(enabled).lower())
    def vprobes_load(self, script: str): return self._run("VProbes", "Load", script)
    def vprobes_reset(self): return self._run("VProbes", "Reset")

    # ---------------- 配置参数 ----------------
    def config_query(self): return self._run("ConfigParams", "query", parse=True)
    def config_set(self, key: str, value: str):
        return self._run("ConfigParams", "SetEntry", key, value)

    # ---------------- Tools ----------------
    def tools_query(self): return self._run("Tools", "Query", parse=True)
    def tools_install(self): return self._run("Tools", "Install", timeout=300)
    def tools_upgrade(self): return self._run("Tools", "Upgrade", timeout=300)

    # ---------------- 模板 / 新建 VM ----------------
    def template_create(self, template_path: str, name: str):
        return self._run("VMTemplate", "Create", "-p", template_path, "-n", name)
    def template_deploy(self, template_path: str, dest_path: str | None = None):
        # vmcli 17.x: VMTemplate Deploy -p <template> （目标目录可选，见 --help）
        args = ["-p", template_path]
        if dest_path:
            args += ["-d", dest_path]
        return self._run("VMTemplate", "Deploy", *args, vmx=None)
    def vm_create(self, name: str, dir_path: str, guest_type: str = "windows9-64"):
        return self._run("VM", "Create", "-n", name, "-d", dir_path,
                         "-g", guest_type, vmx=None)

    # ---------------- 快照（vmcli 版，uid 与 vmrun 名称不同，作为补充） ----------------
    def snapshot_query(self): return self._run("Snapshot", "query", parse=True)
    def snapshot_take(self, name: str):
        return self._run("Snapshot", "Take", name)
    def snapshot_delete(self, uid: str, delete_children: bool = False):
        args = ["-d", uid] if delete_children else [uid]
        return self._run("Snapshot", "Delete", *args)
    def snapshot_revert(self, uid: str): return self._run("Snapshot", "Revert", uid)

    # ---------------- 屏幕 / 分辨率 ----------------
    def mks_query(self): return self._run("MKS", "query", parse=True)
    def mks_resolution(self, width: int, height: int):
        return self._run("MKS", "SetGuestResolution", width, height)
    def mks_screenshot(self, filename: str):
        return self._run("MKS", "captureScreenshot", filename)


# --------------------------------------------------------------------------
# VMwareRest —— vmrest REST API（标准库 urllib）
# --------------------------------------------------------------------------
class VMwareRest:
    """零依赖 REST 客户端。服务未启动/未配置凭据时所有方法返回 ok=False + 明确提示。"""

    def __init__(self, host: str = "127.0.0.1", port: int | None = None,
                 username: str | None = None, password: str | None = None,
                 timeout: float = 15):
        self.host = os.environ.get("VMREST_HOST", host)
        self.port = find_vmrest_port() if port in (None, "", 0) else safe_rest_port(port, "port")
        self.username = username if username is not None else os.environ.get("VMREST_USERNAME", "")
        self.password = password if password is not None else os.environ.get("VMREST_PASSWORD", "")
        self.timeout = timeout
        self.base = f"http://{self.host}:{self.port}/api"

    def request(self, method: str, path: str, body=None,
                autostart: bool = True) -> dict:
        """发一个 REST 请求。

        autostart=True（默认）：连接失败时尝试拉起 vmrest.exe 后重试一次，适合实际业务调用。
        autostart=False：纯探测（如 vm_capabilities），连不上立即返回，不启动服务、不等待。
        """
        import urllib.request
        import urllib.error

        # path 的后段可能来自用户传入的 vm_id / folder_id。原样拼进 URL 时，
        # '../'、'?'、'#' 等会改变实际请求的端点，必须在这里统一挡住。
        if (not isinstance(path, str) or not path.startswith("/")
                or any(ch in path for ch in ("?", "#", "\\", "\x00", "\r", "\n"))
                or any(seg in ("..", ".") for seg in path.split("/"))):
            return {"ok": False, "error": f"非法 REST 路径：{path!r}"}

        url = self.base + path
        data = None
        headers = {"Accept": "application/vnd.vmware.vmw.rest-v1+json"}
        if body is not None:
            raw = body if isinstance(body, str) else json.dumps(body)
            data = raw.encode("utf-8")
            headers["Content-Type"] = "application/vnd.vmware.vmw.rest-v1+json"
        if self.username:
            token = base64.b64encode(f"{self.username}:{self.password}".encode()).decode()
            headers["Authorization"] = "Basic " + token
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                payload = resp.read().decode("utf-8", "replace")
                # 服务端返回 200 但正文不是 JSON（代理拦截页、旧版 vmrest 的纯文本）
                # 不等于"REST 不可用"。旧实现让 JSONDecodeError 落进外层 except，
                # 继而触发自动拉起并给出"服务未启动"的误导，明明请求已经成功。
                parsed, non_json = None, False
                if payload.strip():
                    try:
                        parsed = json.loads(payload)
                    except json.JSONDecodeError:
                        non_json = True
                out = {"ok": True, "status": resp.status, "data": parsed}
                if non_json:
                    out["non_json"] = True
                    out["raw"] = payload[:300]
                return out
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")
            if e.code in (401, 403):
                hint = ("用户名/密码不对，或环境变量 VMREST_USERNAME/VMREST_PASSWORD "
                        "与 vmrest.cfg 里的凭据不一致。可运行 "
                        r'"C:\Program Files\VMware\VMware Workstation\vmrest.exe" -C 重设凭据。')
                return {"ok": False, "status": e.code,
                        "error": f"REST 认证失败（HTTP {e.code}）：{hint}"}
            return {"ok": False, "status": e.code,
                    "error": f"REST {method} {path} 失败（HTTP {e.code}）：{detail[:300]}"}
        except Exception as e:
            ename = type(e).__name__
            # 连接被重置：vmrest 1.3.1 在写操作（如 PUT /vms/{id}）后用 uiProxy.ReloadUIVMState
            # 刷新 UI 时会 panic（exit status 5），导致响应未送达，但配置通常已实际写入。
            if ename in ("RemoteDisconnected", "ConnectionResetError") or "closed connection" in str(e).lower():
                hint = ("连接被重置。若是写操作，vmrest 1.3.x 可能在配置写入后刷新 UI 时崩溃"
                        "（VMware 服务端缺陷）——请用 vm_hardware/chipset query 或 vm_get 复核实际值，"
                        "不要盲目重试；若服务卡住，重启 vmrest.exe 即可恢复。")
                return {"ok": False, "error": f"REST 连接被重置（{ename}: {e}）。{hint}"}
            # 连不上：纯探测模式立即返回，不触发自动拉起（避免能力探测卡 6 秒）
            if not autostart:
                return {"ok": False, "error": f"REST 不可用（探测模式）：{ename}: {e}"}
            # 写操作只有在"能确定请求没送达"时才可安全重试。超时 / 未知网络错误
            # 时服务端可能已经执行完毕，自动重试会克隆出第二台 VM 或重复删网卡。
            method_u = method.upper()
            if method_u not in _RETRY_SAFE_METHODS and not _no_request_was_sent(e):
                hint = (f"{method_u} 是写操作，且失败（{ename}: {e}）无法确定请求是否已送达服务端；"
                        "为避免重复执行（例如重复克隆虚拟机），未自动重试。"
                        "请先用对应的 query/list 核实实际状态，确认未生效后再手动重试。")
                return {"ok": False, "error": hint, "retry_skipped": True}
            # 连不上：尝试自动拉起服务后重试一次
            started = maybe_start_vmrest(self.port, timeout=6.0)
            if started.get("ok"):
                try:
                    with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                        payload = resp.read().decode("utf-8", "replace")
                        parsed, non_json = None, False
                        if payload.strip():
                            try:
                                parsed = json.loads(payload)
                            except json.JSONDecodeError:
                                non_json = True
                        out = {"ok": True, "status": resp.status, "data": parsed,
                               "autostarted": True}
                        if non_json:
                            out["non_json"] = True
                            out["raw"] = payload[:300]
                        return out
                except urllib.error.HTTPError as e2:
                    detail = e2.read().decode("utf-8", "replace")
                    if e2.code in (401, 403):
                        return {"ok": False, "status": e2.code,
                                "error": f"REST 认证失败（HTTP {e2.code}）：凭据与 vmrest.cfg 不一致，"
                                         f"检查 VMREST_USERNAME/VMREST_PASSWORD。"}
                    return {"ok": False, "status": e2.code,
                            "error": f"REST {method} {path} 失败（HTTP {e2.code}）：{detail[:300]}"}
                except Exception as e2:
                    return {"ok": False, "error": f"自动拉起后请求仍失败：{type(e2).__name__}: {e2}"}
            hint = (f"vmrest 服务未启动，且自动拉起未成功（{started.get('message', '')}）。"
                    r'"C:\Program Files\VMware\VMware Workstation\vmrest.exe" -C 配置凭据后'
                    r'再运行 vmrest.exe；或设 VMREST_USERNAME/VMREST_PASSWORD 环境变量。')
            return {"ok": False, "error": f"REST 不可用：{ename}: {e}。{hint}"}

    # ---- VM 生命周期 ----
    def vm_list(self): return self.request("GET", "/vms")
    def vm_get(self, vm_id: str): return self.request("GET", f"/vms/{vm_id}")
    def vm_clone(self, parent_id: str, name: str):
        # 官方端点：POST /api/vms  body={"name":..., "parentId":...}
        return self.request("POST", "/vms", {"name": name, "parentId": parent_id})
    def vm_delete(self, vm_id: str): return self.request("DELETE", f"/vms/{vm_id}")
    def vm_update(self, vm_id: str, cpu: int | None = None, memory_mb: int | None = None):
        # 官方 VMParameter schema：{"processors": 8, "memory": 8192}（扁平，非嵌套 cpu 对象）
        if cpu is not None and cpu <= 0:
            return {"ok": False, "error": "CPU 数必须 > 0"}
        if memory_mb is not None and memory_mb <= 0:
            return {"ok": False, "error": "内存 MB 必须 > 0"}
        if cpu is None and memory_mb is None:
            return {"ok": False, "error": "vm update 需指定 cpu 或 memory_mb 至少一个"}
        settings = {}
        if cpu is not None:
            settings["processors"] = cpu
        if memory_mb is not None:
            settings["memory"] = memory_mb
        return self.request("PUT", f"/vms/{vm_id}", settings)

    def power_get(self, vm_id: str): return self.request("GET", f"/vms/{vm_id}/power")
    def power_set(self, vm_id: str, state: str):
        # 官方：PUT body 是 JSON 字符串 "on"/"off"/"shutdown"/"suspend"/"pause"/"unpause"
        # request() 对 str body 原样发送，所以这里先 json.dumps 成带引号的字面量。
        return self.request("PUT", f"/vms/{vm_id}/power", json.dumps(state))

    def nic_list(self, vm_id: str): return self.request("GET", f"/vms/{vm_id}/nic")
    def nic_create(self, vm_id: str, nic_type: str = "nat"):
        return self.request("POST", f"/vms/{vm_id}/nic", {"type": nic_type})
    def nic_delete(self, vm_id: str, index: int):
        return self.request("DELETE", f"/vms/{vm_id}/nic/{index}")

    def ip_get(self, vm_id: str): return self.request("GET", f"/vms/{vm_id}/ip")
    def folder_list(self, vm_id: str):
        return self.request("GET", f"/vms/{vm_id}/sharedfolders")
    def folder_create(self, vm_id: str, folder_id: str, host_path: str, flags: int = 0):
        return self.request("POST", f"/vms/{vm_id}/sharedfolders",
                            {"id": folder_id, "hostPath": host_path, "flags": flags})
    def folder_delete(self, vm_id: str, folder_id: str):
        return self.request("DELETE", f"/vms/{vm_id}/sharedfolders/{folder_id}")

    def network_list(self): return self.request("GET", "/vmnet")
    def portforward_list(self, vmnet: str):
        return self.request("GET", f"/vmnet/{vmnet}/portforward")
    @staticmethod
    def _port(value, what: str) -> int:
        """端口 0/65536 会生成无效 URL，直接给出可读错误而不是让 vmrest 报 500。"""
        try:
            n = int(value)
        except (TypeError, ValueError):
            raise ValueError(f"{what} 必须是 1~65535 的整数：{value!r}")
        if not 1 <= n <= 65535:
            raise ValueError(f"{what} 必须在 1~65535：{n}")
        return n

    def portforward_set(self, vmnet: str, protocol: str, port: int,
                        guest_ip: str, guest_port: int):
        proto = str(protocol or "").lower()
        if proto not in ("tcp", "udp"):
            raise ValueError(f"protocol 只能是 tcp 或 udp：{protocol!r}")
        p, gp = self._port(port, "port"), self._port(guest_port, "guest_port")
        return self.request("PUT", f"/vmnet/{vmnet}/portforward/{proto}/{p}",
                            {"guestIp": guest_ip, "guestPort": gp})
    def portforward_delete(self, vmnet: str, protocol: str, port: int):
        proto = str(protocol or "").lower()
        if proto not in ("tcp", "udp"):
            raise ValueError(f"protocol 只能是 tcp 或 udp：{protocol!r}")
        return self.request("DELETE", f"/vmnet/{vmnet}/portforward/{proto}/{self._port(port, 'port')}")
