# -*- coding: utf-8 -*-
"""
vmcore.py — VMware Workstation 虚拟机操作核心库

设计目标：在【没有 guest 账号密码、没有 VMware Tools API 权限】的情况下，
稳定地在虚拟机内部执行命令并取回结果。

三条通道，按可靠性排序：

  1) 共享盘投递（主通道，免键盘）
     主机写 D:\\v\\in\\<job>.ps1 → 客户机执行 → 结果写回 D:\\v\\out\\<job>.txt
     客户机侧需要有个东西去"取任务"，有两种触发方式：
       a. 常驻代理（agent）：装一次，之后主机只投文件，零键盘交互
       b. 短启动器（r.cmd）：用 VNC 在运行框敲 12 个字符，触发一次性扫描

  2) VNC 键鼠（辅助通道）
     截屏、点击、按键、输入文字。注意 vncdotool 的 KEYMAP 有坑，见 _press_char。

  3) vmrun 电源控制（无凭据可用）
     开机/关机/重启/挂起/查询状态。注意 runProgramInGuest 需要 guest 凭据，本机没有。

对外只暴露 VM 类，CLI 和 MCP 服务端都复用它。
"""

from __future__ import annotations

import glob as _glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
import warnings
from datetime import datetime
from pathlib import Path

# vncdotool 1.4.2 认证用 TripleDES，新版 cryptography 会在每次连接时把
# CryptographyDeprecationWarning 刷到 stderr，干扰正常输出。忽略这一条噪音。
warnings.filterwarnings("ignore", message="TripleDES.*")

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "config.json"
GUEST_SRC = HERE / "guest"

VMRUN = Path(r"C:\Program Files\VMware\VMware Workstation\vmrun.exe")


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------
class Config(dict):
    """从 config.json 读配置，支持点号取值。"""

    def __getattr__(self, k):
        try:
            return self[k]
        except KeyError:
            raise AttributeError(k)

    # 环境变量 -> 配置路径。设置后优先于 config.json，避免密码明文落盘。
    ENV_OVERRIDES = {
        "VM_GUEST_USER": ("guest", "user"),
        "VM_GUEST_PASSWORD": ("guest", "password"),
        "VM_VNC_PASSWORD": ("vnc", "password"),
        "VM_VMX_PATH": ("vmx",),
    }

    @staticmethod
    def _expand(v):
        """递归展开字符串里的 ${ENV_VAR} 占位符；未设置的环境变量保持原样。"""
        if isinstance(v, str):
            def sub(m):
                return os.environ.get(m.group(1), m.group(0))
            return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", sub, v)
        if isinstance(v, dict):
            return {k: Config._expand(x) for k, x in v.items()}
        if isinstance(v, list):
            return [Config._expand(x) for x in v]
        return v

    @classmethod
    def load(cls, path=None):
        p = Path(path) if path else DEFAULT_CONFIG
        if not p.is_file():
            raise FileNotFoundError(f"找不到配置文件：{p}")
        raw = json.loads(p.read_text(encoding="utf-8-sig"))
        # 去掉以 _ 开头的说明字段
        raw = {k: v for k, v in raw.items() if not k.startswith("_")}
        for k in ("vnc", "share"):
            if isinstance(raw.get(k), dict):
                raw[k] = {kk: vv for kk, vv in raw[k].items() if not kk.startswith("_")}

        # 环境变量覆盖（优先级最高，适合放密码）
        for env, path_parts in cls.ENV_OVERRIDES.items():
            val = os.environ.get(env)
            if val is None or val == "":
                continue
            node = raw
            for part in path_parts[:-1]:
                if not isinstance(node.get(part), dict):
                    node[part] = {}
                node = node[part]
            node[path_parts[-1]] = val

        return cls(cls._expand(raw))


# --------------------------------------------------------------------------
# 异常
# --------------------------------------------------------------------------
class VMError(Exception):
    pass


class VNCUnavailable(VMError):
    pass


