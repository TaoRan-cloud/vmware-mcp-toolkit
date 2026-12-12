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

# argv 控制字符防护：严格模式拒绝一切 C0 控制字符与 DEL（含 \n\r\t）；
# 宽松模式（VProbes 脚本正文）允许 \n\r\t，仍拒绝其余控制字符与 Unicode 格式字符。
_CTRL_STRICT_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
# REST URL 路径专用：C0/C1/DEL 控制字符会在 urllib 编码时抛 UnicodeEncodeError，
# NBSP/全角斜杠/零宽/方向标记等 Unicode 危险字符会改变端点语义或显示欺骗，
# 都必须在拼 URL 前友好拒绝（与 vmcore._safe_rest_id 的口径一致）。
_REST_PATH_BAD_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f"         # C0 + DEL + C1
    r"\u00a0\uff0f\uff3c"           # NBSP / 全角斜杠 / 全角反斜杠
    r"\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]"
)

# vmcli.exe / vmrun.exe 常见安装位置
_CANDIDATE_DIRS = [
    r"C:\Program Files\VMware\VMware Workstation",
    r"C:\Program Files (x86)\VMware\VMware Workstation",
]
# REST 响应体上限：恶意/异常服务端返回超大正文时不能把 MCP 进程内存吃光。
_MAX_REST_BODY = 4 * 1024 * 1024
_MAX_REST_ERROR = 64 * 1024
# vmcli query 的输出同样是"外部进程可控"的：旧实现把 stdout/stderr 全量塞进
# result["output"]，再被 MCP 原样 json.dumps，一次 query 刷屏就能撑爆响应。
_MAX_VMCLI_OUTPUT = 256 * 1024


def _safe_host(value, what: str = "host") -> str:
    """校验 REST host：只允许主机名/IP，拒绝 scheme、端口、路径、空白与控制字符。

    base URL 形如 ``http://{host}:{port}/api``。host 若带 scheme（http://evil）、
    端口（127.0.0.1:9999）、路径（a/b）或空白，会拼出畸形 URL：轻则请求永远
    失败却报告"服务未启动"，重则把请求打到任意主机（SSRF 风险）。host 来自
    环境变量 VMREST_HOST 或构造参数，必须在拼 URL 前收敛成单个主机名。
    """
    if not isinstance(value, str):
        raise ValueError(f"{what} 必须是字符串：{value!r}")
    host = value.strip()
    if not host:
        raise ValueError(f"{what} 不能为空")
    # IPv6 字面量允许方括号与冒号；其余场景 host 只能由字母数字/点/连字符/下划线组成。
    if host.startswith("["):
        # [::1] 形式：允许十六进制与冒号，但必须正确闭合且不残留后缀。
        if not re.fullmatch(r"\[[0-9A-Fa-f:.]+\]", host):
            raise ValueError(f"{what} 不是合法 IPv6 字面量：{value!r}")
        return host
    if not re.fullmatch(r"[A-Za-z0-9._-]+", host):
        # 给出具体原因，避免用户对着畸形 URL 猜哪里写错。
        if "://" in host:
            raise ValueError(f"{what} 不能包含 URL scheme（如 http://）：{value!r}")
        if any(ch in host for ch in (":", "/", "\\")):
            raise ValueError(f"{what} 不能包含端口或路径分隔符：{value!r}")
        if any(ch.isspace() for ch in host):
            raise ValueError(f"{what} 不能包含空白：{value!r}")
        raise ValueError(f"{what} 只能包含字母、数字、点、连字符和下划线：{value!r}")
    return host


def _as_int_exact(value, what: str):
    """把值严格转成整数：拒绝 bool、非整数浮点、非法字符串与溢出。

    多个端口/硬件数值 helper 过去用裸 int(value)，导致 float 1.9 被静默截断成 1，
    而字符串 '1.9' 却抛错——同一种意图两种写法结果相反，且会悄悄改变用户指定的
    端口/CPU/内存。统一在这里收口：接受整数、整数值浮点、纯数字字符串。
    非法输入抛 ValueError（vmware_ext 层沿用 ValueError 语义，与既有调用方一致）。
    """
    if isinstance(value, bool):
        raise ValueError(f"{what} 必须是整数：{value!r}")
    # 非整数浮点直接拒绝，不静默截断（NaN/inf 的 is_integer() 为 False，也在此拦下）
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(f"{what} 必须是整数，不能是小数：{value!r}")
    if isinstance(value, int):
        return value
    # 字符串只接受 ASCII 十进制：int('１２３')==123 会静默把全角数字当正常值，
    # 与 MCP 层 / CLI 层的 ASCII-only 校验不一致。显式白名单避免这类意外。
    if isinstance(value, str) and not re.fullmatch(r"[+-]?[0-9]+", value.strip()):
        raise ValueError(f"{what} 必须是整数：{value!r}")
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{what} 必须是整数：{value!r}")