# --------------------------------------------------------------------------
# 主体
# --------------------------------------------------------------------------
class VM:
    def __init__(self, cfg: Config | None = None, verbose: bool = False):
        self.cfg = cfg or Config.load()
        self.verbose = verbose
        self._vnc = None
        self.share = self.cfg.share
        self.host_root = Path(self.share["host_root"])
        self.in_dir = self.host_root / "in"
        self.run_dir = self.host_root / "run"
        self.out_dir = self.host_root / "out"
        self.debug_dir = self.host_root / "debug"
        # power("status") 的 vmrun list 单次约 260~300ms。AI 调试常连续调
        # status/doctor，各自跑一次很浪费。缓存 2 秒内的结果；电源变更操作主动失效。
        self._power_cache: tuple[float, dict] | None = None
        # guest 脚本发布缓存：src.name -> (mtime_ns, size, 发布后大小)
        self._published: dict[str, tuple[int, int, int]] = {}

    # ---------------- 日志 ----------------
    def log(self, *a):
        if self.verbose:
            print("[vm]", *a, file=sys.stderr, flush=True)

    # ======================================================================
    # 共享盘 / 目录布局
    # ======================================================================
    def ensure_layout(self) -> None:
        """建立共享目录结构，并把 guest 侧脚本发布过去（保持 E:\\虚拟机MCP\\guest 为唯一真源）。"""
        for d in (self.in_dir, self.run_dir, self.out_dir, self.debug_dir):
            d.mkdir(parents=True, exist_ok=True)

        if not GUEST_SRC.is_dir():
            raise VMError(f"缺少 guest 脚本目录：{GUEST_SRC}")

        for src in GUEST_SRC.iterdir():
            if not src.is_file():
                continue
            dst = self.host_root / src.name
            try:
                sst = src.stat()
                sig = (sst.st_mtime_ns, sst.st_size)
                cached = self._published.get(src.name)
                # 源文件没变、上次发布成功、目标大小也对得上 → 直接跳过。
                # 每次 run() 都会走 ensure_layout，旧实现要读一遍全部 guest 脚本
                # （12 个文件、几十 KB）再和共享盘比对，纯属白费 I/O。
                if (cached and cached[:2] == sig
                        and dst.is_file() and dst.stat().st_size == cached[2]):
                    continue

                data = src.read_bytes()
                # PowerShell 5.1 读「无 BOM 的 UTF-8」会按 ANSI(GBK) 解析，
                # 中文注释会把行尾换行吃掉，导致后面的 } 变成非法标记（语法错误）。
                # 所以发布 .ps1 时统一补 UTF-8 BOM；.cmd 绝不能加 BOM，否则 cmd 首行报错。
                if src.suffix.lower() == ".ps1":
                    text = data.decode("utf-8-sig")
                    data = b"\xef\xbb\xbf" + text.encode("utf-8")
                if dst.is_file() and dst.read_bytes() == data:
                    self._published[src.name] = (*sig, len(data))
                    continue
                dst.write_bytes(data)
                self._published[src.name] = (*sig, len(data))
                self.log("发布 guest 脚本:", src.name)
            except OSError as e:
                self.log("发布失败:", src.name, e)

    def guest_path(self, host_path: Path) -> str:
        """把主机共享目录下的路径翻译成客户机路径。"""
        rel = Path(host_path).resolve().relative_to(self.host_root.resolve())
        return str(Path(self.share["guest_root"]) / rel)

    # ======================================================================
    # VNC
    # ======================================================================
    @staticmethod
    def _vnc_is_live(c) -> bool:
        """
        判断缓存的 VNC 连接是否还活着。
        保守策略：只有"明确检测到断开"才判死，避免 api.connect() 异步建连时
        protocol 尚未就绪而被误判。真正的断线由 _vnc_retry 在操作失败时兜底重建。
        """
        try:
            proto = getattr(c, "protocol", None)
            if proto is None:
                return True  # 尚未就绪，不擅自判死
            transport = getattr(proto, "transport", None)
            if transport is None:
                return True
            if hasattr(transport, "connected") and not transport.connected:
                return False
            if getattr(transport, "disconnecting", False):
                return False
            return True
        except Exception:
            return True

    def vnc(self):
        """惰性建立 VNC 连接；连接断开会自动重建（长驻 MCP 场景关键）。"""
        if self._vnc is not None and self._vnc_is_live(self._vnc):
            return self._vnc
        if self._vnc is not None:
            self.log("VNC 连接已断开，自动重建")
            try:
                self._vnc.disconnect()
            except Exception:
                pass
            self._vnc = None
        try:
            from vncdotool import api
        except ImportError:
            raise VNCUnavailable("未安装 vncdotool，请执行：pip install vncdotool")
        v = self.cfg.vnc
        addr = f"{v['host']}::{v['port']}"
        try:
            c = api.connect(addr, password=v.get("password") or None)
        except Exception as e:
            raise VNCUnavailable(f"VNC 连接失败 {addr}：{e}")
        c.timeout = 60
        self._vnc = c
        # api.connect() 是异步建连，返回时 protocol 可能尚未就绪；
        # 等它就绪，否则紧接着的 keyPress 会因 protocol=None 报 AttributeError。
        deadline = time.time() + 5
        while time.time() < deadline and getattr(c, "protocol", None) is None:
            time.sleep(0.05)
        self.log("VNC 已连接", addr)
        return c

    def close(self):
        if self._vnc is not None:
            try:
                self._vnc.disconnect()
            except Exception:
                pass
            self._vnc = None

    # 这些关键字出现时判定为"连接层故障"，值得重连重试；其余（未知键名等逻辑错误）重连无用。
    _DISCONNECT_HINTS = ("connect", "closed", "broken", "reset", "socket",
                         "transport", "connection", "eof", "protocol")

    def _vnc_call(self, fn, *args, **kwargs):
        """
        执行一次 VNC 动作（fn 的第一个参数是连接对象）；连接失效时重建再试一次。
        长时间调试中虚拟机重启/网络抖动会让缓存连接失效，统一在这里兜住。
        """
        try:
            return fn(self.vnc(), *args, **kwargs)
        except Exception as e:
            if not any(k in str(e).lower() for k in self._DISCONNECT_HINTS):
                raise
            self.log("VNC 连接失效，重建后重试:", e)
            self.close()
            return fn(self.vnc(), *args, **kwargs)

    def vnc_alive(self) -> bool:
        """VNC 端口是否可连（不做协议握手，够快）。"""
        import socket
        v = self.cfg["vnc"]
        s = socket.socket(); s.settimeout(1.5)
        try:
            s.connect((v["host"], v["port"]))
            return True
        except Exception:
            return False
        finally:
            s.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    # ---- 字符输入（本工具最核心的一段） ----
    # vncdotool 1.4.2 的 KEYMAP 只有 77 项且有错：
    #   KEYMAP['slash'] == 92（其实是反斜杠），KEYMAP['r'] / 'semicolon' /
    #   'backslash' / 'apostrophe' 等全是 None。
    # 传键名会走 ord('semicolon') → 抛异常；或得到错字符（: 变 ,  /  _ 变 -）。
    # 结论：可打印 ASCII 一律直接传"字符本身"，由 vncdotool 走 ord() 转 keysym。
    #       需要 Shift 的符号拆成 shift + 基础键；大写字母拆成 shift + 小写。
    _SHIFT = {
        "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7", "*": "8",
        "(": "9", ")": "0", "_": "-", "+": "=", "{": "[", "}": "]", "|": "\\",
        ":": ";", '"': "'", "<": ",", ">": ".", "?": "/", "~": "`",
    }
    _NAMED = {
        "\n": "enter", "\r": "enter", "\t": "tab",
        "\x1b": "esc", "\x08": "backspace", "\x7f": "delete",
    }

    def _press_char(self, ch: str) -> None:
        c = self.vnc()
        if ch in self._NAMED:
            c.keyPress(self._NAMED[ch])
            return
        if ch in self._SHIFT:
            base = self._SHIFT[ch]
            c.keyDown("shift")
            c.keyPress(base)
            c.keyUp("shift")
            return
        if ch.isascii() and ch.isalpha() and ch.isupper():
            c.keyDown("shift")
            c.keyPress(ch.lower())
            c.keyUp("shift")
            return
        c.keyPress(ch)

    def type_text(self, text: str, delay: float | None = None) -> None:
        """逐字符输入。delay 默认取配置，太快会被客户机丢字符。仅支持 ASCII。"""
        delay = self.cfg.get("type_delay", 0.012) if delay is None else delay
        for ch in text:
            self._press_char(ch)
            if delay:
                time.sleep(delay)

    # 常用按键的 X11 keysym，用于底层 transport 直发（绕开 vncdotool proxy 的 bug）
    _KEYSYM = {
        "ctrl": 0xffe3, "shift": 0xffe1, "alt": 0xffe9, "super": 0xffeb,
        "v": ord("v"), "a": ord("a"), "enter": 0xff0d, "esc": 0xff1b, "tab": 0xff09,
    }

    def _raw_keyevent(self, keysym: int, down: bool) -> None:
        """绕过 vncdotool 的 ThreadedVNCClientProxy，直接在 RFB transport 上发按键事件。"""
        from struct import pack
        from vncdotool.rfb import MsgC2S
        proto = self.vnc().protocol
        if proto is None or proto.transport is None:
            raise VMError("VNC 协议连接未就绪")
        proto.transport.write(pack("!BBxxI", MsgC2S.KEY_EVENT, int(down), keysym))

    def paste_text(self, text: str, delay: float = 0.3) -> None:
        """
        通过剪贴板粘贴文本——支持中文和长文本，比逐字符按键更快更稳。
        原理：RFB ClientCutText 把 UTF-8 字节写进客户机剪贴板，再发 ctrl-v。

        注意：vncdotool 1.4.2 有 bug——clientCutText 走 rfb 层直写后，
        ThreadedVNCClientProxy 的 protocol 引用会被置空，后续 keyPress 必失败。
        因此这里 clientCutText 和 ctrl-v 全部走底层 transport，彻底绕开代理。
        """
        if not text:
            return
        from struct import pack
        from vncdotool.rfb import MsgC2S
        proto = self.vnc().protocol
        if proto is None or proto.transport is None:
            raise VMError("VNC 协议连接未就绪")

        # ClientCutText：UTF-8 字节直写（不经过 clientCutText 的 iso-8859-1 编码）
        data = text.encode("utf-8")
        proto.transport.write(pack("!BxxxI", MsgC2S.CLIENT_CUT_TEXT, len(data)) + data)
        time.sleep(0.2)
        # ctrl-v：ctrl down / v down / v up / ctrl up
        ctrl, v = self._KEYSYM["ctrl"], self._KEYSYM["v"]
        for key, down in ((ctrl, True), (v, True), (v, False), (ctrl, False)):
            self._raw_keyevent(key, down)
        time.sleep(delay)
        self.log("已粘贴文本:", f"{len(text)} 字符")

    def key(self, spec: str) -> None:
        """
        发送组合键，如 'win-r'、'ctrl-a'、'alt-f4'、'enter'、'esc'。
        'win' 是别名，映射到 vncdotool 认识的 'super'。
        """
        parts = [p.strip().lower() for p in spec.replace("+", "-").split("-") if p.strip()]
        parts = ["super" if p == "win" else p for p in parts]
        combo = parts[0] if len(parts) == 1 else "-".join(parts)
        self._vnc_call(lambda c: c.keyPress(combo))

    def click(self, x: int, y: int, button: int = 1) -> None:
        def do(c):
            c.mouseMove(int(x), int(y))
            # 必须成对 press/up：只 press 不 up 会让鼠标一直处于按下状态，
            # 后续点击/拖拽都会异常（早期版本漏了 mouseUp）。
            c.mousePress(button)
            c.mouseUp(button)
        self._vnc_call(do)

    def screenshot(self, path=None) -> str:
        """截屏，返回本地文件路径。默认存到共享目录 debug/。"""
        # 用 not path 而非 is None：MCP schema 把 path 的 default 声明为 "",
        # 有些客户端会忠实回传默认值，"" 也必须走自动命名（Path("") 会指向当前目录）。
        if not path:
            self.ensure_layout()
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            path = self.debug_dir / f"shot_{stamp}.png"
        else:
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
        self._vnc_call(lambda c: c.captureScreen(str(path)))
        self.log("截图:", path)
        return str(path)

    # ======================================================================
    # 直连通道（vmrun runProgramInGuest + guest 凭据）
    # ======================================================================
    def direct_available(self) -> bool:
        """是否配置了 guest 凭据，且 vmrun 与 vmx 都真实可用。"""
        g = self.cfg.get("guest")
        return bool(
            g and g.get("user") and g.get("password")
            and VMRUN.is_file()
            and Path(self.cfg.get("vmx") or "").is_file()
        )

    def _vmrun_direct(self, command: str, timeout: float = 60) -> tuple[int, str]:
        """
        用 vmrun -gu/-gp 在客户机执行 PowerShell 命令。
        关键：vmrun 把带空格的参数当一个整体传，cmd/powershell -Command 会解析失败。
        解法是把命令 base64(UTF-16LE) 后走 powershell -EncodedCommand 单参数——实测可行。
        """
        import base64
        if not self.direct_available():
            raise VMError("未配置 guest 凭据，无法使用直连通道")
        g = self.cfg["guest"]
        ps = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
        enc = base64.b64encode(command.encode("utf-16le")).decode("ascii")
        cmd = [
            str(VMRUN), "-T", "ws", "-gu", g["user"], "-gp", g["password"],
            "runProgramInGuest", self.cfg["vmx"], ps,
            "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc,
        ]
        p = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout)
        out = (p.stdout or "") + (p.stderr or "")
        self.log("直连执行 rc=", p.returncode, out[:120])
        return p.returncode, out

    def direct_trigger(self, timeout: float = 60) -> bool:
        """
        用直连通道触发一次 r.ps1 扫描（复用共享盘取结果）。
        注意：vmrun 的独立 session 里没有 Z: 映射，必须用 UNC 路径访问共享目录。
        """
        self.ensure_layout()
        root = self.share.get("guest_root_unc") or self.share["guest_root"]
        runner = root + "\\r.ps1"
        # command 是一段 PowerShell 代码（外层 _vmrun_direct 会用 -EncodedCommand 执行）。
        # & 调用 UNC 路径的 r.ps1；外层已带 -ExecutionPolicy Bypass。
        cmd = f"& '{runner}'"
        rc, out = self._vmrun_direct(cmd, timeout=timeout)
        if rc != 0:
            self.log("直连触发失败:", out[:200])
            return False
        return True

    # ======================================================================
    # 任务执行（主通道）
    # ======================================================================
    @staticmethod
    def _new_job_name() -> str:
        # 时间戳毫秒 + 随机后缀：并发提交时仅靠时间戳会碰撞（batch parallel 踩过坑），
        # 导致多线程互相覆盖同一个 job 的结果。随机后缀彻底杜绝碰撞。
        import secrets
        return "j" + datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3] + "_" + secrets.token_hex(2)

    def agent_alive(self) -> bool:
        """靠心跳文件的新鲜度判断常驻代理是否在跑。"""
        hb = self.host_root / "heartbeat.txt"
        if not hb.is_file():
            return False
        age = time.time() - hb.stat().st_mtime
        limit = self.cfg.get("agent_heartbeat_seconds", 10)
        return age <= limit

    def submit(self, script: str, name: str | None = None) -> str:
        """把一段 PowerShell 代码作为任务投递到共享盘。"""
        self.ensure_layout()
        job = name or self._new_job_name()
        # 清掉可能存在的同名旧结果，避免读到上一次的输出
        for ext in (".txt", ".done"):
            p = self.out_dir / (job + ext)
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass
        target = self.in_dir / (job + ".ps1")
        target.write_text(script, encoding="utf-8-sig")
        self.log("投递任务:", job)
        return job

    def _read_result(self, job: str):
        done = self.out_dir / (job + ".done")
        log = self.out_dir / (job + ".txt")
        if not done.is_file():
            return None
        try:
            code = int((done.read_text(encoding="utf-8-sig", errors="replace") or "0").strip() or 0)
        except ValueError:
            code = 0
        text = ""
        if log.is_file():
            text = log.read_text(encoding="utf-8-sig", errors="replace")
        return code, text

    def wait(self, job: str, timeout: float) -> tuple[int, str] | None:
        # 自适应轮询：结果通常在触发后几十毫秒内就落盘（direct 触发是同步的，
        # 返回时 r.ps1 已跑完），固定 0.25s 轮询会白等约 200ms。
        # 前 1.2s 用 20ms 快速轮询覆盖绝大多数场景，之后退避到 100ms 降低空转。
        deadline = time.time() + timeout
        fast_until = time.time() + 1.2
        while True:
            r = self._read_result(job)
            if r is not None:
                return r
            now = time.time()
            if now >= deadline:
                return None
            time.sleep(0.02 if now < fast_until else 0.1)

    # ======================================================================
    # HTTP 备用通道（客户机常驻 http_server.ps1）
    # ======================================================================
    @staticmethod
    def http_config(cfg) -> dict | None:
        """返回归一化的 http 配置；未配置则返回 None。"""
        h = cfg.get("http")
        if not h or not h.get("host"):
            return None
        return {
            "host": h["host"],
            "port": int(h.get("port", 8080)),
            "path": h.get("path", "/vmmcp/"),
            "token": h.get("token", "vmmcp-secret"),
            "timeout": float(h.get("timeout", 20)),
        }

    def http_alive(self) -> bool:
        """探测 HTTP 备用通道是否在线（GET 带 token，服务端任意请求都回状态）。"""
        h = self.http_config(self.cfg)
        if not h:
            return False
        import urllib.request
        url = f"http://{h['host']}:{h['port']}{h['path']}"
        try:
            req = urllib.request.Request(url, method="GET")
            req.add_header("X-VMMCP-Token", h["token"])
            with urllib.request.urlopen(req, timeout=3) as r:
                # 服务端对 GET 会读取空 body 执行空脚本，回 200/401
                return r.status in (200, 405)
        except Exception as e:
            self.log("http 探活失败:", type(e).__name__, e)
            return False

    def http_exec(self, script: str, timeout: float | None = None) -> tuple[int, str]:
        """通过 HTTP 通道执行脚本，返回 (exit_code, output)。"""
        h = self.http_config(self.cfg)
        if not h:
            raise VMError("未配置 http 通道")
        import urllib.request
        url = f"http://{h['host']}:{h['port']}{h['path']}"
        data = script.encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("X-VMMCP-Token", h["token"])
        req.add_header("Content-Type", "text/plain; charset=utf-8")
        to = timeout or h["timeout"]
        with urllib.request.urlopen(req, timeout=to) as r:
            body = r.read().decode("utf-8", errors="replace")
        # 首行 VMMCP_EXIT=N，其余为输出
        first, _, rest = body.partition("\n")
        if first.startswith("VMMCP_EXIT="):
            try:
                code = int(first.split("=", 1)[1])
            except ValueError:
                code = 1
            return code, rest
        return 0, body

    def http_install(self) -> dict:
        """在客户机部署 HTTP 常驻服务（发布脚本 + direct 执行安装）。"""
        self.ensure_layout()
        if not self.direct_available():
            return {"ok": False, "error": "部署需要 direct 通道（guest 凭据）先可用"}
        h = self.http_config(self.cfg)
        if not h:
            return {"ok": False, "error": "未配置 http 通道"}
        # 写 config 到共享盘供安装脚本读取
        cfg = {
            "port": h["port"], "token": h["token"], "bind_ip": h["host"],
        }
        cfg_path = self.host_root / "http_config.json"
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        # vmrun 独立 session 里 Z: 映射不可见，必须用 UNC 路径
        root = self.share.get("guest_root_unc") or self.share["guest_root"]
        runner = root + "\\http_install.ps1"
        # direct 执行安装脚本（WMI 造独立进程 + 注册计划任务）
        rc, out = self._vmrun_direct(f"& '{runner}'", timeout=90)
        return {"ok": rc == 0, "rc": rc, "output": out.strip(),
                "config": cfg, "hint": "部署后可调 vm_http(action='test') 验证（CLI: vmctl http test）"}

    def http_stop(self) -> dict:
        """停止客户机 HTTP 服务（删计划任务 + 结束监听进程）。"""
        if not self.direct_available():
            return {"ok": False, "error": "需要 direct 通道"}
        rc, out = self._vmrun_direct(
            "Unregister-ScheduledTask -TaskName 'VMMCP-HttpBridge' -Confirm:$false -EA SilentlyContinue; 'STOPPED'",
            timeout=30)
        return {"ok": rc == 0, "output": out.strip()}

    def _clear_modals(self) -> None:
        """清掉可能挡住的对话框，避免按键落到错误的地方。"""
        c = self.vnc()
        for _ in range(2):
            c.keyPress("esc")
            time.sleep(0.15)

    def launch(self) -> bool:
        """
        用 VNC 触发客户机执行一次扫描。
        做法：Win+R 打开运行框 → 输入短启动器路径 → 回车。
        启动器只有 12 个字符（Z:\\D\\v\\r.cmd），不含下划线/空格，最不容易出错。
        """
        self.ensure_layout()
        launcher = self.share["launcher"]
        self._clear_modals()
        c = self.vnc()
        c.keyPress("super-r")
        time.sleep(1.2)
        # 运行框可能带历史内容，先全选覆盖。
        # 注意：必须用 keyPress("ctrl-a") 一次发组合键，不能拆成
        # keyDown("ctrl")+keyPress("a")+keyUp("ctrl")——后者在 VNC 上
        # ctrl 状态会丢失，字母 a 泄漏成输入，命令变成 "apowershell ..."，
        # 导致 Windows 报"找不到文件"。
        c.keyPress("ctrl-a")
        time.sleep(0.15)
        self.type_text(launcher)
        time.sleep(0.3)
        c.keyPress("enter")
        time.sleep(1.5)
        self.log("已触发启动器:", launcher)
        return True

    def launch_agent(self) -> bool:
        """启动客户机常驻代理（只需做一次）。direct 可用时走直连，否则 VNC 敲运行框。"""
        self.ensure_layout()
        if self.direct_available():
            # 直连通道不受弹窗/session 影响，用 EncodedCommand 隐藏启动 agent.ps1。
            root = self.share.get("guest_root_unc") or self.share["guest_root"]
            agent = root + "\\agent.ps1"
            cmd = (
                f"Start-Process powershell -ArgumentList "
                f"'-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File \"{agent}\"' "
                f"-WindowStyle Hidden"
            )
            try:
                rc, _ = self._vmrun_direct(cmd, timeout=30)
                if rc == 0:
                    self.log("已通过直连启动代理")
                    return True
                self.log("直连启动代理失败，回退 VNC")
            except Exception as e:
                self.log("直连启动代理异常，回退 VNC:", e)

        launcher = self.share["agent_launcher"]
        self._clear_modals()
        c = self.vnc()
        c.keyPress("super-r")
        time.sleep(1.2)
        c.keyPress("ctrl-a")
        time.sleep(0.15)
        self.type_text(launcher)
        time.sleep(0.3)
        c.keyPress("enter")
        time.sleep(2.0)
        self.log("已请求启动代理:", launcher)
        return True

    def run(self, script: str, timeout: float | None = None,
            prefer_agent: bool = True, retries: int | None = None,
            name: str | None = None, prefer_direct: bool | None = None,
            direct_only: bool = False, no_direct: bool = False) -> dict:
        """
        执行一段 PowerShell，返回 {ok, exit_code, output, job, mode, elapsed}。
        通道优先级：direct（guest 凭据直连）> agent（常驻代理）> vnc（敲运行框）。
        每条通道失败都会自动降级到下一条，结果统一从共享盘 out/ 读取。
        direct_only=True 时只用直连，失败即返回，不降级（适合诊断直连本身）。

        timeout 是【所有通道共享的总预算】而不是每层的等待时间。
        旧实现每层各等满，三层叠加最坏 4~5 分钟才报错，看起来像卡死。
        现在剩余预算不足就立即停止降级，并报告各通道尝试明细。
        """
        timeout = timeout or self.cfg.get("default_timeout", 120)
        retries = retries if retries is not None else self.cfg.get("launch_retries", 3)
        if prefer_direct is None:
            prefer_direct = self.cfg.get("prefer_direct", True)
        # no_direct 直接禁用直连（与 CLI --no-direct / MCP no_direct 语义一致）
        if no_direct:
            prefer_direct = False
        # direct_only 要求必须试直连，优先级高于 no_direct/全局关闭
        if direct_only:
            prefer_direct = True
        t0 = time.time()
        deadline = t0 + timeout
        job = self.submit(script, name=name)

        def left() -> float:
            """剩余总预算（秒）。"""
            return deadline - time.time()

        def wait_left(window: float):
            """等待结果，但绝不越过总预算。"""
            rem = left()
            if rem <= 0:
                return None
            return self.wait(job, min(window, rem))

        # 每个通道只等一个"短窗口"——触发动作本身是同步的：
        # direct_trigger 会等 r.ps1 跑完才返回，agent 每 2 秒轮询一次。
        settle = min(30.0, max(8.0, timeout * 0.4))
        trace: list[str] = []  # 失败时给出每个通道的尝试明细，排查不用猜

        # ---- 通道 1：direct（最快最稳，不受 session/弹窗/剪贴板影响） ----
        if direct_only and not self.direct_available():
            return self._result(job, -1, "direct-only：未配置 guest 凭据或 vmrun 不可用。", "direct", t0)
        if prefer_direct and self.direct_available():
            why = ""
            try:
                if left() <= 0:
                    why = "总预算已耗尽"
                else:
                    # vmrun 单次调用硬上限 60s，且不超过剩余总预算
                    if self.direct_trigger(timeout=max(1.0, min(60.0, left()))):
                        r = wait_left(settle)
                        if r is not None:
                            code, out = r
                            return self._result(job, code, out, "direct", t0)
                        why = "直连已触发但结果未落盘"
                    else:
                        why = "直连触发返回失败"
            except Exception as e:
                why = f"直连异常：{e}"
                self.log("direct 通道失败，降级:", e)
            trace.append(f"direct: {why}")
            if direct_only:
                return self._result(job, -1, f"direct-only：{why}，未降级。", "direct", t0)

        # ---- 通道 2：agent（常驻代理，免键盘） ----
        if prefer_agent and self.agent_alive() and left() > 0:
            r = wait_left(settle)
            if r is not None:
                code, out = r
                return self._result(job, code, out, "agent", t0)
            trace.append(f"agent: 等待 {min(settle, left()):.1f}s 无结果")
            self.log("agent 等待超时，降级 VNC 触发兜底")
        elif prefer_agent:
            trace.append("agent: 未运行（心跳过期）")

        # ---- 通道 2.5：http（独立网络通道，VNC 卡死时的快速兜底） ----
        # 放在 vnc 之前：VNC 依赖弹窗/session/reactor，最容易卡；http 是纯网络请求。
        # 用 @trigger@ 让客户机 r.ps1 扫描共享盘任务（与 direct 语义一致，避免重复执行）。
        hcfg = self.http_config(self.cfg)
        if hcfg and left() > 0 and self.http_alive():
            try:
                to = max(1.0, min(hcfg["timeout"], left()))
                # 触发后结果仍从共享盘读（r.ps1 批量执行 in/ 下所有任务）
                self.http_exec("@trigger@", timeout=to)
                r = wait_left(settle)
                if r is not None:
                    code, out = r
                    return self._result(job, code, out, "http", t0)
                trace.append("http: 已触发但结果未落盘")
            except Exception as e:
                trace.append(f"http: 执行失败 {type(e).__name__}: {e}")
                self.log("http 通道失败，降级 vnc:", e)
        elif hcfg:
            trace.append("http: 未部署或不在线（调 vm_http(action='install') 部署）")

        # ---- 通道 3：vnc（敲运行框，最后兜底） ----
        mode = "vnc"
        per_try = max(15.0, timeout / max(retries, 1))
        last = 0
        for i in range(1, retries + 1):
            rem = left()
            if rem <= 0:
                trace.append(f"vnc: 预算耗尽，跳过第 {i}/{retries} 次触发")
                break
            self.log(f"触发第 {i}/{retries} 次（剩余预算 {rem:.1f}s）")
            try:
                self.launch()
            except Exception as e:
                trace.append(f"vnc: 第 {i} 次触发失败 {e}")
                continue
            r = wait_left(per_try)
            if r is not None:
                code, out = r
                return self._result(job, code, out, mode, t0)
            last = i
            # 失败截图本身也走 VNC，只在还有富余预算时做，避免拖慢返回
            if left() > 2:
                try:
                    self.screenshot(self.debug_dir / f"launch_fail_{i}.png")
                except Exception:
                    pass
        detail = "\n".join(f"  - {t}" for t in trace) or "  - (未尝试任何通道)"
        return self._result(
            job, -1,
            f"超时：总预算 {timeout}s 用尽，实际 {time.time() - t0:.1f}s，"
            f"VNC 触发 {last} 次仍未拿到结果。\n"
            f"通道尝试明细：\n{detail}\n"
            f"排查建议（MCP 工具名 / CLI 子命令）：\n"
            f"  1) 调 vm_doctor 看整条链路状态（CLI: vmctl doctor）\n"
            f"  2) 调 vm_screenshot 看客户机是不是被对话框挡住了（CLI: vmctl shot）\n"
            f"  3) 确认共享盘已挂载：调 vm_exec 执行 Test-Path <客户机共享路径>\n"
            f"  4) 配好 guest 凭据走 direct 通道可绕开以上问题",
            mode, t0)

    def _result(self, job, code, out, mode, t0) -> dict:
        return {
            "ok": code == 0,
            "exit_code": code,
            "output": out,
            "job": job,
            "mode": mode,
            "elapsed": round(time.time() - t0, 2),
        }

    def exec(self, command: str, **kw) -> dict:
        """执行一条命令（自动包成 PowerShell 脚本）。"""
        script = "$ErrorActionPreference = 'Continue'\n" + command + "\n"
        return self.run(script, **kw)

    # ======================================================================
    # 常驻代理
    # ======================================================================
    def agent_install(self, timeout: float = 30) -> dict:
        """启动常驻代理并等待心跳出现。"""
        self.ensure_layout()
        stop = self.host_root / "stop.flag"
        if stop.exists():
            try:
                stop.unlink()
            except OSError:
                pass
        if self.agent_alive():
            return {"ok": True, "message": "代理已在运行（心跳新鲜）。"}
        self.launch_agent()
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.agent_alive():
                return {"ok": True, "message": "代理已启动，后续执行不再需要键盘交互。"}
            time.sleep(0.5)
        return {
            "ok": False,
            "message": "代理未在预期时间内上报心跳。请用 vm_screenshot 查看客户机状态"
                       "（CLI: vmctl shot），或手动运行 " + self.share["agent_launcher"],
        }

    def agent_stop(self) -> dict:
        stop = self.host_root / "stop.flag"
        self.ensure_layout()
        stop.write_text("stop", encoding="utf-8")
        deadline = time.time() + 15
        while time.time() < deadline:
            if not self.agent_alive():
                return {"ok": True, "message": "代理已停止。"}
            time.sleep(0.5)
        return {"ok": False, "message": "已置停止标记，但心跳仍在。代理最多 2 秒后退出，可稍后再查。"}

    # ---- 代理开机自启 ----
    _AUTOSTART_NAME = "VMAgentAutostart"

    def _run_guest_script(self, script: str, timeout: float = 20) -> dict:
        """在客户机执行一段【脚本文本】：代理活着就走代理，否则退回 VNC 触发。
        要跑共享盘上已有的 .ps1 文件，用 _run_guest_file（两者别搞混）。"""
        prefer = self.agent_alive()
        return self.run(script, timeout=timeout, prefer_agent=prefer)

    def agent_autostart(self, enable: bool = True) -> dict:
        """在客户机 HKCU Run 里注册/移除代理开机自启（登录时静默拉起）。"""
        self.ensure_layout()
        name = self._AUTOSTART_NAME
        # 用 UNC 而不是 Z:：登录瞬间盘符映射往往还没建立，Z: 会直接"找不到文件"，
        # 代理就再也起不来了。UNC 只依赖 VMware 共享目录本身，稳得多。
        # （autostart.ps1 内部还会按 -Root/UNC/D:/Z: 依次兜底，双保险。）
        root = (self.share.get("guest_root_unc") or self.share["guest_root"]).rstrip("\\")
        script_file = root + "\\autostart.ps1"
        value = (r"powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden "
                 f'-File "{script_file}"')
        key = r"HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
        if enable:
            script = (
                "$ErrorActionPreference='Stop'\n"
                f"New-ItemProperty -Path '{key}' -Name '{name}' -Value '{value}' "
                "-PropertyType String -Force | Out-Null\n"
                f"'ENABLED: ' + (Get-ItemPropertyValue -Path '{key}' -Name '{name}')\n"
            )
        else:
            script = (
                "$ErrorActionPreference='Continue'\n"
                f"Remove-ItemProperty -Path '{key}' -Name '{name}' -ErrorAction SilentlyContinue\n"
                f"if (Get-ItemProperty -Path '{key}' -Name '{name}' -ErrorAction SilentlyContinue) "
                "{{ 'STILL PRESENT' }} else {{ 'DISABLED' }}\n"
            )
        r = self._run_guest_script(script)
        return {
            "ok": r["ok"] and ("ENABLED" in r["output"] or "DISABLED" in r["output"]),
            "action": "enable" if enable else "disable",
            "output": r["output"].strip(),
            "mode": r["mode"],
        }

    def agent_autostart_status(self) -> dict:
        """查询客户机是否已注册代理自启；顺带检查自启命令是否还在用 Z: 盘符。"""
        key = r"HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
        name = self._AUTOSTART_NAME
        script = (
            "$p = Get-ItemProperty -Path '" + key + "' -Name '" + name +
            "' -ErrorAction SilentlyContinue\n"
            "if ($p) { 'ENABLED: ' + $p." + name + " } else { 'DISABLED' }\n"
        )
        r = self._run_guest_script(script)
        out = r["output"].strip()
        body = self._strip_markers(out)

        value = ""
        for line in body.splitlines():
            if line.strip().startswith("ENABLED:"):
                value = line.split(":", 1)[1].strip()
                break

        res = {"ok": r["ok"], "enabled": "ENABLED" in body, "value": value, "detail": body}
        if value and "z:\\" in value.lower():
            res["warning"] = ("自启命令用的是 Z: 盘符，登录瞬间可能还没映射（代理会起不来）。"
                              "重跑一次 agent autostart 即会改写成 UNC 路径。")
        return res

    @staticmethod
    def _strip_markers(text: str) -> str:
        """去掉 r.ps1 在输出首尾加的 === job: / === exit: 标记行。"""
        return re.sub(r"(?m)^=== (job|exit):.*(?:\n|$)", "", text or "")

    # ======================================================================
    # 一键自检
    # ======================================================================
    def doctor(self, fix_agent: bool = False) -> dict:
        """体检整条链路：配置/电源/VNC/共享盘/代理/执行。给出结论和修复建议。"""
        checks = []

        def add(name, ok, detail, fix=None):
            checks.append({"name": name, "ok": bool(ok), "detail": detail, "fix": fix})

        vmx = self.cfg["vmx"]
        add("配置文件", Path(vmx).is_file(), vmx,
            None if Path(vmx).is_file() else "检查 config.json 里的 vmx 路径")
        add("vmrun 程序", VMRUN.is_file(), str(VMRUN),
            None if VMRUN.is_file() else "安装 VMware Workstation 或修正 vmrun 路径")

        try:
            power = self.power("status").get("state")
            add("虚拟机电源", power == "running", power,
                None if power == "running" else "vm_power(action='start')（CLI: vmctl power start）")
        except Exception as e:
            add("虚拟机电源", False, f"ERR {e}", "检查 VMware 是否运行、vmx 路径是否正确")

        vnc_ok = self.vnc_alive()
        v = self.cfg["vnc"]
        add("VNC 端口", vnc_ok, f"{v['host']}:{v['port']}",
            None if vnc_ok else "确认虚拟机 VNC 已开启、端口/密码与 config.json 一致")

        try:
            self.ensure_layout()
            share_ok = self.host_root.is_dir()
        except Exception:
            share_ok = False
        add("共享盘目录", share_ok, str(self.host_root),
            None if share_ok else "确认主机共享目录存在且可写")

        direct_ok = self.direct_available()
        g = self.cfg.get("guest") or {}
        vmx_path = self.cfg.get("vmx") or ""
        if direct_ok:
            d_detail, d_fix = f"可用（{g.get('user')}）", None
        elif not (g.get("user") and g.get("password")):
            d_detail, d_fix = "未配置 guest 凭据", "在 config.json 填 guest.user/password 启用最快通道"
        elif not VMRUN.is_file():
            d_detail, d_fix = "vmrun 不存在", "安装 VMware Workstation 或修正 vmrun 路径"
        elif not Path(vmx_path).is_file():
            d_detail, d_fix = f"vmx 路径不存在：{vmx_path}", "修正 config.json 里的 vmx 路径"
        else:
            d_detail, d_fix = "不可用", "检查 guest 凭据与 VMware 安装"
        add("直连通道", direct_ok, d_detail, d_fix)

        alive = self.agent_alive()
        add("常驻代理", alive,
            "运行中" if alive else "未运行",
            None if (alive or direct_ok) else "vm_agent(action='install')（CLI: vmctl agent install）")

        # 命令执行：有 direct 或 agent 任一通道就实测一次
        exec_ok, exec_detail, mode = False, "", "-"
        if direct_ok or alive:
            r = self.exec("'doctor-' + $env:COMPUTERNAME", timeout=30)
            exec_ok = r["ok"]
            mode = r["mode"]
            # 去掉 r.ps1 的 ===job/===exit 标记行，只留正文
            body = self._strip_markers(r["output"]).strip()
            exec_detail = body if r["ok"] else body[:200]
        add("命令执行", exec_ok, f"{mode} / {exec_detail}",
            None if exec_ok else "先调 vm_screenshot 排查客户机画面（CLI: vmctl shot）")

        # fix_agent：自检中顺手尝试修复代理
        fixed = None
        if fix_agent and not alive:
            fr = self.agent_install()
            fixed = fr

        passed = sum(1 for c in checks if c["ok"])
        overall = all(c["ok"] for c in checks)
        suggestions = [f"  - {c['name']}: {c['fix']}" for c in checks if not c["ok"] and c["fix"]]
        return {
            "ok": overall,
            "passed": passed,
            "total": len(checks),
            "checks": checks,
            "fixed": fixed,
            "suggestions": suggestions,
        }

    # ======================================================================
    # 电源 / 状态
    # ======================================================================
    def _vmrun(self, *args, timeout: float = 180) -> tuple[int, str]:
        if not VMRUN.is_file():
            raise VMError(f"找不到 vmrun：{VMRUN}")
        cmd = [str(VMRUN), "-T", "ws", *args]
        p = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")

    # vmrun 各电源子命令接受的第二参数不一样：
    #   start   vmx [gui|nogui]   ← 没有 soft，旧代码统一传 "soft" 必然失败，
    #                                 于是每次 start 都要多跑一次 vmrun（白花约 0.3s，
    #                                 而且第一次总是往 stderr 打一行 usage 错误）
    #   stop    vmx [soft|hard]
    #   reset   vmx [soft|hard]
    #   suspend vmx [soft|hard]
    _POWER_SPEC = {
        "start": ("start", "nogui"),
        "stop": ("stop", "soft"),
        "reset": ("reset", "soft"),
        "suspend": ("suspend", "soft"),
    }

    def power(self, action: str) -> dict:
        """action: start / stop / reset / suspend / status"""
        vmx = self.cfg["vmx"]
        if action == "status":
            # 2 秒 TTL 缓存：AI 常连续调 status/doctor，避免重复付 vmrun list 的 ~280ms。
            now = time.time()
            if self._power_cache and now - self._power_cache[0] <= 2.0:
                return dict(self._power_cache[1])
            # Workstation 版 vmrun 没有 getState，只能靠 list 判断是否在运行
            rc, out = self._vmrun("list")
            running = [ln.strip() for ln in out.splitlines()
                       if ln.strip().lower().endswith(".vmx")]
            target = os.path.normcase(os.path.normpath(vmx))
            alive = any(os.path.normcase(os.path.normpath(p)) == target for p in running)
            result = {
                "ok": rc == 0,
                "state": "running" if alive else "stopped",
                "running": running,
                "raw": out.strip(),
            }
            self._power_cache = (now, dict(result))
            return result
        if action not in self._POWER_SPEC:
            raise VMError(f"不支持的电源操作：{action}")
        sub, mode = self._POWER_SPEC[action]
        rc, out = self._vmrun(sub, vmx, mode)
        if rc != 0:
            # 个别 Workstation 版本对第二个参数挑剔，退化到不带参数再试一次
            rc, out = self._vmrun(sub, vmx)
        # 电源状态已改变，立即失效缓存，避免紧接着的 status 读到旧状态
        self._power_cache = None
        return {"ok": rc == 0, "action": action, "mode": mode, "raw": out.strip()}

    def status(self) -> dict:
        st = {
            "vmx": self.cfg["vmx"],
            "vmx_exists": Path(self.cfg["vmx"]).is_file(),
            "power": None,
            "vnc": False,
            "share_ready": False,
            "direct_available": self.direct_available(),
            "prefer_direct": self.cfg.get("prefer_direct", True),
            "agent_alive": False,
            "heartbeat_age": None,
        }
        try:
            st["power"] = self.power("status").get("state")
        except Exception as e:
            st["power"] = f"ERR {e}"

        st["vnc"] = self.vnc_alive()

        try:
            self.ensure_layout()
            st["share_ready"] = self.host_root.is_dir()
        except Exception:
            pass

        st["agent_alive"] = self.agent_alive()
        hb = self.host_root / "heartbeat.txt"
        if hb.is_file():
            st["heartbeat_age"] = round(time.time() - hb.stat().st_mtime, 1)
        return st

    # ======================================================================
    # 文件互传（走共享盘，客户机路径用 guest_root）
    # ======================================================================
    def put(self, local_path: str, name: str | None = None) -> dict:
        self.ensure_layout()
        src = Path(local_path)
        if not src.is_file():
            raise VMError(f"文件不存在：{src}")
        dst = self.in_dir / (name or src.name)
        shutil.copy2(src, dst)
        return {"ok": True, "host": str(dst), "guest": self.guest_path(dst)}

    def get(self, guest_path: str, out_path: str | None = None) -> dict:
        """从客户机取文件：需要先在客户机里把它复制到共享目录，再调用本方法。"""
        p = Path(guest_path)
        if not p.is_file():
            raise VMError(f"文件不存在：{p}（注意：这里要给主机侧共享目录里的路径）")
        dst = Path(out_path) if out_path else HERE / "recv" / p.name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, dst)
        return {"ok": True, "saved": str(dst)}

    # ======================================================================
    # 历史回看 / 残留清理（长期调试用）
    # ======================================================================
    def history(self, limit: int = 10) -> dict:
        """列出最近完成的任务。按 .done 的修改时间倒序，不读大段输出。"""
        self.ensure_layout()
        rows = []
        for done in self.out_dir.glob("*.done"):
            try:
                stat = done.stat()
                code = (done.read_text(encoding="utf-8-sig", errors="replace").strip() or "0")
                log = self.out_dir / (done.stem + ".txt")
                out = ""
                if log.is_file():
                    # 去掉 r.ps1 加的首尾标记行，只留正文摘要
                    lines = [ln for ln in log.read_text(encoding="utf-8-sig", errors="replace").splitlines()
                             if ln.strip() and not ln.startswith("=== job:") and not ln.startswith("=== exit:")]
                    out = " / ".join(lines[:2])[:120]
                rows.append({
                    "job": done.stem,
                    "time": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                    "exit_code": int(code) if code.lstrip("-").isdigit() else code,
                    "preview": out,
                    "mtime": stat.st_mtime,
                })
            except Exception:
                continue
        rows.sort(key=lambda r: r["mtime"], reverse=True)
        for r in rows:
            r.pop("mtime", None)
        return {"ok": True, "count": len(rows), "items": rows[:limit]}

    def result(self, job: str, head: int = 0, tail: int = 0) -> dict:
        """
        回看某个 job 的输出。支持完整 job 名或前缀。

        head/tail>0 时只取前/后 N 个**字符**（日志排查通常只看尾部）。两者都给时先取头
        再取尾；都给 0 则返回全文。返回里带 total_chars / truncated，调用方可判断
        是否需要进一步分段，而不是把几十万字符一次性塞进 MCP 响应。
        """
        self.ensure_layout()
        # job 名来自用户输入，直接拼 * 会被当成通配符（如 j2026* 命中一堆任务），先转义
        matches = sorted(self.out_dir.glob(_glob.escape(job) + "*"),
                         key=lambda p: p.stat().st_mtime, reverse=True)
        # 关键：.done 和 .txt 必须按【同一个 stem】配对取。
        # 旧实现各自独立取"最新的"，前缀匹配时会把 A 的输出配上 B 的退出码（坑 16）。
        done = next((p for p in matches if p.suffix == ".done"), None)
        log = next((p for p in matches if p.suffix == ".txt"), None)
        stem = (done or log).stem if (done or log) else None
        if stem is None:
            raise VMError(f"找不到任务结果：{job}（可调 vm_history 查看有哪些）")
        done = self.out_dir / (stem + ".done")
        log = self.out_dir / (stem + ".txt")
        code = None
        if done.is_file():
            raw = done.read_text(encoding="utf-8-sig", errors="replace").strip()
            code = int(raw) if raw.lstrip("-").isdigit() else raw
        out = log.read_text(encoding="utf-8-sig", errors="replace") if log.is_file() else ""
        total = len(out)
        if head or tail:
            pieces = []
            if head > 0:
                pieces.append(out[:head])
            if tail > 0:
                pieces.append(out[-tail:])
            out = "\n...（中间省略）...\n".join(pieces) if len(pieces) == 2 else pieces[0]
        return {"ok": code == 0, "job": stem, "exit_code": code, "output": out,
                "total_chars": total, "truncated": bool(head or tail) and total > len(out)}

    def clean(self, hours: float = 24, dry_run: bool = False,
              keep: int = 20) -> dict:
        """
        清理过期的任务残留。只动 out/ 里已完成的 .done/.txt，
        且同时满足：超过 hours 小时 且 不属于最近 keep 个任务。
        绝不碰 in/（可能正在排队）和 run/（可能正在执行）。
        """
        self.ensure_layout()
        cutoff = time.time() - hours * 3600
        # 最近 keep 个 job 要保留（按 .done 时间倒序）
        recent = set()
        dones = sorted(self.out_dir.glob("*.done"), key=lambda p: p.stat().st_mtime, reverse=True)
        for d in dones[:keep]:
            recent.add(d.stem)

        targets = []
        for d in dones:
            if d.stem in recent:
                continue
            if d.stat().st_mtime < cutoff:
                targets.append(d)
                log = self.out_dir / (d.stem + ".txt")
                if log.is_file():
                    targets.append(log)
        # 孤儿 .txt（没有 .done 的），超过保留期也清掉
        for log in self.out_dir.glob("*.txt"):
            if not (self.out_dir / (log.stem + ".done")).is_file() and log.stat().st_mtime < cutoff:
                targets.append(log)

        seen, unique = set(), []
        for p in targets:
            if p not in seen:
                seen.add(p)
                unique.append(p)

        if not dry_run:
            for p in unique:
                try:
                    p.unlink()
                except Exception as e:
                    self.log("清理失败:", p.name, e)
        return {
            "ok": True,
            "dry_run": dry_run,
            "removed": len(unique),
            "files": [p.name for p in unique][:50],
            "kept_recent": len(recent),
            "hint": f"保留最近 {keep} 个任务 + {hours} 小时内的结果；in/ 与 run/ 未触碰",
        }

    # ======================================================================
    # 扩展接口基础：vmrun 原生调用 / 破坏性操作确认闸门
    # ======================================================================
    def _vmrun_raw(self, *args, guest: bool = False, timeout: float = 120) -> dict:
        """
        直接调用 vmrun 子命令，返回 {ok, rc, out}。
        guest=True 时自动注入 -gu/-gp 凭据（用于 fileExistsInGuest 等 GUEST OS 命令）。
        """
        if not VMRUN.is_file():
            raise VMError(f"找不到 vmrun：{VMRUN}")
        cmd = [str(VMRUN), "-T", "ws"]
        if guest:
            g = self.cfg.get("guest") or {}
            if not (g.get("user") and g.get("password")):
                raise VMError("此操作需要 guest 凭据，请在 config.json 填 guest.user/password")
            cmd += ["-gu", g["user"], "-gp", g["password"]]
        cmd += [str(a) for a in args]
        self.log("vmrun:", " ".join(str(a) for a in args))
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired:
            return {"ok": False, "rc": -1, "out": f"vmrun 超时（{timeout}s）: {' '.join(map(str, args))}"}
        out = ((p.stdout or "") + (p.stderr or "")).strip()
        rc = p.returncode
        if rc > 2 ** 31:  # Windows 上 vmrun 把 -1 报成无符号 4294967295，转回有符号
            rc -= 2 ** 32
        return {"ok": p.returncode == 0, "rc": rc, "out": out}

    @staticmethod
    def _require_confirm(would_do: str, confirm: bool) -> dict | None:
        """
        破坏性操作的确认闸门：confirm!=True 时返回预览 dict，调用方应直接返回它；
        confirm=True 时返回 None，表示放行。保护用户环境不被误操作毁掉。
        """
        if confirm:
            return None
        return {
            "ok": False, "preview": True,
            "message": f"[预览] 将要执行破坏性操作：{would_do}\n确认请传 confirm=true。",
            "would_do": would_do,
        }

    # ======================================================================
    # 快照管理（vmrun 原生）
    # ======================================================================
    def snapshot_list(self) -> dict:
        r = self._vmrun_raw("listSnapshots", self.cfg["vmx"], "showTree")
        return {"ok": r["ok"], "raw": r["out"]}

    def snapshot_create(self, name: str) -> dict:
        if not name or not name.strip():
            raise VMError("快照名不能为空")
        r = self._vmrun_raw("snapshot", self.cfg["vmx"], name)
        return {"ok": r["ok"], "name": name, "raw": r["out"],
                "message": "快照已创建" if r["ok"] else f"创建失败：{r['out']}"}

    def snapshot_revert(self, name: str, confirm: bool = False) -> dict:
        gate = self._require_confirm(f"回滚虚拟机到快照「{name}」（当前未保存状态将丢失）", confirm)
        if gate:
            return gate
        r = self._vmrun_raw("revertToSnapshot", self.cfg["vmx"], name, timeout=180)
        return {"ok": r["ok"], "name": name, "raw": r["out"],
                "message": "已回滚到快照" if r["ok"] else f"回滚失败：{r['out']}"}

    def snapshot_delete(self, name: str, confirm: bool = False,
                        and_children: bool = False) -> dict:
        gate = self._require_confirm(f"删除快照「{name}」" + ("及其子快照" if and_children else ""), confirm)
        if gate:
            return gate
        args = ["deleteSnapshot", self.cfg["vmx"], name]
        if and_children:
            args.append("andDeleteChildren")
        r = self._vmrun_raw(*args)
        return {"ok": r["ok"], "name": name, "raw": r["out"]}

    # ======================================================================
    # 电源扩展：pause / unpause
    # ======================================================================
    def pause(self, resume: bool = False) -> dict:
        action = "unpause" if resume else "pause"
        r = self._vmrun_raw(action, self.cfg["vmx"])
        return {"ok": r["ok"], "action": action, "raw": r["out"]}

    # ======================================================================
    # 客户机文件 / 目录（vmrun 原生，走 guest 凭据，不经共享盘）
    # ======================================================================
    def guest_file_exists(self, path: str) -> dict:
        r = self._vmrun_raw("fileExistsInGuest", self.cfg["vmx"], path, guest=True)
        # vmrun: 存在 rc=0 "The file exists."；不存在 rc=127 "The file does not exist."
        return {"ok": True, "exists": r["rc"] == 0, "path": path, "rc": r["rc"]}

    def guest_dir_exists(self, path: str) -> dict:
        r = self._vmrun_raw("directoryExistsInGuest", self.cfg["vmx"], path, guest=True)
        return {"ok": True, "exists": r["rc"] == 0, "path": path, "rc": r["rc"]}

    def guest_list_dir(self, path: str) -> dict:
        r = self._vmrun_raw("listDirectoryInGuest", self.cfg["vmx"], path, guest=True)
        lines = [ln for ln in r["out"].splitlines() if ln.strip()]
        if lines and lines[0].lower().startswith("directory list:"):
            lines = lines[1:]
        return {"ok": r["ok"], "path": path, "entries": lines, "count": len(lines)}

    def guest_copy_to(self, local_path: str, guest_path: str, confirm: bool = False) -> dict:
        """主机 → 客户机（会覆盖同名文件，默认只返回预览，需 confirm=True 才执行）。"""
        src = Path(local_path)
        if not src.is_file():
            raise VMError(f"本地文件不存在：{src}")
        gate = self._require_confirm(f"复制 {local_path} → 客户机 {guest_path}（可能覆盖）", confirm)
        if gate:
            return gate
        r = self._vmrun_raw("copyFileFromHostToGuest", self.cfg["vmx"],
                            str(src), guest_path, guest=True, timeout=180)
        return {"ok": r["ok"], "local": str(src), "guest": guest_path, "raw": r["out"]}

    def guest_copy_from(self, guest_path: str, local_path: str, confirm: bool = False) -> dict:
        """客户机 → 主机（主机侧同名文件会被覆盖，默认只返回预览）。"""
        gate = self._require_confirm(f"复制客户机 {guest_path} → 主机 {local_path}（可能覆盖）", confirm)
        if gate:
            return gate
        dst = Path(local_path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        r = self._vmrun_raw("copyFileFromGuestToHost", self.cfg["vmx"],
                            guest_path, str(dst), guest=True, timeout=180)
        return {"ok": r["ok"], "guest": guest_path, "local": str(dst), "raw": r["out"],
                "size": dst.stat().st_size if dst.is_file() else None}

    def guest_file_delete(self, path: str, confirm: bool = False) -> dict:
        gate = self._require_confirm(f"删除客户机文件 {path}", confirm)
        if gate:
            return gate
        r = self._vmrun_raw("deleteFileInGuest", self.cfg["vmx"], path, guest=True)
        return {"ok": r["ok"], "path": path, "raw": r["out"]}

    def guest_mkdir(self, path: str, confirm: bool = False) -> dict:
        gate = self._require_confirm(f"在客户机创建目录 {path}", confirm)
        if gate:
            return gate
        r = self._vmrun_raw("createDirectoryInGuest", self.cfg["vmx"], path, guest=True)
        return {"ok": r["ok"], "path": path, "raw": r["out"]}

    def guest_rmdir(self, path: str, confirm: bool = False) -> dict:
        gate = self._require_confirm(f"删除客户机目录 {path}（需为空）", confirm)
        if gate:
            return gate
        r = self._vmrun_raw("deleteDirectoryInGuest", self.cfg["vmx"], path, guest=True)
        return {"ok": r["ok"], "path": path, "raw": r["out"]}

    def guest_rename(self, old: str, new: str, confirm: bool = False) -> dict:
        gate = self._require_confirm(f"客户机重命名 {old} → {new}", confirm)
        if gate:
            return gate
        r = self._vmrun_raw("renameFileInGuest", self.cfg["vmx"], old, new, guest=True)
        return {"ok": r["ok"], "old": old, "new": new, "raw": r["out"]}

    # ======================================================================
    # 进程管理
    # ======================================================================
    def guest_processes(self) -> dict:
        r = self._vmrun_raw("listProcessesInGuest", self.cfg["vmx"], guest=True)
        procs = []
        for ln in r["out"].splitlines():
            m = re.match(r"pid=(\d+),\s*owner=(.*?),\s*cmd=(.*)", ln.strip())
            if m:
                procs.append({"pid": int(m.group(1)), "owner": m.group(2).strip(),
                              "cmd": m.group(3).strip()})
        return {"ok": r["ok"], "count": len(procs), "processes": procs, "raw": r["out"]}

    def guest_kill(self, pid: int, confirm: bool = False) -> dict:
        gate = self._require_confirm(f"结束客户机进程 PID={pid}", confirm)
        if gate:
            return gate
        r = self._vmrun_raw("killProcessInGuest", self.cfg["vmx"], str(pid), guest=True)
        return {"ok": r["ok"], "pid": pid, "raw": r["out"]}

    # ======================================================================
    # 网络 / 设备 / Tools / 变量
    # ======================================================================
    def guest_ip(self, wait: bool = False) -> dict:
        args = ["getGuestIPAddress", self.cfg["vmx"]]
        if wait:
            args.append("-wait")
        r = self._vmrun_raw(*args, timeout=180 if wait else 60)
        return {"ok": r["ok"], "ip": r["out"].splitlines()[0].strip() if r["out"] else "",
                "raw": r["out"]}

    def host_networks(self) -> dict:
        r = self._vmrun_raw("listHostNetworks")
        return {"ok": r["ok"], "raw": r["out"]}

    def tools_state(self) -> dict:
        r = self._vmrun_raw("checkToolsState", self.cfg["vmx"])
        return {"ok": r["ok"], "state": r["out"].splitlines()[0].strip() if r["out"] else "",
                "raw": r["out"]}

    def variable_read(self, name: str, scope: str = "runtimeConfig") -> dict:
        r = self._vmrun_raw("readVariable", self.cfg["vmx"], scope, name)
        return {"ok": r["ok"], "name": name, "scope": scope, "value": r["out"]}

    def variable_write(self, name: str, value: str, scope: str = "runtimeConfig",
                       confirm: bool = False) -> dict:
        gate = self._require_confirm(f"写 VM 变量 {scope}.{name} = {value}", confirm)
        if gate:
            return gate
        r = self._vmrun_raw("writeVariable", self.cfg["vmx"], scope, name, value)
        return {"ok": r["ok"], "name": name, "scope": scope, "value": value, "raw": r["out"]}

    def port_forward_list(self, network: str) -> dict:
        r = self._vmrun_raw("listPortForwardings", network)
        return {"ok": r["ok"], "network": network, "raw": r["out"]}

    def port_forward_set(self, network: str, protocol: str, host_port: int,
                         guest_ip: str, guest_port: int, description: str = "",
                         confirm: bool = False) -> dict:
        gate = self._require_confirm(
            f"设置端口转发 {network} {protocol} 127.0.0.1:{host_port} → {guest_ip}:{guest_port}", confirm)
        if gate:
            return gate
        args = ["setPortForwarding", network, protocol, str(host_port), guest_ip, str(guest_port)]
        if description:
            args.append(description)
        r = self._vmrun_raw(*args)
        return {"ok": r["ok"], "network": network, "host_port": host_port, "raw": r["out"]}

    def port_forward_delete(self, network: str, protocol: str, host_port: int,
                            confirm: bool = False) -> dict:
        gate = self._require_confirm(f"删除端口转发 {network} {protocol}:{host_port}", confirm)
        if gate:
            return gate
        r = self._vmrun_raw("deletePortForwarding", network, protocol, str(host_port))
        return {"ok": r["ok"], "network": network, "host_port": host_port, "raw": r["out"]}

    def device_switch(self, name: str, connect: bool = True, confirm: bool = False) -> dict:
        gate = self._require_confirm(f"{'连接' if connect else '断开'}虚拟设备 {name}", confirm)
        if gate:
            return gate
        action = "connectNamedDevice" if connect else "disconnectNamedDevice"
        r = self._vmrun_raw(action, self.cfg["vmx"], name)
        return {"ok": r["ok"], "device": name, "action": action, "raw": r["out"]}

    # ======================================================================
    # 批量执行（一次调用跑多条命令，共享通道，显著减少往返）
    # ======================================================================
    def batch(self, commands: list[str], timeout: float | None = None,
              stop_on_error: bool = False, parallel: bool = False) -> dict:
        """
        批量执行命令。默认把所有命令拼成一段脚本一次 run（最快，1 次通道往返），
        用分隔符标记每条命令的输出；parallel=True 则用线程池并行提交（多条通道）。
        """
        if not commands:
            return {"ok": True, "count": 0, "results": []}
        if not all(isinstance(c, str) for c in commands):
            raise VMError("commands 必须都是字符串")
        timeout = timeout or self.cfg.get("default_timeout", 120)
        t0 = time.time()

        if parallel:
            # r.ps1 本来就会一次扫描并执行 in/ 下【所有】任务。所以真正的"并行"是：
            # 先把所有任务投递到共享盘（每个独立 job），再【一次】触发执行器，
            # 客户机顺序跑完全部，主机并行读结果。只需 1 次 vmrun，最快也最稳。
            # 注意：绝不能用多线程各自建 VNC——vncdotool/Twisted 的 reactor 是进程级单例，
            # 并发连接会抛 ReactorAlreadyRunning（踩过坑，121s 全失败）。
            self.ensure_layout()
            jobs = []
            for c in commands:
                script = "$ErrorActionPreference = 'Continue'\n" + c + "\n"
                jobs.append((c, self.submit(script)))

            triggered = False
            trigger_mode = "direct"
            if self.cfg.get("prefer_direct", True) and self.direct_available():
                try:
                    triggered = self.direct_trigger(timeout=min(timeout, 60))
                except Exception as e:
                    self.log("batch parallel 直连触发失败:", e)
            if not triggered and self.agent_alive():
                trigger_mode = "agent"
                triggered = True  # agent 每 2s 扫一次，无需显式触发
            if not triggered:
                trigger_mode = "vnc"
                try:
                    self.launch()
                except Exception as e:
                    self.log("batch parallel VNC 触发失败:", e)

            settle = min(30.0, max(8.0, timeout * 0.4))
            results = []
            for c, job in jobs:
                r = self.wait(job, settle)
                if r is None:
                    results.append({"command": c, "ok": False, "exit_code": -1,
                                    "output": "批量执行超时：未拿到结果", "job": job, "mode": trigger_mode})
                else:
                    code, out = r
                    body = self._strip_markers(out).strip()
                    results.append({"command": c, "ok": code == 0, "exit_code": code,
                                    "output": body, "job": job, "mode": trigger_mode})
        else:
            # 单脚本：每条命令用唯一分隔标记包起来，一次执行取回后切分。
            # 分隔符放在命令末尾，配合 0 索引起点，保证每条输出都能对上号。
            marker = "__VM_BATCH_SPLIT_9F3A__"
            parts = []
            for i, c in enumerate(commands):
                # 先打标记再执行命令；下一条的标记会成为本条输出的天然终点
                parts.append(f"Write-Output '{marker}{i}'\n{c}")
            script = "\n".join(parts)
            r = self.run(script, timeout=timeout)
            chunks = re.split(rf"(?m)^{marker}(\d+)\s*$", r["output"])
            outputs = {}
            # chunks = [前导, idx0, body0, idx1, body1, ...]
            for j in range(1, len(chunks) - 1, 2):
                idx, body = int(chunks[j]), chunks[j + 1]
                body = self._strip_markers(body).strip()
                outputs[idx] = body
            results = []
            for i, c in enumerate(commands):
                results.append({"command": c, "ok": r["ok"], "exit_code": r["exit_code"],
                                "output": outputs.get(i, ""), "job": r["job"], "mode": r["mode"]})
            if stop_on_error and not r["ok"]:
                results = results[:1]

        ok = all(x["ok"] for x in results)
        return {"ok": ok, "count": len(results), "succeeded": sum(1 for x in results if x["ok"]),
                "elapsed": round(time.time() - t0, 2), "parallel": parallel, "results": results}

    # ======================================================================
    # 调试机一键配置：取消防护 + HTTP 备用通道 + 常驻代理
    # ======================================================================
    def _run_guest_file(self, name: str, args: str = "", timeout: float = 90) -> dict:
        r"""
        通过 direct 通道执行共享盘上的 guest 脚本（UNC 路径）。

        注意：本方法原先叫 _run_guest_script，与上面"执行一段脚本文本"的同名方法重名，
        Python 只保留后定义的版本，导致 agent_autostart/autostart_status 传脚本文本时
        被当成"文件名"去执行（& '\\vmware-host\Shared Folders\D\v\<脚本正文>'），
        开机自启功能实际失效。这里改名彻底消除歧义：
        脚本文本 → _run_guest_script；已有脚本文件 → _run_guest_file。
        """
        if not self.direct_available():
            return {"ok": False, "error": "需要 direct 通道（guest 凭据）"}
        root = self.share.get("guest_root_unc") or self.share["guest_root"]
        runner = root + "\\" + name
        cmd = f"& '{runner}'"
        if args:
            cmd += " " + args
        rc, out = self._vmrun_direct(cmd, timeout=timeout)
        return {"ok": rc == 0, "rc": rc, "output": out.strip()}

    def relax_security(self, restore: bool = False) -> dict:
        """调试机取消防护（防火墙/Defender/SmartScreen/UAC/IE ESC），可回滚。"""
        self.ensure_layout()
        args = "-Restore" if restore else ""
        r = self._run_guest_file("relax_security.ps1", args=args, timeout=120)
        r["action"] = "restore" if restore else "relax"
        r["hint"] = ("部分设置（UAC/Defender）需重启客户机生效" if not restore
                     else "还原完成，部分设置需重启生效")
        return r

    def setup_debug(self, relax: bool = True, install_http: bool = True,
                    install_agent: bool = True) -> dict:
        """
        一键把一台新虚拟机配置成"调试友好"状态：
          1) 关闭所有防护（可回滚）
          2) 部署 HTTP 备用通道（8080 + 开机自启）
          3) 启动常驻代理
        全部走 direct 通道，幂等可重复执行。
        """
        steps = []
        self.ensure_layout()
        if not self.direct_available():
            return {"ok": False, "error": "一键配置需要 direct 通道", "steps": steps}

        if relax:
            r = self.relax_security(restore=False)
            steps.append({"step": "relax_security", "ok": r["ok"], "detail": r.get("output", r.get("error", ""))[:200]})
        if install_http:
            r = self.http_install()
            steps.append({"step": "http_channel", "ok": r["ok"], "detail": r.get("output", r.get("error", ""))[:200]})
        if install_agent:
            try:
                r = self.agent_install()
                steps.append({"step": "agent", "ok": bool(r.get("ok")), "detail": str(r.get("message", r))[:200]})
            except Exception as e:
                steps.append({"step": "agent", "ok": False, "detail": f"{type(e).__name__}: {e}"})

        overall = all(s["ok"] for s in steps)
        return {
            "ok": overall,
            "steps": steps,
            "hint": "配置完成后建议重启客户机（UAC/Defender 生效）；http 通道可调 vm_http(action='test') 验证",
        }

    def setup_tools(self, action: str = "setup", tools_relative: str | None = None,
                    launcher_name: str | None = None, no_map: bool = False,
                    no_trust: bool = False, no_shortcuts: bool = False,
                    no_verify: bool = False) -> dict:
        """
        让共享主机 D: 上的调试工具在客户机里全部可用（一键、幂等、可回滚）。

        做的事（详见 guest/setup_tools.ps1）：
          1) 把共享 D: 持久映射为客户机 D: 盘，并注册 AtLogOn 自映射任务
          2) 信任 vmware-host UNC、关闭网络启动确认弹窗
          3) 去除所有 EXE 的 MOTW
          4) 桌面生成"调试工具"快捷方式文件夹（正确的目标+工作目录）
          5) 修复旧的 Z:\\D\\... 快捷方式
          6) 逐个启动测试并报告

        action: setup / verify / list / unmap。
        """
        self.ensure_layout()
        if not self.direct_available():
            return {"ok": False, "error": "一键配置需要 direct 通道（guest 凭据）"}
        rel = tools_relative or "Program Files"
        name = launcher_name or "调试工具"
        report_path = self.host_root / "tools_report.json"
        # 客户机 UNC 路径 -> 共享盘；vmrun 独立 session 里 Z: 不可见，必须用 UNC
        share_unc_report = (self.share.get("guest_root_unc") or self.share["guest_root"]) + chr(92) + "tools_report.json"
        args = ["-Action", action, "-ToolsRelative", f"'{rel}'",
                "-LauncherName", f"'{name}'", "-ShareReport", f"'{share_unc_report}'"]
        if no_map:
            args.append("-NoMap")
        if no_trust:
            args.append("-NoTrust")
        if no_shortcuts:
            args.append("-NoShortcuts")
        if no_verify:
            args.append("-NoVerify")
        r = self._run_guest_file("setup_tools.ps1", args=" ".join(args), timeout=180)
        r["action"] = action
        # vmrun 不回传子进程 stdout；脚本把完整 JSON 报告写到共享盘，宿主直接读回
        if report_path.is_file():
            try:
                report = json.loads(report_path.read_text(encoding="utf-8-sig"))
                for k in ("ok", "tools_root", "tool_count", "verified", "ok_count",
                          "fail_count", "failed", "steps", "tools"):
                    if k in report:
                        r[k] = report[k]
            except (ValueError, OSError):
                pass
        r["hint"] = ("未列出的工具若有授权/驱动依赖（如 IDA 许可、HTTP Debugger 驱动），"
                     "需在客户机内单独激活；普通绿色工具已全部可用" if action == "setup"
                     else "unmap 只解除 D: 映射，不删除共享盘上的工具文件")
        return r

    # ======================================================================
    # 扩展后端：VM 生命周期 / 硬件配置 / Tools / 模板（vmcli + REST，零依赖）
    # 实现在 vmware_ext.py；惰性初始化，不装 VMware 也不影响原有 28 个工具。
    # ======================================================================
    def _ext_import(self):
        import vmware_ext
        return vmware_ext

    def vmcli(self, vmx: str | None = None):
        """返回绑定当前 vmx 的 VMCli（可传 vmx 覆盖为多 VM 场景的目标机）。"""
        ext = self._ext_import()
        return ext.VMCli(vmx=vmx or self.cfg["vmx"], verbose=self.verbose)

    def rest(self):
        """返回 VMwareRest 客户端（凭据可用环境变量 VMREST_USERNAME/PASSWORD 注入）。"""
        ext = self._ext_import()
        return ext.VMwareRest()

    # ---- 能力探测：vmcli / vmrest 是否可用 ----
    def ext_capabilities(self) -> dict:
        ext = self._ext_import()
        cli = ext.find_vmcli()
        rest = self.rest()
        probe = rest.request("GET", "/vms")
        return {
            "ok": True,
            "vmcli": cli or None,
            "vmcli_available": bool(cli),
            "rest_base": rest.base,
            "rest_available": probe.get("ok", False),
            "rest_note": probe.get("error", ""),
        }

    # ---- VM 生命周期（vmcli / vmrun） ----
    def vm_list(self, source: str = "all") -> dict:
        """列出虚拟机。source: vmx=按 vmx 路径扫描 / running=vmrun list / rest=REST / all=全部合并。"""
        results = {}
        # 1) 当前配置的 vmx
        if source in ("all", "vmx"):
            cur = self.cfg.get("vmx")
            if cur and Path(cur).is_file():
                results[str(Path(cur).resolve())] = {
                    "path": cur, "name": Path(cur).stem, "source": "config", "running": False}
        # 2) 常见虚拟机目录扫描（深度 3，足够覆盖默认布局）
        if source in ("all", "vmx"):
            roots = [Path(p) for p in (
                self.cfg.get("vm_roots") or [
                    r"D:\Virtual Machines",
                    str(Path.home() / "Documents" / "Virtual Machines"),
                ]) if p]
            for root in roots:
                if not root.is_dir():
                    continue
                try:
                    for p in root.rglob("*.vmx"):
                        k = str(p.resolve())
                        results.setdefault(k, {"path": str(p), "name": p.stem,
                                               "source": "scan", "running": False})
                except OSError:
                    pass
        # 3) vmrun list（运行中的 VM，路径最权威）
        if source in ("all", "running"):
            rc, out = self._vmrun("list")
            for line in out.splitlines():
                line = line.strip()
                if line.lower().endswith(".vmx"):
                    k = str(Path(line).resolve()) if Path(line).is_file() else line
                    if k in results:
                        results[k]["running"] = True
                        results[k]["source"] = "running"
                    else:
                        results[k] = {"path": line, "name": Path(line).stem,
                                      "source": "running", "running": True}
        # 4) REST（可选）——按 vmx 路径归一化合并，避免与 config/scan 重复
        rest_auto = False
        rest_error = None
        if source in ("all", "rest"):
            r = self.rest().vm_list()
            if r.get("ok") and isinstance(r.get("data"), list):
                rest_auto = bool(r.get("autostarted"))
                for vm in r["data"]:
                    vid = str(vm.get("id", ""))
                    vpath = vm.get("path", "")
                    # 有本地 vmx 路径时，归一化 key 与上面合并；否则用 rest:id 单列
                    key = ("rest:" + vid) if not vpath else (
                        str(Path(vpath).resolve()) if Path(vpath).is_file() else vpath)
                    if key in results:
                        # 已由 config/scan/running 发现：补充 REST id，不新增条目
                        results[key].setdefault("id", vid)
                    else:
                        results[key] = {
                            "id": vid, "path": vpath,
                            "name": Path(vpath).stem if vpath else vid,
                            "source": "rest", "running": False}
            elif not r.get("ok"):
                if source == "rest":
                    return r
                rest_error = r.get("error", "REST 不可用")
        vms = list(results.values())
        hint = "用 vm_use(name 或 path) 切换后续工具操作的目标机"
        if rest_auto:
            hint += "（本次 REST 服务为自动拉起）"
        if rest_error:
            hint += f"；REST 源未纳入（{rest_error[:160]}）"
        out = {"ok": True, "count": len(vms), "vms": vms,
               "active": self.cfg.get("vmx"), "hint": hint}
        if rest_error:
            out["rest_error"] = rest_error
        return out

    def vm_use(self, target: str) -> dict:
        """切换当前操作目标 VM：按名称（模糊匹配）或完整 vmx 路径。仅影响本会话。"""
        if not target:
            return {"ok": False, "error": "vm_use 需要 name 或 path"}
        # 直接给了路径
        if target.lower().endswith(".vmx") and Path(target).is_file():
            self.cfg["vmx"] = str(Path(target).resolve())
            self._power_cache = None
            return {"ok": True, "vmx": self.cfg["vmx"], "message": f"已切换到 {target}"}
        # 名称匹配：VM 名 / 文件名(stem) / 所在目录名都算（如 <你的虚拟机> 是目录名）
        candidates = self.vm_list("all").get("vms", [])
        t = target.lower()
        def _match(v):
            fields = [v.get("name", "")]
            if v.get("path"):
                p = Path(v["path"])
                fields += [p.stem, p.parent.name]
            return any(t in str(f).lower() for f in fields)
        hits = [v for v in candidates if _match(v)]
        if not hits:
            return {"ok": False, "error": f"找不到名称含 '{target}' 的虚拟机",
                    "available": [v.get("name") for v in candidates]}
        # REST 记录带的是真实本地 vmx 路径，同样可作为 vmcli/vmrun 目标；
        # 只要 path 指向存在的 vmx 即可，不再按 source 白名单排除。
        vms = [h for h in hits if h.get("path") and Path(h["path"]).is_file()]
        if not vms:
            # 有匹配但路径不可用：给出明确原因（REST-only 且无 path / vmx 已失效）
            named = [h.get("name") for h in hits]
            return {"ok": False,
                    "error": "匹配到的 VM 没有可用的本地 vmx 路径（记录可能来自 REST 但未返回 path，或 vmx 文件已不存在）",
                    "matched": named}
        chosen = sorted(vms, key=lambda v: len(v["name"]))[0]
        self.cfg["vmx"] = str(Path(chosen["path"]).resolve())
        self._power_cache = None
        return {"ok": True, "vmx": self.cfg["vmx"], "message": f"已切换到 {chosen['name']}"}

    def vm_clone(self, dest_path: str, clone_type: str = "full",
                 snapshot: str = "", clone_name: str = "") -> dict:
        """克隆当前 VM（vmrun clone）。破坏性：需 confirm 闸门在 MCP/CLI 层控制。"""
        ext = self._ext_import()
        vmx = self.cfg["vmx"]
        args = ["clone", vmx, dest_path, clone_type]
        if snapshot:
            args.append(f"-snapshot={snapshot}")
        if clone_name:
            args.append(f"-cloneName={clone_name}")
        rc, out = self._vmrun(*args, timeout=300)
        return {"ok": rc == 0, "rc": rc, "dest": dest_path,
                "clone_type": clone_type, "raw": out.strip()}

    def vm_upgrade(self) -> dict:
        """升级虚拟机硬件格式（vmrun upgradeVM）。"""
        rc, out = self._vmrun("upgradevm", self.cfg["vmx"], timeout=180)
        return {"ok": rc == 0, "rc": rc, "raw": out.strip()}

    def vm_create(self, name: str, dir_path: str, guest_type: str = "windows9-64") -> dict:
        """新建虚拟机（vmcli VM Create）。"""
        return self.vmcli().vm_create(name, dir_path, guest_type)

    # ---- 硬件配置：用 action 分派，减少 MCP 工具数量 ----
    def hardware(self, group: str, action: str, **kw) -> dict:
        """统一硬件配置入口。group: chipset/disk/nic/share/serial/sata/nvme/vprobes/config。"""
        cli = self.vmcli()
        g, a = group.lower(), action.lower()
        if g == "chipset":
            if a == "query": return cli.chipset_query()
            if a == "cpu": return cli.chipset_set_cpu(int(kw["count"]))
            if a == "memory": return cli.chipset_set_memory(int(kw["size_mb"]))
            if a == "cores": return cli.chipset_set_cores(int(kw["cores"]))
            if a == "threads": return cli.chipset_set_threads(int(kw["threads"]))
        elif g == "disk":
            if a == "query": return cli.disk_query()
            if a == "create": return cli.disk_create(kw["filepath"], int(kw["size_gb"]),
                                                     int(kw.get("disk_type", 0)),
                                                     kw.get("adapter", "scsi"))
            if a == "extend": return cli.disk_extend(kw["label"], int(kw["size_gb"]))
            if a == "purge": return cli.disk_purge(kw["label"])
        elif g in ("nic", "ethernet"):
            if a == "query": return cli.nic_query()
            m = {"connect": cli.nic_set_connection, "network": cli.nic_set_network,
                 "present": cli.nic_set_present, "connected": cli.nic_set_connected,
                 "device": cli.nic_set_device, "purge": cli.nic_purge}
            if a in m:
                fn = m[a]
                if a == "connect": return fn(kw["label"], kw["value"])
                if a == "purge": return fn(kw["label"])
                if a == "device": return fn(kw["label"], kw["value"])
                return fn(kw["label"], bool(kw.get("value", True)))
        elif g in ("share", "hgfs"):
            if a == "query": return cli.hgfs_query()
            m = {"enabled": cli.hgfs_set_enabled, "path": cli.hgfs_set_path,
                 "name": cli.hgfs_set_name, "read": cli.hgfs_set_read,
                 "write": cli.hgfs_set_write, "present": cli.hgfs_set_present}
            if a in m:
                fn = m[a]
                if a in ("enabled", "read", "write", "present"):
                    return fn(kw["label"], bool(kw.get("value", True)))
                return fn(kw["label"], kw["value"])
        elif g in ("serial", "sata", "nvme"):
            q = {"serial": cli.serial_query, "sata": cli.sata_query, "nvme": cli.nvme_query}[g]
            sp = {"serial": cli.serial_set_present, "sata": cli.sata_set_present,
                  "nvme": cli.nvme_set_present}[g]
            purge = {"serial": cli.serial_purge, "sata": cli.sata_purge,
                     "nvme": cli.nvme_purge}[g]
            if a == "query": return q()
            if a == "present": return sp(kw["label"], bool(kw.get("value", True)))
            if a == "purge": return purge(kw["label"])
        elif g == "vprobes":
            if a == "query": return cli.vprobes_query()
            if a == "enabled": return cli.vprobes_set_enabled(bool(kw.get("value", True)))
            if a == "load": return cli.vprobes_load(kw["value"])
            if a == "reset": return cli.vprobes_reset()
        elif g == "config":
            if a == "query": return cli.config_query()
            if a == "set": return cli.config_set(kw["key"], kw["value"])
        return {"ok": False, "error": f"未知的硬件配置组合：group={group} action={action}"}

    # ---- Tools / 模板 ----
    def tools_action(self, action: str, vmx: str | None = None) -> dict:
        """vmcli Tools：query / install / upgrade。"""
        cli = self.vmcli(vmx)
        a = action.lower()
        if a == "query": return cli.tools_query()
        if a == "install": return cli.tools_install()
        if a == "upgrade": return cli.tools_upgrade()
        return {"ok": False, "error": f"未知 Tools 操作：{action}（可选 query/install/upgrade）"}

    def template_action(self, action: str, **kw) -> dict:
        """模板：create(从当前 VM) / deploy(从模板)。"""
        cli = self.vmcli()
        if action == "create":
            return cli.template_create(kw["template_path"], kw["name"])
        if action == "deploy":
            return cli.template_deploy(kw["template_path"], kw.get("dest_path"))
        return {"ok": False, "error": f"未知模板操作：{action}（可选 create/deploy）"}

    # ---- REST 可选后端（生命周期 / 网络 / 共享文件夹） ----
    def rest_action(self, group: str, action: str, **kw) -> dict:
        """REST 入口。group: vm/power/nic/folder/network/portforward。服务未启动会返回明确提示。"""
        r = self.rest()
        g, a = group.lower(), action.lower()
        if g == "vm":
            if a == "list": return r.vm_list()
            if a == "get": return r.vm_get(kw["vm_id"])
            if a == "clone": return r.vm_clone(kw["vm_id"], kw["name"])
            if a == "delete": return r.vm_delete(kw["vm_id"])
            if a == "update": return r.vm_update(kw["vm_id"],
                                                  kw.get("cpu"), kw.get("memory_mb"))
        elif g == "power":
            if a == "get": return r.power_get(kw["vm_id"])
            if a == "set": return r.power_set(kw["vm_id"], kw["state"])
        elif g == "nic":
            if a == "list": return r.nic_list(kw["vm_id"])
            if a == "create": return r.nic_create(kw["vm_id"], kw.get("nic_type") or kw.get("type") or "nat")
            if a == "delete": return r.nic_delete(kw["vm_id"], int(kw["index"]))
        elif g == "folder":
            if a == "list": return r.folder_list(kw["vm_id"])
            if a == "create": return r.folder_create(kw["vm_id"], kw["folder_id"], kw["host_path"])
            if a == "delete": return r.folder_delete(kw["vm_id"], kw["folder_id"])
        elif g == "network":
            if a == "list": return r.network_list()
        elif g == "portforward":
            if a == "list": return r.portforward_list(kw["vmnet"])
            if a == "set": return r.portforward_set(kw["vmnet"], kw.get("protocol", "tcp"),
                                                     int(kw["port"]), kw["guest_ip"],
                                                     int(kw["guest_port"]))
            if a == "delete": return r.portforward_delete(kw["vmnet"],
                                                           kw.get("protocol", "tcp"), int(kw["port"]))
        return {"ok": False, "error": f"未知的 REST 操作：group={group} action={action}"}