# timeout 的 ASCII 浮点白名单：float('１０')==10.0 会把全角数字静默当正常值，
# 与项目其余处 ASCII-only 策略不一致。指数/正负号/小数点均按标准 JSON 数字放行。
_ASCII_FLOAT_RE = re.compile(
    r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def _as_timeout(value, what: str = "timeout", maximum: float = 3600.0) -> float:
    """严格解析 timeout：拒绝 bool、全角/阿拉伯数字、NaN/inf、非正数与超限。

    抛 ValueError；调用方按各自语义转成 dict 错误或继续抛。
    """
    if isinstance(value, bool):
        raise ValueError(f"{what} 必须是有限正数：{value!r}")
    if isinstance(value, str) and not _ASCII_FLOAT_RE.fullmatch(value.strip()):
        raise ValueError(f"{what} 必须是有限正数：{value!r}")
    try:
        t = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{what} 必须是有限正数：{value!r}")
    if not __import__("math").isfinite(t) or t <= 0 or t > maximum:
        raise ValueError(f"{what} 必须是 0~{maximum:g} 的有限正数：{value!r}")
    return t


def _read_capped(stream, limit: int) -> str:
    """分块读取并截断，避免 r.read() 无上限吞内存。stream 也可是已读出的 bytes。"""
    if isinstance(stream, (bytes, bytearray, str)):
        # 调用方可能直接传已拼好的字符串（如 vmcli 的 stdout+stderr），
        # 统一按 UTF-8 字节计上限，避免 str 落进下面的流分支触发 AttributeError。
        raw = stream.encode("utf-8", errors="replace") if isinstance(stream, str) else bytes(stream)
        truncated = len(raw) > limit
        raw = raw[:limit]
    else:
        buf = bytearray()
        while len(buf) < limit + 1:
            try:
                chunk = stream.read(min(65536, limit + 1 - len(buf)))
            except TypeError:
                # 测试 stub / 非标准流可能只实现 read() 无参数版本
                chunk = stream.read()
            if not chunk:
                break
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8", errors="replace")
            buf.extend(chunk)
        truncated = len(buf) > limit
        raw = bytes(buf[:limit])
    text = raw.decode("utf-8", errors="replace")
    return text + ("\n...（响应体过大，已截断）..." if truncated else "")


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
    n = _as_int_exact(value, what)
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

    import socket
    import time

    def listening():
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.4):
                return True
        except OSError:
            return False

    # 缓存的"已运行"必须复核：vmrest 1.3.x 写配置后可能 panic 退出，
    # 旧实现此后一直跳过自动拉起，后续请求全部失败且提示"服务未启动"，
    # 明明本会话有凭据、有能力自愈。发现端口不再监听就清除缓存重新拉起。
    if _VMREST_AUTOSTART["state"] == 1:
        if listening():
            return {"ok": True, "message": "vmrest 已在运行"}
        _VMREST_AUTOSTART.update({"state": 0, "pid": None, "attempted": False})
    if _VMREST_AUTOSTART["attempted"] and _VMREST_AUTOSTART["state"] == -1:
        return {"ok": False, "message": "本次会话已尝试自动拉起 vmrest 但失败"}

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
    # 用显式 [0-9] 而非 \d：\d 会匹配全角/阿拉伯数字，int('1２')==12、
    # float('2.５')==2.5，会把污染值静默转成数值，与项目其余处 ASCII-only
    # 策略不一致（vmcore._is_ascii_number 等反复修过同一类坑）。
    if re.fullmatch(r"-?(0|[1-9][0-9]*)", s):
        return int(s)
    if re.fullmatch(r"-?(0|[1-9][0-9]*)\.[0-9]+", s):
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

    @staticmethod
    def _positive(value, what: str, maximum: int = 10 ** 9) -> int:
        """硬件数值参数：必须是正整数，拒绝 bool/非整数浮点/越界。
        直接调 VMCli 的脚本不经 MCP schema，必须有这一层兜底。"""
        n = _as_int_exact(value, what)
        if n <= 0 or n > maximum:
            raise ValueError(f"{what} 必须在 1~{maximum}：{n}")
        return n

    @staticmethod
    def _nonneg_type(value, maximum: int = 64) -> int:
        """disk_type 这类允许 0 的枚举数值。"""
        n = _as_int_exact(value, "disk_type")
        if n < 0 or n > maximum:
            raise ValueError(f"disk_type 必须在 0~{maximum}：{n}")
        return n

    def _run(self, module: str, command: str, *args,
             vmx: str | None = "__default__", parse: bool = False,
             timeout: float = 90, multiline: bool = False) -> dict:
        """调用 `vmcli [vmx] <module> <command> <args...>`。

        vmx=None 表示不传 vmx（VM Create / VMTemplate Deploy 这类全局命令）；
        vmx="__default__" 表示用 self.vmx。
        multiline=True 时允许参数含换行（仅 VProbes Load 的脚本文本需要）。
        """
        if not self.available:
            return {"ok": False, "error": "找不到 vmcli.exe，请确认 VMware Workstation 已安装"}
        try:
            timeout = _as_timeout(timeout, "vmcli timeout")
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        target = self.vmx if vmx == "__default__" else vmx
        cmd = [self.path]
        if target:
            cmd.append(str(target))
        cmd += [module, command]
        # 所有参数拼进 argv 前统一校验控制字符：NUL 会让 subprocess.run 抛
        # ValueError（"embedded null character"）泄漏到 MCP；换行/回车会破坏
        # vmcli 的参数边界与日志。WinPath（如 C:\x）中的反斜杠是合法的，不拦。
        # 仅 VProbes Load 的脚本正文（multiline=True）允许 \n/\r。
        for i, a in enumerate(args):
            s = a if isinstance(a, str) else str(a)
            if "\x00" in s:
                return {"ok": False, "error": f"{module}/{command} 第 {i + 1} 个参数含 NUL 字符"}
            bad = _CTRL_RE.search(s) if multiline else _CTRL_STRICT_RE.search(s)
            if bad:
                return {"ok": False, "error": f"{module}/{command} 第 {i + 1} 个参数含控制字符"
                                              f"（U+{ord(bad.group()):04X}）"}
            cmd.append(s)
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
        # 外部进程输出先限长再做 YAML 解析：既控制 MCP 响应体积，也避免
        # parse_vmcli_yaml 对异常大输出做无意义的全量扫描。
        out = _read_capped(((p.stdout or "") + (p.stderr or "")).strip(),
                           _MAX_VMCLI_OUTPUT)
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
    def chipset_set_cpu(self, count: int):
        return self._run("Chipset", "SetVCpuCount", self._positive(count, "CPU 数", 4096))
    def chipset_set_memory(self, size_mb: int):
        return self._run("Chipset", "SetMemSize", self._positive(size_mb, "内存 MB", 1024 * 1024))
    def chipset_set_cores(self, cores: int):
        return self._run("Chipset", "SetCoresPerSocket", self._positive(cores, "核心数", 4096))
    def chipset_set_threads(self, threads: int):
        return self._run("Chipset", "SetSimultaneousThreads", self._positive(threads, "线程数", 4096))

    # ---------------- 磁盘 ----------------
    def disk_query(self): return self._run("Disk", "query", parse=True)
    def disk_create(self, filepath: str, size_gb: int, disk_type: int = 0,
                    adapter: str = "scsi", require_confirm: bool = True):
        return self._run("Disk", "Create", "-f", filepath, "-a", adapter,
                         "-s", self._positive(size_gb, "size_gb", 1024 * 1024),
                         "-t", self._nonneg_type(disk_type))
    def disk_extend(self, disk_label: str, new_size_gb: int):
        # vmcli Disk Extend 要的是扇区数不是 GB，1GB=2097152 扇区（512B）
        sectors = self._positive(new_size_gb, "size_gb", 1024 * 1024) * 2097152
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
    def vprobes_load(self, script: str): return self._run("VProbes", "Load", script, multiline=True)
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
        return self._run("MKS", "SetGuestResolution",
                         self._positive(width, "width", 16384),
                         self._positive(height, "height", 16384))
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
        # 环境变量与构造参数都要过同一校验：VMREST_HOST 写错（带了 http://
        # 或端口）时抛可读 ValueError，由 VM.rest() 转成 VMError，不再拼出畸形 URL。
        self.host = _safe_host(os.environ.get("VMREST_HOST", host), "VMREST_HOST/host")
        self.port = find_vmrest_port() if port in (None, "", 0) else safe_rest_port(port, "port")
        self.username = username if username is not None else os.environ.get("VMREST_USERNAME", "")
        self.password = password if password is not None else os.environ.get("VMREST_PASSWORD", "")
        # timeout 来自直接构造 VMwareRest 的调用；NaN/负数/超大值/全角数字
        # 会让 urlopen 卡死或静默接受污染值，统一走严格解析。
        self.timeout = _as_timeout(timeout, "timeout")
        self.base = f"http://{self.host}:{self.port}/api"

    def request(self, method: str, path: str, body=None,
                autostart: bool = True) -> dict:
        """发一个 REST 请求。

        autostart=True（默认）：连接失败时尝试拉起 vmrest.exe 后重试一次，适合实际业务调用。
        autostart=False：纯探测（如 vm_capabilities），连不上立即返回，不启动服务、不等待。
        """
        import urllib.request
        import urllib.error

        # path 的后段可能来自用户传入的 vm_id / folder_id / vmnet。原样拼进 URL 时，
        # '../'、'?'、'#'、空格等会改变实际请求的端点或让 urllib 抛 InvalidURL，
        # 必须在这里统一挡住（含一切控制字符——它们会破坏请求行）。
        # C1(0x80~0x9F)、NBSP、零宽/方向字符能过简单的 ord<127 检查，却会在
        # urllib 拼 URL 时抛 UnicodeEncodeError，被外层 catch 成误导性的
        # "REST 不可用（探测模式）"。统一用专用正则在入口友好拒绝。
        if (not isinstance(path, str) or not path.startswith("/")
                or any(ch in path for ch in ("?", "#", "\\", " "))
                or _REST_PATH_BAD_RE.search(path)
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
                payload = _read_capped(resp, _MAX_REST_BODY)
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
            detail = _read_capped(e.read(), _MAX_REST_ERROR)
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
                        payload = _read_capped(resp, _MAX_REST_BODY)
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
                    detail = _read_capped(e2.read(), _MAX_REST_ERROR)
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
        # 用显式的 (值, 上限) 对，而不是 `val is cpu`：后者是对象身份比较，
        # Python 小整数驻留（cpu=4 与 memory_mb=4 常是同一个对象）会让"内存 MB"
        # 这一轮也拿到 CPU 的 4096 上限，把合法的大内存误判为超限。
        for what, val, cap in (("CPU 数", cpu, 4096),
                               ("内存 MB", memory_mb, 1024 * 1024)):
            if val is None:
                continue
            if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                return {"ok": False, "error": f"{what} 必须是正整数：{val!r}"}
            if val > cap:
                return {"ok": False, "error": f"{what} 不能超过 {cap}：{val}"}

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
        # 非法 state 直接给提示，避免把任意用户输入发给 REST 服务端。
        allowed = ("on", "off", "shutdown", "suspend", "pause", "unpause", "reset")
        s = str(state or "").strip().lower()
        if s not in allowed:
            return {"ok": False, "error": f"power state 必须是 {', '.join(allowed)} 之一，实际 {state!r}"}
        # request() 对 str body 原样发送，所以这里先 json.dumps 成带引号的字面量。
        return self.request("PUT", f"/vms/{vm_id}/power", json.dumps(s))

    def nic_list(self, vm_id: str): return self.request("GET", f"/vms/{vm_id}/nic")
    def nic_create(self, vm_id: str, nic_type: str = "nat"):
        return self.request("POST", f"/vms/{vm_id}/nic", {"type": nic_type})
    def nic_delete(self, vm_id: str, index: int):
        # index 会拼进 URL 路径段；负数/非整数会生成无效端点。
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            return {"ok": False, "error": f"nic index 必须是非负整数：{index!r}"}
        return self.request("DELETE", f"/vms/{vm_id}/nic/{index}")

    def ip_get(self, vm_id: str): return self.request("GET", f"/vms/{vm_id}/ip")
    def folder_list(self, vm_id: str):
        return self.request("GET", f"/vms/{vm_id}/sharedfolders")
    def folder_create(self, vm_id: str, folder_id: str, host_path: str, flags: int = 0):
        if isinstance(flags, bool) or not isinstance(flags, int) or flags < 0:
            return {"ok": False, "error": f"flags 必须是非负整数：{flags!r}"}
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
        n = _as_int_exact(value, what)
        if not 1 <= n <= 65535:
            raise ValueError(f"{what} 必须在 1~65535：{n}")
        return n

    @staticmethod
    def _ipv4(value, what: str) -> str:
        """校验 IPv4 字面量：非法 IP 发给 vmrest 只会得到含糊的 400。"""
        if not isinstance(value, str):
            raise ValueError(f"{what} 必须是 IPv4 字符串：{value!r}")
        ip = value.strip()
        try:
            import ipaddress
            parsed = ipaddress.ip_address(ip)
        except ValueError:
            raise ValueError(f"{what} 必须是合法 IPv4：{value!r}")
        if parsed.version != 4:
            raise ValueError(f"{what} 必须是 IPv4（收到 IPv6）：{value!r}")
        return ip

    def portforward_set(self, vmnet: str, protocol: str, port: int,
                        guest_ip: str, guest_port: int):
        proto = str(protocol or "").lower()
        if proto not in ("tcp", "udp"):
            raise ValueError(f"protocol 只能是 tcp 或 udp：{protocol!r}")
        p, gp = self._port(port, "port"), self._port(guest_port, "guest_port")
        ip = self._ipv4(guest_ip, "guest_ip")
        return self.request("PUT", f"/vmnet/{vmnet}/portforward/{proto}/{p}",
                            {"guestIp": ip, "guestPort": gp})
    def portforward_delete(self, vmnet: str, protocol: str, port: int):
        proto = str(protocol or "").lower()
        if proto not in ("tcp", "udp"):
            raise ValueError(f"protocol 只能是 tcp 或 udp：{protocol!r}")
        return self.request("DELETE", f"/vmnet/{vmnet}/portforward/{proto}/{self._port(port, 'port')}")
