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
import math
import os
import re
import secrets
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
# HTTP 备用通道的响应上限：客户机脚本可以回传任意文本，直接 r.read() 会把
# 几十 MB 日志一次性装进 MCP 进程内存；截断后仍保留前面的关键输出。
MAX_HTTP_RESPONSE = 8 * 1024 * 1024

VMRUN = Path(r"C:\Program Files\VMware\VMware Workstation\vmrun.exe")
_VMRUN_DIRS = (
    r"C:\Program Files\VMware\VMware Workstation",
    r"C:\Program Files (x86)\VMware\VMware Workstation",
)

# 危险 Unicode 字符：控制/格式字符（Cc/Cf）与常见同形字符。
# 这些字符在文件名/命令参数里会造成两类真实风险：
#   1) 显示欺骗：U+202E（RIGHT-TO-LEFT OVERRIDE）让文件名在资源管理器里显示成
#      看起来无害的名字，诱导用户确认破坏性操作；
#   2) 解析/注入：U+2028/U+2029 是行分隔符，PowerShell/日志按行切分时会把一段参数
#      拆成多行；全角斜杠可伪装路径绕过朴素的字符串判断。
# 用正则一次性扫描（C 实现），对长脚本也是 O(n) 且不拖慢启动。
# 分两级：控制/格式字符在任何场景都危险（脚本、粘贴文本、路径都拒绝）；
# 同形字符（全角斜杠/不换行空格）只在路径/文件名/参数名场景危险——
# paste_text/script 明确支持中文，中文正文里出现全角标点是合法的，不能误伤。
_UNICODE_CTRL_RE = re.compile(
    "["
    "\u0080-\u009f"          # C1 控制字符（ord 128~159，旧检查 ord<32 漏掉）
    "\u00ad"                 # 软连字符
    "\u0600-\u0605\u061c\u06dd\u070f\u0890-\u0891\u08e2"
    "\u180e"                 # 蒙古文元音分隔符
    "\u200b-\u200f"          # 零宽空格/连接符/方向标记
    "\u2028-\u202e"          # 行/段分隔符、LRE/RLE/PDF/LRO/RLO
    "\u2060-\u2064\u2066-\u206f"  # 不可见运算符、方向隔离
    "\ufeff"                 # BOM / 零宽不换行空格
    "\ufff9-\ufffb"          # 对象替换符
    "]"
)
# 同形字符：仅在路径/文件名/参数名场景拒绝（中文正文里合法，不能一刀切）
_UNICODE_CONFUSABLE_RE = re.compile("[\u00a0\uff0f\uff3c]")  # NBSP、全角斜杠
# 路径/文件名/参数名专用：控制 + 同形一起拦
_UNICODE_DANGER_RE = re.compile(_UNICODE_CTRL_RE.pattern + "|" + _UNICODE_CONFUSABLE_RE.pattern)


def _is_ascii_number(value, integer_only: bool = False) -> bool:
    """字符串是否为纯 ASCII 十进制写法（含符号；浮点另可含小数点/指数）。

    int('１２３')、float('١٢') 会成功把全角/阿拉伯数字转成普通数字，
    与 MCP/CLI 层的 ASCII-only 校验不一致。数值 helper 在调用 int/float 前
    用它挡住非 ASCII 写法，避免同一输入在不同层得到不同结果。
    """
    if not isinstance(value, str):
        return True  # 非字符串交给原来的类型分支处理
    pattern = (r"[+-]?[0-9]+" if integer_only else
               r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
    return bool(re.fullmatch(pattern, value.strip()))


def _strict_number(value, what: str, *, integer: bool = False):
    """严格数值解析：拒绝 bool 与非 ASCII 数字写法。

    裸 int()/float() 有两个静默陷阱：
      1) int(True)==1 / float(True)==1.0 —— 手改配置写 true 会被当成数值 1；
      2) int('１２')==12 / float('١٢')==12.0 —— 全角/阿拉伯数字被无声转换。
    项目其余校验器（_safe_port/_safe_int/vmware_ext._as_int_exact/MCP 层）
    都已经拒绝这两种写法，配置解析若漏掉就会出现"同一输入两层两种结果"。
    本 helper 收敛这一口径：合法则返回 int/float，否则抛 ValueError。
    """
    if isinstance(value, bool):
        raise ValueError(f"{what} 不能是布尔值：{value!r}")
    if not _is_ascii_number(value, integer_only=integer):
        raise ValueError(f"{what} 必须是 ASCII {'整数' if integer else '数字'}：{value!r}")
    if integer:
        if isinstance(value, float) and not value.is_integer():
            raise ValueError(f"{what} 必须是整数，不能是小数：{value!r}")
        return int(value)
    return float(value)


def _has_ctl(text: str) -> bool:
    """是否含 C0 控制字符或 DEL(0x7F)：所有拼命令行/路径/文件名的参数统一拦这一层。

    历史坑：各 helper 有的只判 ord<32、有的还判 ==127，导致 DEL 在快照名/
    job 名里被放行、在普通文本里却被拒。控制字符会破坏下游按行解析、参数
    边界与显示，统一由这一函数判定，避免再次出现"同字符两种结局"。
    """
    return any(ord(c) < 32 or ord(c) == 127 for c in text)


def _brief(value, limit: int = 120) -> str:
    """安全截断用户输入用于错误信息回显，避免超长值撑爆 MCP 响应/日志。

    白名单类字段（scope/protocol 等）没有独立 max_len，畸形输入可能长达十万
    字符；直接用 {value!r} 会把整段塞进错误文本。这里保留头部并标注省略。
    """
    r = repr(value)
    # 报告原始值的字符数（repr 会因引号多算 2），让"共 N 字符"与用户输入一致。
    n = len(value) if isinstance(value, str) else len(r)
    return r if len(r) <= limit else r[:limit] + f"...(共 {n} 字符)"


def find_vmrun() -> Path:
    """解析 vmrun 实际路径：VMRUN_PATH > 默认安装目录 > PATH。

    旧实现把 VMRUN 写死在默认安装目录，VMware 装在自定义盘、或只把 vmrun.exe
    加进 PATH 时，direct_available() 会误判"未安装"，整条最快通道被白白禁用，
    而 vmware_ext 的文档又承诺了 VMRUN_PATH——两处行为不一致。
    返回值始终是 Path；找不到时回退常量，让原有错误提示保持不变。
    """
    env = os.environ.get("VMRUN_PATH")
    if env:
        p = Path(env)
        if p.is_file():
            return p
    if VMRUN.is_file():
        return VMRUN
    for d in _VMRUN_DIRS:
        p = Path(d) / "vmrun.exe"
        if p.is_file():
            return p
    found = shutil.which("vmrun.exe") or shutil.which("vmrun")
    return Path(found) if found else VMRUN


def _as_bool(v, default: bool = True) -> bool:
    """把布尔/字符串值解析为 bool。

    MCP 的参数校验只接受 boolean，但 CLI 与直接调用 VM 类时可能传 "false"/"0"，
    此时 bool("false") 会是 True —— 对 present/enabled 这类开关是危险的静默错误。
    这里统一按常见真值字符串解析；无法识别时回退 default。
    """
    if isinstance(v, bool):
        return v
    if v is None or v == "":
        return default
    if isinstance(v, float) and not math.isfinite(v):
        # NaN/Infinity 的 bool() 恒为 True：手改配置或脚本误传时，
        # relax/confirm/connect 这类开关会被悄悄"开启"，回退默认值更安全。
        return default
    if isinstance(v, (int, float)):
        return bool(v)
    s = str(v).strip().lower()
    if s in ("true", "1", "yes", "on", "enabled"):
        return True
    if s in ("false", "0", "no", "off", "disabled"):
        return False
    return default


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
        # 用迭代后序遍历代替递归：深层嵌套配置（实测 2000 层）曾抛
        # RecursionError，且 expand 在 reject_nonfinite 之后调用，必须先稳住。
        if not isinstance(v, (dict, list)):
            return v
        root = [] if isinstance(v, list) else {}
        stack = [(v, root, None)]  # (源节点, 目标容器, list 索引或 dict 键)
        while stack:
            src, dst, key = stack.pop()
            items = enumerate(src) if isinstance(src, list) else src.items()
            for k, val in items:
                if isinstance(val, (dict, list)):
                    child = [] if isinstance(val, list) else {}
                    if isinstance(dst, list):
                        dst.append(child)
                    else:
                        dst[k] = child
                    stack.append((val, child, None))
                elif isinstance(val, str):
                    expanded = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}",
                                      lambda m: os.environ.get(m.group(1), m.group(0)), val)
                    if isinstance(dst, list):
                        dst.append(expanded)
                    else:
                        dst[k] = expanded
                else:
                    if isinstance(dst, list):
                        dst.append(val)
                    else:
                        dst[k] = val
        return root

    @staticmethod
    def _reject_json_constant(value):
        """拒绝 JSON 标准之外的 NaN/Infinity/-Infinity。

        Python 的 json.loads 默认接受这三个常量，但它们是非法 JSON；
        配置文件里出现时会绕过后续数值校验（timeout=NaN 会让等待预算失效）。
        """
        raise ValueError(f"非法 JSON 常量：{value}")

    @classmethod
    def _reject_nonfinite(cls, value, where="配置"):
        """迭代拒绝浮点非有限值（1e400 等数字字面量解析出的 inf）。

        parse_constant 只拦 NaN/Infinity 这类标识符，拦不住 1e400 这种合法
        数字字面量——json.loads 会把它解析成 inf。inf 流到下游会在
        apply_config_defaults 的 int(mcp_max_text) 处抛 OverflowError 让服务端
        启动崩溃，或让 wait 的预算失效。在加载入口统一拦掉，且不依赖字段名。

        用显式栈而非递归：深层嵌套配置（实测 2000 层）曾让递归版抛
        RecursionError 泄漏到 CLI/MCP 启动阶段，堆栈里只有一串 _reject_nonfinite。
        """
        stack = [(value, where)]
        while stack:
            cur, path = stack.pop()
            if isinstance(cur, float) and not math.isfinite(cur):
                raise ValueError(f"{path}含非有限数值：{cur!r}")
            if isinstance(cur, dict):
                stack.extend((v, f"{path}.{k}") for k, v in cur.items())
            elif isinstance(cur, list):
                stack.extend((v, f"{path}[{i}]") for i, v in enumerate(cur))

    @classmethod
    def load(cls, path=None):
        p = Path(path) if path else DEFAULT_CONFIG
        if not p.is_file():
            raise FileNotFoundError(f"找不到配置文件：{p}")
        try:
            raw = json.loads(p.read_text(encoding="utf-8-sig"),
                             parse_constant=cls._reject_json_constant)
            # parse_constant 拦不住 1e400 这类数字字面量（会被解析成 inf），
            # 递归再拦一次，避免 inf 流到下游让服务端启动崩溃。
            cls._reject_nonfinite(raw)
        except (OSError, UnicodeError, ValueError) as e:
            # 手改 config.json 写错语法是常见事；CLI/MCP 启动阶段不该刷 traceback。
            raise VMError(f"配置文件读取/解析失败：{p}（{type(e).__name__}: {e}）") from e
        if not isinstance(raw, dict):
            raise VMError(f"配置文件格式错误：{p} 的顶层必须是 JSON 对象，"
                          f"实际是 {type(raw).__name__}")
        # 去掉以 _ 开头的说明字段
        raw = {k: v for k, v in raw.items() if not k.startswith("_")}
        for k in ("vnc", "share"):
            if isinstance(raw.get(k), dict):
                raw[k] = {kk: vv for kk, vv in raw[k].items() if not kk.startswith("_")}

        # 先展开 config.json 里的 ${ENV} 占位符，再应用环境变量覆盖。
        # 顺序不能反：环境变量提供的值必须原样使用（密码里含 ${...} 时
        # 二次展开会把它换成别的值，实测 pw-${X} 变成 pw-EXPANDED）。
        raw = cls._expand(raw)
        for env, path_parts in cls.ENV_OVERRIDES.items():
            val = os.environ.get(env)
            if val is None or val == "":
                continue
            node = raw
            for part in path_parts[:-1]:
                # 配置里 guest/vnc 被写成字符串时，node.get(part) 返回的不是 dict，
                # 先前在字符串上 .get 会抛 AttributeError；统一重置为对象。
                if not isinstance(node, dict) or not isinstance(node.get(part), dict):
                    if isinstance(node, dict):
                        node[part] = {}
                    else:
                        break
                if isinstance(node, dict):
                    node = node[part]
            node[path_parts[-1]] = val

        return cls(raw)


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
        # 直接 self.cfg.share 在配置缺字段时抛 AttributeError，CLI 会刷栈；
        # 共享盘是任务通道的地基，缺了就给明确 VMError，让启动阶段即可诊断。
        share = self.cfg.get("share")
        if not isinstance(share, dict) or not isinstance(share.get("host_root"), str) \
                or not share["host_root"].strip():
            raise VMError("配置错误：缺少 share.host_root（共享盘根目录），"
                          "请检查 config.json 或 config.example.json")
        self.share = share
        vmx = self.cfg.get("vmx")
        if not isinstance(vmx, str) or not vmx.strip():
            raise VMError("配置错误：缺少 vmx（目标虚拟机路径），"
                          "请检查 config.json 或先用 vm_use 指定")
        self.host_root = Path(self.share["host_root"])
        self.in_dir = self.host_root / "in"
        self.run_dir = self.host_root / "run"
        self.out_dir = self.host_root / "out"
        self.debug_dir = self.host_root / "debug"
        # power("status") 的 vmrun list 单次约 260~300ms。AI 调试常连续调
        # status/doctor，各自跑一次很浪费。缓存 2 秒内的结果；电源变更操作主动失效。
        self._power_cache: tuple[float, dict] | None = None
        # 数值配置在启动时统一规范化：手改 config.json 写错类型（如
        # default_timeout='fast'、launch_retries=-1）不该在使用时才抛栈。
        self._normalize_timing_config()
        # guest 脚本发布缓存：src.name -> (mtime_ns, size, 发布后大小)
        self._published: dict[str, tuple[int, int, int]] = {}

    def _normalize_timing_config(self) -> None:
        """把数值型配置收敛到安全范围；非法值回退默认并记录一次。
        覆盖 default_timeout / launch_retries / agent_heartbeat_seconds / type_delay。"""
        defaults = {
            "default_timeout": (120.0, 1.0, 86400.0),
            "launch_retries": (3, 0, 100),
            "agent_heartbeat_seconds": (10.0, 1.0, 3600.0),
            "type_delay": (0.012, 0.0, 10.0),
        }
        for key, (default, lo, hi) in defaults.items():
            if key not in self.cfg:
                continue
            raw = self.cfg[key]
            try:
                # 用严格解析：bool/全角数字此前会被 float() 静默接受
                # （float(True)=1.0、float('１２')=12.0），让 default_timeout=true
                # 变成 1 秒超时、type_delay='１２' 变成 12 秒/字符卡死。
                val = _strict_number(raw, key)
            except (TypeError, ValueError, OverflowError):
                val = default
            if not math.isfinite(val) or not lo <= val <= hi:
                val = default
            # 重试次数保持整数语义；其余保持浮点。
            self.cfg[key] = int(val) if key == "launch_retries" else val

        # 布尔配置同样要规范化。用户手改 config.json 时容易写成字符串
        # "false"/"no"，而下游 `if prefer_direct` 会把非空字符串当 True，
        # 让 --no-direct / prefer_direct=false 静默失效、错误启用直连通道。
        # 用统一的 _as_bool 解析，未知字符串回退该字段的默认值。
        bool_defaults = {"prefer_direct": True}
        for key, default in bool_defaults.items():
            if key in self.cfg:
                self.cfg[key] = _as_bool(self.cfg[key], default)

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
            if not src.is_file() or src.is_symlink():
                # 符号链接可能指向 guest 目录外的敏感文件；只发布真实文件。
                continue
            if src.suffix.lower() not in (".ps1", ".cmd"):
                # 只发布客户机需要的脚本类型，跳过 .tmp/.bak/编辑器临时文件。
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
                # 客户机 agent / HTTP @trigger@ 可能随时执行共享盘上的脚本；
                # 直接覆盖会让它读到写了一半的文件。同目录临时文件 + replace 原子发布。
                self._write_bytes_atomic(dst, data)
                self._published[src.name] = (*sig, len(data))
                self.log("发布 guest 脚本:", src.name)
            except OSError as e:
                self.log("发布失败:", src.name, e)

    @staticmethod
    def _safe_child_name(name: str, what: str = "name") -> str:
        """校验用户提供的文件名/任务名，确保只是单个文件名、不会逃出目标目录。

        实测 put(name='../escaped.txt') 会把文件写到共享 in/ 之外——MCP 的 vm_put
        暴露了 name，AI 拼错或恶意输入都可能越界。这里统一拦下：
          * 空 / 非字符串
          * 绝对路径、Windows/Posix 分隔符、盘符/冒号（NTFS 备用数据流）、
            ..、以及 NUL 等控制字符
        合法例子：报告.txt / a_b-1.ps1 / j20260101_123456_abcd
        """
        if not isinstance(name, str) or not name.strip():
            raise VMError(f"{what} 必须是非空文件名")
        n = name.strip()
        if n in (".", "..") or any(c in n for c in ('/', '\\', ':', '\x00')):
            raise VMError(f"{what} 不能包含路径分隔符、盘符或 '..'：{name!r}")
        if _has_ctl(n):
            raise VMError(f"{what} 不能包含控制字符：{name!r}")
        # Unicode 双向控制符/零宽字符/同形分隔符：可用于文件名显示欺骗、
        # 绕过路径判断或破坏下游按行解析。统一拦下。
        bad = _UNICODE_DANGER_RE.search(n)
        if bad:
            raise VMError(f"{what} 不能包含 Unicode 控制/同形字符"
                          f"（U+{ord(bad.group()):04X}）：{name!r}")
        if Path(n).name != n or Path(n).is_absolute():
            raise VMError(f"{what} 必须是单个文件名，不能是路径：{name!r}")
        # Windows 保留设备名（CON/NUL/COM1...）无法作为真实文件名；直接调用
        # 会失败或写到诡异位置。末尾的点/空格也会被系统静默去掉，可能造成同名覆盖。
        stem = n.split(".", 1)[0].upper()
        reserved = {"CON", "PRN", "AUX", "NUL"} | {
            f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}
        if stem in reserved or n != n.rstrip(". "):
            raise VMError(f"{what} 使用了 Windows 保留文件名或以点/空格结尾：{name!r}")
        return n

    @staticmethod
    def _safe_vmrun_arg(value: str, what: str, max_len: int = 1024) -> str:
        """校验拼给 vmrun 的文字参数（快照名等）：非空、无控制字符、长度有界。

        旧实现只判 ord<32（漏 DEL）且无长度上限——10 万字符的快照名会整段
        拼进命令行，可能被 vmrun 截断或撑爆。与 _safe_text 对齐：拦 C0+DEL，
        默认上限 1024（快照/设备名远用不到这么长），超长直接友好拒绝。
        """
        if not isinstance(value, str) or not value.strip():
            raise VMError(f"{what} 不能为空")
        v = value.strip()
        if _has_ctl(v):
            raise VMError(f"{what} 不能包含控制字符：{value!r}")
        bad = _UNICODE_DANGER_RE.search(v)
        if bad:
            raise VMError(f"{what} 不能包含 Unicode 控制/同形字符"
                          f"（U+{ord(bad.group()):04X}）：{value!r}")
        if len(v) > max_len:
            raise VMError(f"{what} 过长（上限 {max_len} 字符，实际 {len(v)}）")
        return v

    @staticmethod
    def _safe_action(value: str, what: str, max_len: int = 128) -> str:
        """分派类 action/group 必须可 .lower()；直接调 core 时也要给友好错误。

        长度有界：action 是内部枚举（start/stop/tcp/...），超长值只会出现在
        "不支持的操作：{action}" 的错误回显里，10 万字符会把 MCP 响应撑爆。
        """
        if not isinstance(value, str) or not value.strip():
            raise VMError(f"{what} 必须是非空字符串，实际 {value!r}")
        v = value.strip()
        if len(v) > max_len:
            raise VMError(f"{what} 过长（上限 {max_len} 字符，实际 {len(v)}）")
        return v.lower()

    @staticmethod
    def _safe_rest_id(value, what: str = "vm_id") -> str:
        """REST 的资源 ID 会拼进 URL 路径段，除文件名规则外还要挡 URL 元字符。"""
        v = VM._safe_child_name(str(value), what)
        if any(c in v for c in ("?", "#", "%", "*")):
            raise VMError(f"{what} 含 URL 特殊字符：{value!r}")
        return v

    @staticmethod
    def _nonneg(value, what: str, *, integer: bool = False,
                maximum: int | float | None = None):
        """共用入口的数值边界：MCP/CLI 已校验，但直接调用 core 的代码同样要受保护。

        负数会让切片语义反转（history(-1) 变成"除最后一条外全部"），
        clean(hours=-1) 会把截止日期算到未来从而清光结果；NaN/无穷也会产生
        难以解释的行为。这里统一转成 VMError，避免把脏值传到业务层。

        maximum 用于有天然上限的参数（如 PID 是 32 位）——默认 None 保持既有调用
        的行为不变，需要收敛的调用点显式传入。
        """
        if isinstance(value, bool):
            raise VMError(f"{what} 必须是数字，不能是布尔值")
        # int(1.9) 会静默截断成 1；计数类参数不该悄悄改变用户意图。
        if integer and isinstance(value, float) and not value.is_integer():
            raise VMError(f"{what} 必须是整数：{value!r}")
        if not _is_ascii_number(value, integer_only=integer):
            raise VMError(f"{what} 必须是 ASCII {'整数' if integer else '数字'}：{value!r}")
        try:
            num = int(value) if integer else float(value)
        except (TypeError, ValueError, OverflowError):
            raise VMError(f"{what} 必须是{'整数' if integer else '数字'}：{value!r}")
        # math.isfinite 会把超大 int 转 float，10**400 / 2**2000 这类合法大整数
        # 会抛 OverflowError（MCP 层 _is_finite_number 已处理，但直接调 core 的
        # CLI/脚本没有那层守护）。int 本身天然有限，只有 float 才需要判 isfinite。
        if isinstance(num, float) and not math.isfinite(num):
            raise VMError(f"{what} 必须是有限数值：{value!r}")
        if num < 0:
            raise VMError(f"{what} 不能为负数：{num}")
        if maximum is not None and num > maximum:
            raise VMError(f"{what} 不能超过 {maximum}：{num}")
        return num

    @staticmethod
    def _safe_port(value, what: str = "port") -> int:
        """端口必须是 1~65535 的整数；0 是 schema 的'未提供'哨兵，不能下发。

        非整数浮点（如 80.9）此前被 int() 静默截断成 80，而字符串 '80.9' 却因
        int('80.9') 抛错被拒绝——同一意图两种写法结果相反，且静默改变用户指定的
        端口。这里与 _safe_int 对齐：float 必须是整数值才接受。
        """
        if isinstance(value, bool):
            raise VMError(f"{what} 必须是 1~65535 的整数：{value!r}")
        if isinstance(value, float) and not value.is_integer():
            raise VMError(f"{what} 必须是整数，不能是小数为 {value!r}")
        if not _is_ascii_number(value, integer_only=True):
            raise VMError(f"{what} 必须是 1~65535 的整数：{value!r}")
        try:
            n = int(value)
        except (TypeError, ValueError, OverflowError):
            # int(float('inf')) 抛 OverflowError；不接住会把脏值变成 traceback
            raise VMError(f"{what} 必须是 1~65535 的整数：{value!r}")
        if not 1 <= n <= 65535:
            raise VMError(f"{what} 必须在 1~65535：{n}")
        return n

    @staticmethod
    def _safe_ipv4(value, what: str = "ip") -> str:
        """校验 IPv4 地址格式：vmrun 端口转发的 guest IP 必须是合法 IPv4。

        非法值（如 '999.1.1.1'、'1.2.3.4;evil'、'not-an-ip'）此前会被原样
        拼进 vmrun 命令，服务端只报一句含糊的失败，排查困难。这里在核心层
        用标准库 ipaddress 明确拒绝，且不引入第三方依赖。
        """
        if not isinstance(value, str):
            raise VMError(f"{what} 必须是 IPv4 地址字符串，实际 {type(value).__name__}")
        ip = value.strip()
        # ipaddress 只接受纯 IPv4 字面量；reject 主机名/带端口/前导零等歧义写法。
        try:
            import ipaddress
            parsed = ipaddress.ip_address(ip)
        except ValueError:
            raise VMError(f"{what} 必须是合法的 IPv4 地址：{value!r}")
        if parsed.version != 4:
            raise VMError(f"{what} 必须是 IPv4 地址（收到 IPv6）：{value!r}")
        return ip

    @staticmethod
    def _safe_variable_scope(value, what: str = "scope") -> str:
        """vmrun readVariable/writeVariable 的 scope 白名单。

        只接受 runtimeConfig / globalConfig。此前任意字符串（'../../evil'、
        'memory'）会被原样传给 vmrun 生成无效命令，报错含糊难排查；白名单
        还能防止把非预期的作用域名透传到客户机。
        """
        s = value.strip() if isinstance(value, str) else value
        if s not in ("runtimeConfig", "globalConfig"):
            raise VMError(f"{what} 只能是 runtimeConfig 或 globalConfig：{_brief(value)}")
        return s

    @staticmethod
    def _safe_text(value, what: str, *, allow_empty: bool = False,
                   max_len: int = 4096) -> str:
        """校验拼进命令行/路径的文本参数：类型、控制字符、长度。

        MCP/CLI 的 schema 挡不住直接调 VM 类的脚本；这类参数一旦含换行或超长，
        会被 vmrun/PowerShell 当成额外参数或撑爆命令行。统一在核心层再挡一次。
        """
        if not isinstance(value, str):
            raise VMError(f"{what} 必须是字符串，实际 {type(value).__name__}")
        if not allow_empty and not value.strip():
            raise VMError(f"{what} 不能为空")
        if _has_ctl(value):
            raise VMError(f"{what} 不能包含控制字符：{value!r}")
        # 只拦真正的控制/格式字符；全角标点在中文脚本/粘贴文本里合法，不误伤。
        bad = _UNICODE_CTRL_RE.search(value)
        if bad:
            raise VMError(f"{what} 不能包含 Unicode 控制字符"
                          f"（U+{ord(bad.group()):04X}）")
        if len(value) > max_len:
            raise VMError(f"{what} 过长（上限 {max_len} 字符，实际 {len(value)}）")
        return value

    @staticmethod
    def _safe_script(value: str, what: str = "script",
                     max_len: int = 8 * 1024 * 1024) -> str:
        """校验 PowerShell 脚本文本：允许换行/制表，拒绝 NUL 与危险控制字符。

        submit() 之前错误地复用了 _safe_text——后者把 \\n/\\t 当作控制字符拒绝，
        导致任何多行脚本（vm_run 的常规用法、batch 的顺序模式、桥接脚本）都在
        核心层被拦下，只有单行能跑。测试长期只用单行脚本所以没暴露。

        脚本是要写入 .ps1 交给 PowerShell 解释的正文，换行/制表是语法的一部分，
        必须放行；真正危险的是会破坏解析/显示欺骗的字符：
          * NUL(0x00)：会让下游按 C 字符串截断；
          * 除 \\t\\n\\r 外的 C0 控制字符与 DEL(0x7F)：破坏按行解析；
          * 孤立 surrogate 与 Unicode 格式字符（零宽/方向标记等）：写文件会
            UnicodeEncodeError，或造成显示欺骗。
        全角标点在 PowerShell 正文里合法，不误伤（与 _safe_text 口径一致）。
        """
        if not isinstance(value, str):
            raise VMError(f"{what} 必须是字符串，实际 {type(value).__name__}")
        if not value.strip():
            raise VMError(f"{what} 不能为空")
        for ch in value:
            o = ord(ch)
            if o == 0:
                raise VMError(f"{what} 不能包含 NUL 字符（U+0000）")
            if (o < 32 and ch not in "\t\r\n") or o == 127:
                raise VMError(f"{what} 不能包含控制字符（U+{o:04X}）")
            if 0xD800 <= o <= 0xDFFF:
                raise VMError(f"{what} 不能包含孤立 surrogate（U+{o:04X}），"
                              f"请检查脚本来源编码")
        bad = _UNICODE_CTRL_RE.search(value)
        if bad:
            raise VMError(f"{what} 不能包含 Unicode 控制字符"
                          f"（U+{ord(bad.group()):04X}）")
        if len(value) > max_len:
            raise VMError(f"{what} 过长（上限 {max_len} 字符，实际 {len(value)}）")
        return value

    @staticmethod
    def _safe_timeout(value, what: str = "timeout", *,
                      maximum: float = 86400.0) -> float:
        """校验超时：有限正数且有上限。防止 NaN/负数/1e9 让等待预算失效。"""
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise VMError(f"{what} 必须是有限正数：{value!r}")
        if not _is_ascii_number(value):
            raise VMError(f"{what} 必须是有限正数：{value!r}")
        try:
            n = float(value)
        except (TypeError, ValueError, OverflowError):
            raise VMError(f"{what} 必须是有限正数：{value!r}")
        if not math.isfinite(n) or n <= 0:
            raise VMError(f"{what} 必须是有限正数：{value!r}")
        if n > maximum:
            raise VMError(f"{what} 不能超过 {maximum} 秒，实际 {n}")
        return n

    @staticmethod
    def _safe_int(value, what: str, *, minimum: int = 0,
                  maximum: int = 2 ** 31 - 1) -> int:
        """校验整数参数：拒绝 bool/非整数浮点/越界，避免切片反转或超大 PID。"""
        if isinstance(value, bool):
            raise VMError(f"{what} 必须是整数，不能是布尔值")
        if isinstance(value, float) and not value.is_integer():
            raise VMError(f"{what} 必须是整数：{value!r}")
        if not _is_ascii_number(value, integer_only=True):
            raise VMError(f"{what} 必须是整数：{value!r}")
        try:
            n = int(value)
        except (TypeError, ValueError, OverflowError):
            raise VMError(f"{what} 必须是整数：{value!r}")
        if not minimum <= n <= maximum:
            raise VMError(f"{what} 必须在 {minimum}~{maximum}：{n}")
        return n

    @staticmethod
    def _ps_literal(value) -> str:
        """包成 PowerShell 单引号字面量：内部单引号翻倍，避免脚本被截断或注入。"""
        return "'" + str(value).replace("'", "''") + "'"

    def _secrets(self) -> list[str]:
        """收集当前配置里的所有明文凭据，供出口脱敏统一使用（单一真相源）。

        覆盖 guest.user/password、http.token，以及 REST 用户名/密码（若配置里
        直接写了）。只返回长度 >= 3 的值：太短的串替换会把正常输出（如 "a"）
        打得千疮百孔，反而破坏可读性。调用方拿它去 replace。
        """
        out: list[str] = []
        g = self.cfg.get("guest")
        if isinstance(g, dict):
            for k in ("password", "user"):
                v = g.get(k)
                if isinstance(v, str) and len(v) >= 3:
                    out.append(v)
        h = self.cfg.get("http")
        if isinstance(h, dict):
            v = h.get("token")
            if isinstance(v, str) and len(v) >= 3:
                out.append(v)
        r = self.cfg.get("rest")
        if isinstance(r, dict):
            for k in ("username", "password"):
                v = r.get(k)
                if isinstance(v, str) and len(v) >= 3:
                    out.append(v)
        # 环境变量注入的 REST 凭据同样要脱敏
        for k in ("VMREST_USERNAME", "VMREST_PASSWORD"):
            v = os.environ.get(k)
            if isinstance(v, str) and len(v) >= 3:
                out.append(v)
        # REST Basic Auth 用的是 base64(user:password)；错误/调试输出可能回显
        # 这段编码串。加上编码形式，让 _redact 连编码后的凭据一起抹掉。
        import base64
        r_user = (r.get("username") if isinstance(r, dict) else None) \
            or os.environ.get("VMREST_USERNAME") or ""
        r_pass = (r.get("password") if isinstance(r, dict) else None) \
            or os.environ.get("VMREST_PASSWORD") or ""
        if r_user and r_pass:
            try:
                out.append(base64.b64encode(
                    f"{r_user}:{r_pass}".encode()).decode("ascii"))
            except Exception:
                pass
        # 去重且长的排前面：若一个凭据是另一个的子串，先替换长的，避免
        # 短串先把长串的一部分换掉，导致长串残留半截。
        seen = set()
        uniq = []
        for v in sorted(out, key=len, reverse=True):
            if v not in seen:
                seen.add(v)
                uniq.append(v)
        return uniq

    def _redact(self, text):
        """把已知凭据从文本里抹掉（统一脱敏出口）。非字符串先转字符串。

        vmrun 报错会回显 `-gp <密码>`；客户机脚本可能打印 token/用户名；
        doctor/http test 等把外部输出回给 MCP 时都必须经过这里，避免明文
        凭据沿响应链泄露给 AI 客户端与日志。
        """
        if text is None:
            return ""
        s = text if isinstance(text, str) else str(text)
        for secret in self._secrets():
            s = s.replace(secret, "***")
        return s

    @staticmethod
    def _write_bytes_atomic(path: Path, data: bytes) -> None:
        """同目录临时文件 + os.replace 原子发布，失败时清理，绝不留下半截文件。"""
        tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, path)
        except Exception:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    @classmethod
    def _write_text_atomic(cls, path: Path, text: str, encoding: str = "utf-8") -> None:
        """文本版原子写入：编码统一走 bytes 版，两条路径不会各自演化。"""
        cls._write_bytes_atomic(path, text.encode(encoding))

    def guest_path(self, host_path: Path) -> str:
        """把主机共享目录下的路径翻译成客户机路径。"""
        try:
            rel = Path(host_path).resolve().relative_to(self.host_root.resolve())
        except ValueError as e:
            # 直接调 core 传了共享盘之外的路径时，relative_to 会抛裸 ValueError；
            # 调用方只会看到堆栈，看不出"路径越界"这个真实原因。
            raise VMError(f"主机路径不在共享盘内：{host_path}（根目录 {self.host_root}）") from e
        return str(Path(self.share["guest_root"]) / rel)

    # ======================================================================
    # VNC
    # ======================================================================
    def _vnc_cfg(self) -> dict:
        """取并校验 VNC 配置；缺失时给明确提示，而不是 KeyError/AttributeError 刷栈。"""
        v = self.cfg.get("vnc")
        if not isinstance(v, dict) or not v.get("host") or not v.get("port"):
            raise VNCUnavailable("配置缺少 vnc.host / vnc.port；"
                                 "若只用直连或 HTTP 通道可忽略此提示")
        try:
            port = self._safe_port(v["port"], "vnc.port")
        except VMError as e:
            raise VNCUnavailable(f"VNC 配置错误：{e}") from e
        return {"host": str(v["host"]), "port": port,
                "password": v.get("password") or None}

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
        v = self._vnc_cfg()
        addr = f"{v['host']}::{v['port']}"
        try:
            c = api.connect(addr, password=v["password"])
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
        try:
            v = self._vnc_cfg()
        except VNCUnavailable:
            return False  # 没配 VNC 不算故障，status/doctor 照常检查其它通道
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
        text = self._safe_text(text, "text", allow_empty=True, max_len=8192)
        non_ascii = [c for c in text if not c.isascii()]
        if non_ascii:
            raise VMError("type_text 仅支持 ASCII，非 ASCII 字符请用 paste_text："
                          + repr("".join(non_ascii[:5])))
        delay = self.cfg.get("type_delay", 0.012) if delay is None else delay
        delay = self._nonneg(delay, "delay")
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
        text = self._safe_text(text, "text", allow_empty=True, max_len=1024 * 1024)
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
        spec = self._safe_text(spec, "key spec", max_len=128)
        parts = [p.strip().lower() for p in spec.replace("+", "-").split("-") if p.strip()]
        if not parts:
            raise VMError("key 组合键不能为空：" + repr(spec))
        parts = ["super" if p == "win" else p for p in parts]
        combo = parts[0] if len(parts) == 1 else "-".join(parts)
        self._vnc_call(lambda c: c.keyPress(combo))

    def click(self, x: int, y: int, button: int = 1) -> None:
        x = self._safe_int(x, "x", minimum=0, maximum=65535)
        y = self._safe_int(y, "y", minimum=0, maximum=65535)
        button = self._safe_int(button, "button", minimum=1, maximum=3)
        def do(c):
            c.mouseMove(x, y)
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
            if not isinstance(path, (str, os.PathLike)):
                raise VMError(f"screenshot 路径必须是字符串，实际 {type(path).__name__}")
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
        # 手改 config.json 把 guest 写成字符串/数组时，旧实现 .get 会抛 AttributeError；
        # 这里按"凭据不可用"处理，让通道降级而不是把 traceback 抛给 MCP。
        if not isinstance(g, dict):
            return False
        return bool(
            g and g.get("user") and g.get("password")
            and find_vmrun().is_file()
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
            str(find_vmrun()), "-T", "ws", "-gu", g["user"], "-gp", g["password"],
            "runProgramInGuest", self.cfg["vmx"], ps,
            "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc,
        ]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired:
            # 与 _vmrun/_vmrun_raw 对齐：客户机 PowerShell 卡住（等输入、锁屏、
            # 凭据框、脚本死循环）时不能把 TimeoutExpired 抛给 MCP 兜底刷栈。
            # 提示里不带 cmd——其中含 -gp 凭据。
            return -1, f"vmrun 直连超时（{timeout}s）：客户机可能卡在弹窗/脚本中，可用 vm_screenshot 查看"
        except OSError as e:
            return -1, f"vmrun 直连启动失败：{type(e).__name__}: {e}"
        out = (p.stdout or "") + (p.stderr or "")
        # -gp 密码/客户机打印的 token 都可能回显；统一走 _redact 单一真相源
        # （此前只脱敏 guest.user/password，漏了 http.token 与 REST 凭据）。
        out = self._redact(out)
        self.log("直连执行 rc=", p.returncode, out[:120])
        return p.returncode, out

    def direct_trigger(self, timeout: float = 60) -> bool:
        """
        用直连通道触发一次 r.ps1 扫描（复用共享盘取结果）。
        注意：vmrun 的独立 session 不继承交互用户的 Z: 映射，必须用 UNC 路径访问共享目录。
        """
        self.ensure_layout()
        root = self.share.get("guest_root_unc") or self.share["guest_root"]
        runner = root + "\\r.ps1"
        # command 是一段 PowerShell 代码（外层 _vmrun_direct 会用 -EncodedCommand 执行）。
        # & 调用 UNC 路径的 r.ps1；外层已带 -ExecutionPolicy Bypass。
        # root 来自可配置的 UNC 路径，必须走 _ps_literal 转义：手写 '{runner}'
        # 遇到路径里的单引号会提前闭合字符串导致语法破损/注入。
        cmd = f"& {self._ps_literal(runner)}"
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
        try:
            limit = _strict_number(limit, "agent_heartbeat_seconds")
            # NaN 会让 age<=NaN 恒 False（新鲜心跳被误报死亡）；inf 会让任意陈旧
            # 心跳恒"存活"。二者都不是可用阈值，回退默认值。
            if not math.isfinite(limit) or limit <= 0:
                limit = 10.0
        except (TypeError, ValueError, OverflowError):
            limit = 10.0
        return age <= limit

    def submit(self, script: str, name: str | None = None) -> str:
        """把一段 PowerShell 代码作为任务投递到共享盘。"""
        self.ensure_layout()
        script = self._safe_script(script, "script", max_len=8 * 1024 * 1024)
        # name 可穿越目录（内部 batch / 直接调用可传），先校验成简单文件名
        job = self._safe_child_name(name, "job name") if name else self._new_job_name()
        # 同名 job 若仍在 in/ 排队或 run/ 执行，重新投递会删掉它的旧结果并覆盖脚本：
        # 正在运行的 r.ps1 之后仍会写回同名 .txt/.done，极易读到串任务的输出。
        # 正常自动生成不会撞名；显式指定 name 时必须拒绝这种复用。
        if ((self.in_dir / (job + ".ps1")).is_file()
                or (self.run_dir / (job + ".ps1")).is_file()):
            raise VMError(f"任务 {job} 仍在队列或执行中，不能复用同名 job；"
                          f"请换一个名字，或等结果落盘后再投递")
        # 清掉可能存在的同名旧结果，避免读到上一次的输出
        for ext in (".txt", ".done"):
            p = self.out_dir / (job + ext)
            if p.exists():
                try:
                    p.unlink()
                except OSError as e:
                    # 不能静默放过：旧 .done 还在的话，wait() 会立刻读到上一次的
                    # 退出码和输出，把新任务误判成已完成。宁可拒绝投递并说清原因。
                    raise VMError(f"无法清理旧任务结果 {p}：{e}；"
                                  f"请检查文件占用/权限，或换一个 job 名") from e
        target = self.in_dir / (job + ".ps1")
        # agent.ps1 每 2 秒扫描 in/*.ps1 并立刻 Move-Item 执行。直接写目标文件
        # 会让代理在大脚本尚未写完时把它拾走，执行到半截就报语法错误。
        # 先写同目录的 .tmp（r.ps1 只认 .ps1），再 os.replace 原子发布。
        self._write_text_atomic(target, script, encoding="utf-8-sig")
        self.log("投递任务:", job)
        return job

    def _read_result(self, job: str):
        done = self.out_dir / (job + ".done")
        log = self.out_dir / (job + ".txt")
        if not done.is_file():
            return None
        try:
            raw = done.read_text(encoding="utf-8-sig", errors="replace").strip()
            # isdigit() 对全角/阿拉伯数字也返回 True，int('１２')==12 会把
            # 污染退出码静默转成合法值；用 ASCII-only 正则与全局口径一致。
            code = int(raw) if re.fullmatch(r"-?[0-9]+", raw) and len(raw) <= 20 else 0
        except OSError:
            # .done 可能正在被 r.ps1 写入/替换，读失败就当还没完成，
            # 让 wait 继续轮询，而不是把 OSError 抛给 MCP 刷栈。
            return None
        text = ""
        if log.is_file():
            try:
                text = log.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                text = ""  # 日志暂时读不到不影响退出码的返回
        return code, text

    def wait(self, job: str, timeout: float) -> tuple[int, str] | None:
        timeout = self._safe_timeout(timeout, "timeout")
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
        if h is None:
            return None
        # 配置写错类型时给明确错误，不要等到 urlopen/add_header 再抛底层异常。
        if not isinstance(h, dict):
            raise VMError(f"http 配置错误：必须是对象，实际 {type(h).__name__}")
        if not h.get("host"):
            return None
        if not isinstance(h["host"], str) or not h["host"].strip():
            raise VMError(f"http 配置错误：host 必须是非空字符串，实际 {h['host']!r}")
        # host/token 都会拼进客户机计划任务的 -Argument 字符串；引号、空白或
        # 控制字符会把参数切碎，服务起来后永远鉴权失败或绑错地址。
        if any(c in h["host"] for c in ('"', "'", '\r', '\n', '\x00')) \
                or any(ch.isspace() for ch in h["host"]):
            raise VMError(f"http 配置错误：host 不能含引号、空白或控制字符：{h['host']!r}")
        token = h.get("token", "vmmcp-secret")
        if not isinstance(token, str) or not token:
            raise VMError(f"http 配置错误：token 必须是非空字符串，实际 {token!r}")
        if any(c in token for c in ('"', "'", '\r', '\n', '\x00')) \
                or any(ch.isspace() for ch in token):
            raise VMError("http 配置错误：token 不能含引号、空白或控制字符"
                          "（会破坏客户机计划任务参数）")
        # 用户手改 config.json 时填错类型是常见事；直接 int()/float() 会抛
        # ValueError，被 call_tool 当成意外异常回一堆栈。统一转成 VMError。
        try:
            # 严格解析：bool/全角/小数端口此前会被裸 int()/float() 接受
            # （int(True)=1、int('８０８０')=8080、int(80.9)=80），
            # 与 _safe_port/MCP 层的 ASCII-only + 拒绝 bool 口径不一致。
            port = _strict_number(h.get("port", 8080), "port", integer=True)
            # 手改配置时写进超大整数（10**400）会让 float() 抛 OverflowError；
            # 与 TypeError/ValueError 一样收敛成可读的配置错误，别让 doctor 刷栈。
            timeout = _strict_number(h.get("timeout", 20), "timeout")
        except (TypeError, ValueError, OverflowError):
            raise VMError("http 配置错误：port 和 timeout 必须是数字")
        if not 1 <= port <= 65535:
            raise VMError(f"http 配置错误：port 必须在 1~65535，实际 {port}")
        if not math.isfinite(timeout):
            raise VMError(f"http 配置错误：timeout 必须是有限数值，实际 {timeout!r}")
        if timeout <= 0:
            raise VMError(f"http 配置错误：timeout 必须大于 0，实际 {timeout}")
        # 客户机服务里的脚本执行上限要略短于主机等待窗口：超时后服务还能把
        # "已终止"的正文回给主机，而不是让主机先 socket timeout、客户端空等。
        # 下限是 1 而不是 5：http.timeout=4 时旧公式给出 5，客户机反而比主机
        # 晚 1 秒才强杀，主机先 socket timeout，拿不到 124 退出码和错误正文。
        exec_timeout = max(1, int(timeout) - 3)
        path = h.get("path") or "/vmmcp/"
        if not isinstance(path, str):
            raise VMError(f"http 配置错误：path 必须是字符串，实际 {path!r}")
        if any(ord(c) < 32 or ord(c) == 127 for c in path):
            raise VMError("http 配置错误：path 不能含控制字符")
        # path 会拼进 http://host:port{path}。'?'(query)/'#'(fragment)/空格/
        # 反斜杠/引号会改变 URL 语义或直接让 urlopen 抛底层错误，且探活失败
        # 信息很难定位（表现为"服务未启动"而不是"配置写错"）。在入口就拒绝。
        if any(c in path for c in ('?', '#', '\\', '"', "'", ' ', '\t')):
            raise VMError(f"http 配置错误：path 不能含 ? # 反斜杠 引号或空白：{path!r}")
        # 用户手改配置时容易漏掉前导斜杠；原样拼接会得到
        # http://host:8080vmmcp/ 这种无效 URL，且探活失败信息很难定位。
        if not path.startswith("/"):
            path = "/" + path
        return {
            "host": h["host"],
            "port": port,
            "path": path,
            "token": token,
            "timeout": timeout,
            "exec_timeout": exec_timeout,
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

    @staticmethod
    def _read_http_body(stream, limit: int | None = None) -> str:
        """分块读取 HTTP 响应并限制总字节数，超出部分用可读标记替代。"""
        limit = MAX_HTTP_RESPONSE if limit is None else limit
        buf = bytearray()
        while len(buf) < limit + 1:
            chunk = stream.read(min(65536, limit + 1 - len(buf)))
            if not chunk:
                break
            buf.extend(chunk)
        truncated = len(buf) > limit
        if truncated:
            del buf[limit:]
        text = bytes(buf).decode("utf-8", errors="replace")
        if truncated:
            text += f"\n...（HTTP 响应超过 {limit} 字节，已截断；可用 vm_put/vm_file 取回完整文件）..."
        return text

    def http_exec(self, script: str, timeout: float | None = None) -> tuple[int, str]:
        """通过 HTTP 通道执行脚本，返回 (exit_code, output)。"""
        h = self.http_config(self.cfg)
        if not h:
            raise VMError("未配置 http 通道")
        script = self._safe_text(script, "script", allow_empty=True, max_len=1024 * 1024)
        import urllib.request
        url = f"http://{h['host']}:{h['port']}{h['path']}"
        data = script.encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("X-VMMCP-Token", h["token"])
        req.add_header("Content-Type", "text/plain; charset=utf-8")
        if timeout is None:
            to = h["timeout"]
        else:
            # 直接调用 VM 类时可能传字符串/NaN/负数/超大整数；统一走 _safe_timeout，
            # 它会把 10**400 这类 int→float 溢出也收敛成 VMError（旧的
            # float(timeout) 会抛 OverflowError 泄漏到 MCP 刷栈），并加上 24h 上限。
            to = self._safe_timeout(timeout, "http timeout")
        with urllib.request.urlopen(req, timeout=to) as r:
            body = self._read_http_body(r)
        # 首行 VMMCP_EXIT=N，其余为输出
        first, _, rest = body.partition("\n")
        if first.startswith("VMMCP_EXIT="):
            try:
                raw_code = first.split("=", 1)[1].strip()
                # 客户机脚本异常可能回超长串；限制长度避免 int() 触发
                # Python 3.11+ 的 4300 位限制把解析变成异常。
                # ASCII-only：int('１２')==12 会静默接受全角污染值，统一拒绝。
                code = int(raw_code) if re.fullmatch(r"-?[0-9]+", raw_code) \
                    and len(raw_code) <= 20 else 1
            except ValueError:
                code = 1
            # 客户机脚本可能回显 X-VMMCP-Token 请求头（调试时常见）或打印凭据；
            # 这些都是本工具注入/管理的明文凭据，出口统一脱敏。
            return code, self._redact(rest)
        return 0, self._redact(body)

    def http_install(self) -> dict:
        """在客户机部署 HTTP 常驻服务（发布脚本 + direct 执行安装）。"""
        self.ensure_layout()
        if not self.direct_available():
            return {"ok": False, "error": "部署需要 direct 通道（guest 凭据）先可用"}
        h = self.http_config(self.cfg)
        if not h:
            return {"ok": False, "error": "未配置 http 通道"}
        # 写 config 到共享盘供安装脚本读取
        # guest_root_unc 可由用户配置；安装脚本原先硬编码默认共享路径，
        # 自定义共享目录时 @trigger@ 找不到 r.ps1。随配置一并下发实际路径。
        root = (self.share.get("guest_root_unc") or self.share["guest_root"]).rstrip("\\")
        cfg = {
            "port": h["port"], "token": h["token"], "bind_ip": h["host"],
            "runner_path": root + "\\r.ps1",
            # 旧版安装脚本/测试 stub 可能没有此字段，回退到安全上限
            "exec_timeout": h.get("exec_timeout", 30),
        }
        cfg_path = self.host_root / "http_config.json"
        # 客户机安装脚本会读这个文件；原子发布避免它读到写了一半的 token。
        self._write_text_atomic(cfg_path, json.dumps(cfg, ensure_ascii=False))
        # vmrun 独立 session 不继承交互用户的 Z: 映射，必须用 UNC 路径（复用上面归一化的 root）
        runner = root + "\\http_install.ps1"
        # direct 执行安装脚本（WMI 造独立进程 + 注册计划任务）
        # root 来自可配置 UNC 路径，走 _ps_literal 转义避免单引号提前闭合
        rc, out = self._vmrun_direct(f"& {self._ps_literal(runner)}", timeout=90)
        # cfg 里的 token 是明文凭据：安装脚本需要它，但绝不能回给 MCP/AI 客户端。
        public_cfg = {k: v for k, v in cfg.items() if k != "token"}
        # 安装脚本/计划任务可能把 -Token 参数回显到 stdout；token 是明文凭据，
        # 必须在回给 MCP/日志前替换掉，避免沿输出链泄露。
        safe_out = out.strip()
        if h.get("token"):
            safe_out = safe_out.replace(h["token"], "***")
        return {"ok": rc == 0, "rc": rc, "output": safe_out,
                "config": public_cfg, "token_set": True,
                "hint": "部署后可调 vm_http(action='test') 验证（CLI: vmctl http test）"}

    def http_stop(self) -> dict:
        """停止客户机 HTTP 服务（删计划任务 + 结束监听进程）。"""
        if not self.direct_available():
            return {"ok": False, "error": "需要 direct 通道"}
        rc, out = self._vmrun_direct(
            "Unregister-ScheduledTask -TaskName 'VMMCP-HttpBridge' -Confirm:$false -EA SilentlyContinue; 'STOPPED'",
            timeout=30)
        h = self.http_config(self.cfg)
        safe_out = out.strip()
        if h and h.get("token"):
            safe_out = safe_out.replace(h["token"], "***")
        return {"ok": rc == 0, "output": safe_out}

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
        # 显式传 NaN/Infinity 会让 deadline 变成 nan、-inf 等无法比较的值；
        # 统一按非负有限数校验，避免"总预算"形同虚设或轮询卡住。
        timeout = self._nonneg(timeout, "timeout") if timeout is not None else None
        timeout = timeout or self.cfg.get("default_timeout", 120)
        timeout = self._nonneg(timeout, "timeout")
        retries = retries if retries is not None else self.cfg.get("launch_retries", 3)
        # retries 决定 VNC 触发次数，无上限时 retries=10**9 会让 run() 里
        # `range(1, retries+1)` 变成事实上的死循环（每轮还有 sleep）。
        retries = self._nonneg(retries, "retries", integer=True, maximum=10000)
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
        # run() 各通道失败的 trace 里嵌入了异常文本（如 f"直连异常：{e}"），
        # 而 vmrun 异常可能含 -gp 密码、http 异常可能含 token。所有 run/exec
        # 结果都经过这里，统一在出口脱敏，避免凭据沿 trace 泄露。
        return {
            "ok": code == 0,
            "exit_code": code,
            "output": self._redact(out),
            "job": job,
            "mode": mode,
            "elapsed": round(time.time() - t0, 2),
        }

    def exec(self, command: str, **kw) -> dict:
        """执行一条命令（自动包成 PowerShell 脚本）。"""
        command = self._safe_text(command, "command", allow_empty=True, max_len=8 * 1024 * 1024)
        script = "$ErrorActionPreference = 'Continue'\n" + command + "\n"
        return self.run(script, **kw)

    # ======================================================================
    # 常驻代理
    # ======================================================================
    def agent_install(self, timeout: float = 30) -> dict:
        """启动常驻代理并等待心跳出现。"""
        timeout = self._safe_timeout(timeout, "timeout")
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
        self._write_text_atomic(stop, "stop", encoding="utf-8")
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
        # 路径来自配置，可能含单引号；统一用字面量转义，避免拼出的 PowerShell 被截断。
        q_key, q_name, q_value = self._ps_literal(key), self._ps_literal(name), self._ps_literal(value)
        if enable:
            script = (
                "$ErrorActionPreference='Stop'\n"
                f"New-ItemProperty -Path {q_key} -Name {q_name} -Value {q_value} "
                "-PropertyType String -Force | Out-Null\n"
                f"'ENABLED: ' + (Get-ItemPropertyValue -Path {q_key} -Name {q_name})\n"
            )
        else:
            script = (
                "$ErrorActionPreference='Continue'\n"
                f"Remove-ItemProperty -Path {q_key} -Name {q_name} -ErrorAction SilentlyContinue\n"
                f"if (Get-ItemProperty -Path {q_key} -Name {q_name} -ErrorAction SilentlyContinue) "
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
        fix_agent = _as_bool(fix_agent, False)
        checks = []

        def add(name, ok, detail, fix=None):
            checks.append({"name": name, "ok": bool(ok), "detail": detail, "fix": fix})

        vmx = self.cfg["vmx"]
        add("配置文件", Path(vmx).is_file(), vmx,
            None if Path(vmx).is_file() else "检查 config.json 里的 vmx 路径")
        vmrun = find_vmrun()
        add("vmrun 程序", vmrun.is_file(), str(vmrun),
            None if vmrun.is_file() else "安装 VMware Workstation、设置 VMRUN_PATH 或把 vmrun.exe 加入 PATH")

        try:
            power = self.power("status").get("state")
            add("虚拟机电源", power == "running", power,
                None if power == "running" else "vm_power(action='start')（CLI: vmctl power start）")
        except Exception as e:
            add("虚拟机电源", False, f"ERR {e}", "检查 VMware 是否运行、vmx 路径是否正确")

        vnc_ok = self.vnc_alive()
        try:
            v = self._vnc_cfg()
            vnc_desc = f"{v['host']}:{v['port']}"
        except VNCUnavailable as e:
            vnc_desc = f"未配置（{e}）"
        add("VNC 端口", vnc_ok, vnc_desc,
            None if vnc_ok else "确认虚拟机 VNC 已开启、端口/密码与 config.json 一致；"
                                "若只走直连/HTTP 可忽略")

        try:
            self.ensure_layout()
            share_ok = self.host_root.is_dir()
        except Exception:
            share_ok = False
        add("共享盘目录", share_ok, str(self.host_root),
            None if share_ok else "确认主机共享目录存在且可写")

        direct_ok = self.direct_available()
        raw_guest = self.cfg.get("guest")
        # 配置写错类型（如 guest="user:pass"）时 direct_available 已按不可用降级，
        # 这里不能再对字符串调用 .get，否则体检直接刷 AttributeError。
        g = raw_guest if isinstance(raw_guest, dict) else {}
        vmx_path = self.cfg.get("vmx") or ""
        if direct_ok:
            # 不回显 guest.user：用户名是敏感信息，且与其他泄露点保持一致
            # （_redact 也会抹掉它），体检里只需说明凭据已配置即可。
            d_detail, d_fix = "可用（凭据已配置）", None
        elif not (g.get("user") and g.get("password")):
            d_detail, d_fix = "未配置 guest 凭据", "在 config.json 填 guest.user/password 启用最快通道"
        elif not vmrun.is_file():
            d_detail, d_fix = "vmrun 不存在", "安装 VMware Workstation、设置 VMRUN_PATH 或加入 PATH"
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
            # 去掉 r.ps1 的 ===job/===exit 标记行，只留正文。
            # 客户机输出可能含凭据（如脚本打印了 token），回给 MCP 前统一脱敏。
            body = self._redact(self._strip_markers(r["output"]).strip())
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
        timeout = self._safe_timeout(timeout, "timeout")
        exe = find_vmrun()
        if not exe.is_file():
            raise VMError(f"找不到 vmrun：{exe}（可设置 VMRUN_PATH 或加入 PATH）")
        cmd = [str(exe), "-T", "ws", *args]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired:
            # 与 _vmrun_raw 一致：vmrun 卡死时给出可读错误，而不是把
            # TimeoutExpired 抛到 MCP 兜底变一屏 traceback。
            return -1, f"vmrun 超时（{timeout}s）：{' '.join(map(str, args))}"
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
        action = self._safe_action(action, "action")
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
            if rc != 0:
                # vmrun list 失败时不能报"stopped"：那会让 doctor/status 说虚拟机
                # 没开机，而真实原因可能是 VMware 没运行或 vmx 路径失效。
                # 查询结果也不缓存，下次调用仍会重新探测。
                self._power_cache = None
                result = {"ok": False, "state": "unknown", "running": [],
                          "raw": out.strip(),
                          "error": f"无法查询虚拟机电源状态（vmrun 返回 {rc}）："
                                   f"{out.strip() or '无输出'}"}
                return result
            result = {
                "ok": True,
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
            try:
                st["heartbeat_age"] = round(time.time() - hb.stat().st_mtime, 1)
            except OSError:
                pass  # 心跳文件被代理并发删除，不影响整体状态
        return st

    # ======================================================================
    # 文件互传（走共享盘，客户机路径用 guest_root）
    # ======================================================================
    def put(self, local_path: str, name: str | None = None) -> dict:
        self.ensure_layout()
        local_path = self._safe_text(local_path, "local_path", max_len=4096)
        src = Path(local_path)
        if not src.is_file():
            raise VMError(f"文件不存在：{src}")
        dst = self.in_dir / self._safe_child_name(name or src.name, "name")
        shutil.copy2(src, dst)
        return {"ok": True, "host": str(dst), "guest": self.guest_path(dst)}

    def get(self, guest_path: str, out_path: str | None = None) -> dict:
        """从客户机取文件：需要先在客户机里把它复制到共享目录，再调用本方法。"""
        guest_path = self._safe_text(guest_path, "guest_path", max_len=4096)
        p = Path(guest_path)
        if not p.is_file():
            raise VMError(f"文件不存在：{p}（注意：这里要给主机侧共享目录里的路径）")
        if out_path is not None and not isinstance(out_path, (str, os.PathLike)):
            raise VMError(f"out_path 必须是字符串，实际 {type(out_path).__name__}")
        dst = Path(out_path) if out_path else HERE / "recv" / p.name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, dst)
        return {"ok": True, "saved": str(dst)}

    # ======================================================================
    # 历史回看 / 残留清理（长期调试用）
    # ======================================================================
    def history(self, limit: int = 10) -> dict:
        """列出最近完成的任务。按 .done 的修改时间倒序，不读大段输出。"""
        limit = self._safe_int(limit, "limit", minimum=0, maximum=10000)
        self.ensure_layout()
        rows = []
        for done in self.out_dir.glob("*.done"):
            try:
                stat = done.stat()
                code = (done.read_text(encoding="utf-8-sig", errors="replace").strip() or "0")
                log = self.out_dir / (done.stem + ".txt")
                out = ""
                if log.is_file():
                    # 只取正文前两行做摘要。日志可能几十万字符，流式读取前几行即可，
                    # 不要再 read_text() 把全文载入内存（批量回看时会累积占用）。
                    lines = []
                    try:
                        with log.open("r", encoding="utf-8-sig", errors="replace") as fh:
                            for ln in fh:
                                s = ln.strip()
                                if s and not s.startswith("=== job:") and not s.startswith("=== exit:"):
                                    lines.append(s)
                                    if len(lines) >= 2:
                                        break
                    except OSError:
                        pass
                    out = " / ".join(lines)[:120]
                rows.append({
                    "job": done.stem,
                    "time": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                    # isdigit() 对全角/阿拉伯数字也返回 True，int('１２')==12
                    # 会把污染值静默转成正常退出码；只接受 ASCII 十进制。
                    "exit_code": int(code) if re.fullmatch(r"-?[0-9]+", code) and len(code) <= 20 else code,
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
        # head/tail 走负切片会得到"除末尾 N 个外的全部"，与"取前/后 N 个字符"相反。
        # head/tail 是字符数切片，超过输出本身长度没有意义；设一个宽松上限
        # 防止 10**400 这类值传到切片逻辑（total_chars 计算仍正确，但意图可疑）。
        head = self._nonneg(head, "head", integer=True, maximum=2 ** 31 - 1)
        tail = self._nonneg(tail, "tail", integer=True, maximum=2 ** 31 - 1)
        # job 名来自用户输入：'../secret' 会 glob 到 out/ 之外的文件，再拼回 out/
        # 读不到内容却返回一个假 job，极易误导排查。先收敛成简单前缀。
        job = self._safe_child_name(job, "job")
        # 直接拼 * 会被当成通配符（如 j2026* 命中一堆任务），先转义
        def _mtime(p):
            try:
                return p.stat().st_mtime
            except OSError:
                return 0.0  # 并发清理删掉了文件，排到最后

        matches = [p for p in self.out_dir.glob(_glob.escape(job) + "*") if p.is_file()]
        matches.sort(key=_mtime, reverse=True)
        # 精确 job 名优先于前缀：result('j1') 不能因为 j10 更新就错读 j10 的输出。
        exact = [p for p in matches if p.stem == job]
        pool = exact or matches
        # .done 和 .txt 必须按【同一个 stem】配对取（坑 16），并且优先选已完成的任务：
        # 新提交的 jB.txt 可能比已完成的 jA.done 更新，但它还没跑完。旧实现取最新
        # .txt 的 stem，会把"正在跑"的半成品当成 jA 的结果，且没有退出码。
        done = next((p for p in pool if p.suffix == ".done"), None)
        log = next((p for p in pool if p.suffix == ".txt"), None)
        stem = (done or log).stem if (done or log) else None
        if stem is None:
            raise VMError(f"找不到任务结果：{job}（可调 vm_history 查看有哪些）")
        done = self.out_dir / (stem + ".done")
        log = self.out_dir / (stem + ".txt")
        code = None
        if done.is_file():
            try:
                raw = done.read_text(encoding="utf-8-sig", errors="replace").strip()
                # ASCII-only：避免 int('１２') 把污染值静默转成退出码（isdigit 也认全角）。
                code = int(raw) if re.fullmatch(r"-?[0-9]+", raw) and len(raw) <= 20 else raw
            except OSError:
                code = None
        try:
            out = log.read_text(encoding="utf-8-sig", errors="replace") if log.is_file() else ""
        except OSError:
            out = ""
        total = len(out)
        truncated = False
        if head or tail:
            # head/tail 都是字符数。两者之和 >= 全文长度时会重叠（如 head=8/tail=8
            # 但 total=10），旧实现把中间段重复输出，还因为拼接后比原文长而误报
            # truncated=False。此时直接返回全文即可。
            if head + tail >= total:
                pass  # out 保持全文，truncated 保持 False
            elif head > 0 and tail > 0:
                out = out[:head] + "\n...（中间省略）...\n" + out[-tail:]
                truncated = True
            elif head > 0:
                out = out[:head]
                truncated = True
            else:  # tail > 0
                out = out[-tail:]
                truncated = True
        return {"ok": code == 0, "job": stem, "exit_code": code, "output": out,
                "total_chars": total, "truncated": truncated,
                "complete": done.is_file()}

    def clean(self, hours: float = 24, dry_run: bool = False,
              keep: int = 20) -> dict:
        """
        清理过期的任务残留。只动 out/ 里已完成的 .done/.txt，
        且同时满足：超过 hours 小时 且 不属于最近 keep 个任务。
        绝不碰 in/（可能正在排队）和 run/（可能正在执行）。
        """
        self.ensure_layout()
        # hours=0 是合法语义（清理所有过期项，包括刚刚完成的），所以走 _nonneg
        # 再单独加上限，而不是要求 > 0 的 _safe_timeout。
        hours = self._nonneg(hours, "hours")
        if hours > 24 * 365 * 100:
            raise VMError(f"hours 不能超过 {24 * 365 * 100} 小时，实际 {hours}")
        keep = self._safe_int(keep, "keep", minimum=0, maximum=100000)
        dry_run = _as_bool(dry_run, False)
        cutoff = time.time() - hours * 3600
        # 最近 keep 个 job 要保留（按 .done 时间倒序）
        recent = set()
        def _stat_mtime(p):
            try:
                return p.stat().st_mtime
            except OSError:
                return 0.0

        dones = sorted((p for p in self.out_dir.glob("*.done") if p.is_file()),
                       key=_stat_mtime, reverse=True)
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
        # 孤儿 .txt（没有 .done 的），超过保留期也清掉。
        # 但正在执行的任务会先写 .txt、跑完才写 .done，且脚本已被搬到 run/；
        # 若把 run/<job>.ps1 存在的文件删掉，r.ps1 后面追加输出会失败。
        for log in self.out_dir.glob("*.txt"):
            if (self.out_dir / (log.stem + ".done")).is_file():
                continue
            if (self.run_dir / (log.stem + ".ps1")).is_file():
                continue
            if log.stat().st_mtime < cutoff:
                targets.append(log)

        seen, unique = set(), []
        for p in targets:
            if p not in seen:
                seen.add(p)
                unique.append(p)

        failed = []
        if not dry_run:
            for p in unique:
                try:
                    p.unlink()
                except Exception as e:
                    # 旧实现只写日志仍返回 ok=true，AI 会以为清理完成，实际
                    # 文件被占用/无权限而残留。把失败显式回给调用方。
                    failed.append({"file": p.name, "error": str(e)})
                    self.log("清理失败:", p.name, e)
        return {
            "ok": not failed,
            "dry_run": dry_run,
            "removed": len(unique) - len(failed),
            "failed": failed,
            "files": [p.name for p in unique][:50],
            "kept_recent": len(recent),
            "hint": f"保留最近 {keep} 个任务 + {hours} 小时内的结果；in/ 与 run/ 未触碰",
        }

    # ======================================================================
    # 扩展接口基础：vmrun 原生调用 / 破坏性操作确认闸门
    # ======================================================================
    def _vmrun_raw(self, *args, guest: bool = False, timeout: float = 120) -> dict:
        timeout = self._safe_timeout(timeout, "timeout")
        """
        直接调用 vmrun 子命令，返回 {ok, rc, out}。
        guest=True 时自动注入 -gu/-gp 凭据（用于 fileExistsInGuest 等 GUEST OS 命令）。
        """
        exe = find_vmrun()
        if not exe.is_file():
            raise VMError(f"找不到 vmrun：{exe}（可设置 VMRUN_PATH 或加入 PATH）")
        cmd = [str(exe), "-T", "ws"]
        if guest:
            raw_g = self.cfg.get("guest")
            g = raw_g if isinstance(raw_g, dict) else {}
            if not (g.get("user") and g.get("password")):
                raise VMError("此操作需要 guest 凭据，请在 config.json 填 guest.user/password")
            cmd += ["-gu", g["user"], "-gp", g["password"]]
        cmd += [str(a) for a in args]
        # 日志同样可能落到终端/文件：对 guest 密码做脱敏，避免参数里
        # 显式带了凭据时被 verbose 记录。
        log_args = " ".join(str(a) for a in args)
        raw_g = self.cfg.get("guest")
        if isinstance(raw_g, dict) and isinstance(raw_g.get("password"), str) \
                and raw_g["password"]:
            log_args = log_args.replace(raw_g["password"], "***")
        self.log("vmrun:", log_args)
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired:
            return {"ok": False, "rc": -1,
                    "out": self._redact(f"vmrun 超时（{timeout}s）: {' '.join(map(str, args))}")}
        out = ((p.stdout or "") + (p.stderr or "")).strip()
        rc = p.returncode
        if rc > 2 ** 31:  # Windows 上 vmrun 把 -1 报成无符号 4294967295，转回有符号
            rc -= 2 ** 32
        # vmrun 的报错常把 `-gp <密码>` 原样回显（如认证失败）；这个 out 会作为
        # raw 被 guest_file/process/variable/portforward/device 等一大批工具回给
        # MCP。统一在出口脱敏，避免明文密码沿响应链泄露。
        return {"ok": p.returncode == 0, "rc": rc, "out": self._redact(out)}

    def _require_confirm(self, would_do: str, confirm: bool) -> dict | None:
        """
        破坏性操作的确认闸门：未确认时返回预览 dict，调用方应直接返回它；
        确认后返回 None 表示放行。保护用户环境不被误操作毁掉。

        直接调用 VM 类时 confirm 常以字符串传入：bool("false") 是 True，
        旧实现会把"false"当成确认，悄悄执行删除/回滚。这里统一用 _as_bool 解析。

        would_do 可能内嵌用户提供的文本（变量名、快照名、写变量的值、路径等）。
        若这段文本恰好等于配置中的凭据（例如把 guest 密码写进 VM 变量），预览
        会沿 MCP 响应明文回显。这里在出口统一 _redact，与结果出口同一真相源。
        """
        if _as_bool(confirm, False):
            return None
        # 非字符串（误传）先安全转字符串，再脱敏，避免 format 抛栈。
        raw = would_do if isinstance(would_do, str) else str(would_do)
        safe = self._redact(raw)
        return {
            "ok": False, "preview": True,
            "message": f"[预览] 将要执行破坏性操作：{safe}\n确认请传 confirm=true。",
            "would_do": safe,
        }

    # ======================================================================
    # 快照管理（vmrun 原生）
    # ======================================================================
    def snapshot_list(self) -> dict:
        r = self._vmrun_raw("listSnapshots", self.cfg["vmx"], "showTree")
        return {"ok": r["ok"], "raw": r["out"]}

    def snapshot_create(self, name: str) -> dict:
        name = self._safe_vmrun_arg(name, "快照名")
        r = self._vmrun_raw("snapshot", self.cfg["vmx"], name)
        return {"ok": r["ok"], "name": name, "raw": r["out"],
                "message": "快照已创建" if r["ok"] else f"创建失败：{r['out']}"}

    def snapshot_revert(self, name: str, confirm: bool = False) -> dict:
        name = self._safe_vmrun_arg(name, "快照名")
        gate = self._require_confirm(f"回滚虚拟机到快照「{name}」（当前未保存状态将丢失）", confirm)
        if gate:
            return gate
        r = self._vmrun_raw("revertToSnapshot", self.cfg["vmx"], name, timeout=180)
        return {"ok": r["ok"], "name": name, "raw": r["out"],
                "message": "已回滚到快照" if r["ok"] else f"回滚失败：{r['out']}"}

    def snapshot_delete(self, name: str, confirm: bool = False,
                        and_children: bool = False) -> dict:
        name = self._safe_vmrun_arg(name, "快照名")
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
        action = "unpause" if _as_bool(resume, False) else "pause"
        r = self._vmrun_raw(action, self.cfg["vmx"])
        return {"ok": r["ok"], "action": action, "raw": r["out"]}

    # ======================================================================
    # 客户机文件 / 目录（vmrun 原生，走 guest 凭据，不经共享盘）
    # ======================================================================
    def _guest_exists(self, command: str, path: str) -> dict:
        """统一处理 vmrun 的 exists 类查询：把「不存在」和「查询失败」分开。"""
        r = self._vmrun_raw(command, self.cfg["vmx"], path, guest=True)
        rc = r["rc"]
        # vmrun: 存在 rc=0；不存在 rc=127；其他 rc（凭据错/VM 未运行/超时）
        # 旧实现一律当成"不存在"，AI 会据此做出错误判断甚至删文件。
        if rc == 0:
            return {"ok": True, "exists": True, "path": path, "rc": rc}
        if rc == 127:
            return {"ok": True, "exists": False, "path": path, "rc": rc}
        return {"ok": False, "exists": None, "path": path, "rc": rc,
                "raw": r["out"],
                "error": f"无法确认「{path}」是否存在：vmrun 返回 {rc}"
                         f"（{r['out'].strip() or '无输出'}）"}

    def guest_file_exists(self, path: str) -> dict:
        return self._guest_exists("fileExistsInGuest",
                                  self._safe_text(path, "path", max_len=4096))

    def guest_dir_exists(self, path: str) -> dict:
        return self._guest_exists("directoryExistsInGuest",
                                  self._safe_text(path, "path", max_len=4096))

    def guest_list_dir(self, path: str) -> dict:
        path = self._safe_text(path, "path", max_len=4096)
        r = self._vmrun_raw("listDirectoryInGuest", self.cfg["vmx"], path, guest=True)
        lines = [ln for ln in r["out"].splitlines() if ln.strip()]
        if lines and lines[0].lower().startswith("directory list:"):
            lines = lines[1:]
        return {"ok": r["ok"], "path": path, "entries": lines, "count": len(lines)}

    def guest_copy_to(self, local_path: str, guest_path: str, confirm: bool = False) -> dict:
        """主机 → 客户机（会覆盖同名文件，默认只返回预览，需 confirm=True 才执行）。"""
        local_path = self._safe_text(local_path, "local_path", max_len=4096)
        guest_path = self._safe_text(guest_path, "guest_path", max_len=4096)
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
        guest_path = self._safe_text(guest_path, "guest_path", max_len=4096)
        local_path = self._safe_text(local_path, "local_path", max_len=4096)
        gate = self._require_confirm(f"复制客户机 {guest_path} → 主机 {local_path}（可能覆盖）", confirm)
        if gate:
            return gate
        dst = Path(local_path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        r = self._vmrun_raw("copyFileFromGuestToHost", self.cfg["vmx"],
                            guest_path, str(dst), guest=True, timeout=180)
        size = None
        if dst.is_file():
            try:
                size = dst.stat().st_size
            except OSError:
                size = None
        return {"ok": r["ok"], "guest": guest_path, "local": str(dst), "raw": r["out"],
                "size": size}

    def guest_file_delete(self, path: str, confirm: bool = False) -> dict:
        path = self._safe_text(path, "path", max_len=4096)
        gate = self._require_confirm(f"删除客户机文件 {path}", confirm)
        if gate:
            return gate
        r = self._vmrun_raw("deleteFileInGuest", self.cfg["vmx"], path, guest=True)
        return {"ok": r["ok"], "path": path, "raw": r["out"]}

    def guest_mkdir(self, path: str, confirm: bool = False) -> dict:
        path = self._safe_text(path, "path", max_len=4096)
        gate = self._require_confirm(f"在客户机创建目录 {path}", confirm)
        if gate:
            return gate
        r = self._vmrun_raw("createDirectoryInGuest", self.cfg["vmx"], path, guest=True)
        return {"ok": r["ok"], "path": path, "raw": r["out"]}

    def guest_rmdir(self, path: str, confirm: bool = False) -> dict:
        path = self._safe_text(path, "path", max_len=4096)
        gate = self._require_confirm(f"删除客户机目录 {path}（需为空）", confirm)
        if gate:
            return gate
        r = self._vmrun_raw("deleteDirectoryInGuest", self.cfg["vmx"], path, guest=True)
        return {"ok": r["ok"], "path": path, "raw": r["out"]}

    def guest_rename(self, old: str, new: str, confirm: bool = False) -> dict:
        old = self._safe_text(old, "old", max_len=4096)
        new = self._safe_text(new, "new", max_len=4096)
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
            # 用 [0-9] 而非 \d：\d 会匹配全角/阿拉伯数字，int('１２３')=123 会
            # 把畸形 PID 静默转成整数，与 MCP/CLI 的 ASCII-only 口径不一致。
            m = re.match(r"pid=([0-9]+),\s*owner=(.*?),\s*cmd=(.*)", ln.strip())
            if m:
                procs.append({"pid": int(m.group(1)), "owner": m.group(2).strip(),
                              "cmd": m.group(3).strip()})
        return {"ok": r["ok"], "count": len(procs), "processes": procs, "raw": r["out"]}

    def guest_kill(self, pid: int, confirm: bool = False) -> dict:
        # Windows PID 是 32 位无符号整数；超大的十进制串（实测有人传 500 位）
        # 对 vmrun 毫无意义，还会让命令行参数异常膨胀。收敛到 2**32-1。
        pid = self._nonneg(pid, "pid", integer=True, maximum=2 ** 32 - 1)
        if pid == 0:
            raise VMError("pid 必须大于 0（0 是 schema 的'未提供'哨兵）")
        gate = self._require_confirm(f"结束客户机进程 PID={pid}", confirm)
        if gate:
            return gate
        r = self._vmrun_raw("killProcessInGuest", self.cfg["vmx"], str(pid), guest=True)
        return {"ok": r["ok"], "pid": pid, "raw": r["out"]}

    # ======================================================================
    # 网络 / 设备 / Tools / 变量
    # ======================================================================
    def guest_ip(self, wait: bool = False) -> dict:
        wait = _as_bool(wait, False)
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
        name = self._safe_text(name, "name", max_len=256)
        scope = self._safe_variable_scope(scope)
        r = self._vmrun_raw("readVariable", self.cfg["vmx"], scope, name)
        return {"ok": r["ok"], "name": name, "scope": scope, "value": r["out"]}

    def variable_write(self, name: str, value: str, scope: str = "runtimeConfig",
                       confirm: bool = False) -> dict:
        name = self._safe_text(name, "name", max_len=256)
        value = self._safe_text(value, "value", allow_empty=True, max_len=2048)
        scope = self._safe_variable_scope(scope)
        gate = self._require_confirm(f"写 VM 变量 {scope}.{name} = {value}", confirm)
        if gate:
            return gate
        r = self._vmrun_raw("writeVariable", self.cfg["vmx"], scope, name, value)
        return {"ok": r["ok"], "name": name, "scope": scope, "value": value, "raw": r["out"]}

    def port_forward_list(self, network: str) -> dict:
        network = self._safe_text(network, "network", max_len=64)
        r = self._vmrun_raw("listPortForwardings", network)
        return {"ok": r["ok"], "network": network, "raw": r["out"]}

    def port_forward_set(self, network: str, protocol: str, host_port: int,
                         guest_ip: str, guest_port: int, description: str = "",
                         confirm: bool = False) -> dict:
        proto = str(protocol or "").strip().lower()
        if proto not in ("tcp", "udp"):
            raise VMError(f"protocol 只能是 tcp 或 udp：{_brief(protocol)}")
        network = self._safe_text(network, "network", max_len=64)
        guest_ip = self._safe_ipv4(guest_ip, "guest_ip")
        description = self._safe_text(description, "description",
                                      allow_empty=True, max_len=256)
        hp = self._safe_port(host_port, "host_port")
        gp = self._safe_port(guest_port, "guest_port")
        gate = self._require_confirm(
            f"设置端口转发 {network} {proto} 127.0.0.1:{hp} → {guest_ip}:{gp}", confirm)
        if gate:
            return gate
        args = ["setPortForwarding", network, proto, str(hp), guest_ip, str(gp)]
        if description:
            args.append(description)
        r = self._vmrun_raw(*args)
        return {"ok": r["ok"], "network": network, "host_port": hp, "raw": r["out"]}

    def port_forward_delete(self, network: str, protocol: str, host_port: int,
                            confirm: bool = False) -> dict:
        proto = str(protocol or "").strip().lower()
        if proto not in ("tcp", "udp"):
            raise VMError(f"protocol 只能是 tcp 或 udp：{_brief(protocol)}")
        network = self._safe_text(network, "network", max_len=64)
        hp = self._safe_port(host_port, "host_port")
        gate = self._require_confirm(f"删除端口转发 {network} {proto}:{hp}", confirm)
        if gate:
            return gate
        r = self._vmrun_raw("deletePortForwarding", network, proto, str(hp))
        return {"ok": r["ok"], "network": network, "host_port": hp, "raw": r["out"]}

    def device_switch(self, name: str, connect: bool = True, confirm: bool = False) -> dict:
        name = self._safe_text(name, "name", max_len=256)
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
        if any(len(c) > 1024 * 1024 for c in commands):
            raise VMError("batch 单条命令不能超过 1MB")
        if len(commands) > 1000:
            raise VMError("batch 一次最多 1000 条命令")
        if parallel and stop_on_error:
            # 并行模式会把所有任务先投递再统一触发，任何一条都可能已经落盘执行，
            # 无法在主机侧"遇到首个失败就阻止后续"。以前这个组合被静默忽略，
            # 用户以为有闸门，实际全部跑了——直接拒绝比假装生效安全。
            raise VMError("parallel=true 与 stop_on_error=true 不能同时使用；"
                          "需要遇错即停请用默认的顺序 batch")
        timeout = self._safe_timeout(timeout if timeout is not None
                                     else self.cfg.get("default_timeout", 120),
                                     "timeout")
        t0 = time.time()

        if parallel:
            # r.ps1 本来就会一次扫描并执行 in/ 下【所有】任务。所以真正的"并行"是：
            # 先把所有任务投递到共享盘（每个独立 job），再【一次】触发执行器，
            # 客户机顺序跑完全部，主机并行读结果。只需 1 次 vmrun，最快也最稳。
            # 注意：绝不能用多线程各自建 VNC——vncdotool/Twisted 的 reactor 是进程级单例，
            # 并发连接会抛 ReactorAlreadyRunning（踩过坑，121s 全失败）。
            self.ensure_layout()
            jobs = []

            def rollback_pending():
                # 前面几条已经落盘 in/，此时返回失败会让用户以为"整批没跑"，
                # 但常驻 agent 仍会在 2 秒内拾走执行。回滚尚未触发的脚本；
                # 已被 agent 移走的 run/ 文件不去碰。
                for _, job in jobs:
                    pending = self.in_dir / (job + ".ps1")
                    try:
                        if pending.is_file():
                            pending.unlink()
                    except OSError as e:
                        self.log(f"批量投递回滚失败（{job}）：{e}；"
                                 "该任务可能仍会被常驻 agent 执行")

            try:
                for c in commands:
                    script = "$ErrorActionPreference = 'Continue'\n" + c + "\n"
                    jobs.append((c, self.submit(script)))
            except Exception:
                rollback_pending()
                raise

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
            if not triggered:
                # 三条通道都没触发：继续 wait 只会等满超时，且 in/ 里的脚本
                # 之后可能被 agent 捡起执行。直接回滚并明确返回"未触发"。
                rollback_pending()
                return {"ok": False, "count": len(commands), "succeeded": 0,
                        "elapsed": round(time.time() - t0, 2), "parallel": True,
                        "triggered": False,
                        "error": "直连/常驻代理/VNC 均无法触发执行器，整批未执行；"
                                 "已回滚尚未触发的任务脚本",
                        "results": [{"command": c, "ok": False, "exit_code": -1,
                                     "output": "执行器未触发", "job": job,
                                     "mode": trigger_mode} for c, job in jobs]}

            settle = min(30.0, max(8.0, timeout * 0.4))
            # 与 run() 一样遵守【总预算】：逐条各等 settle 会让 N 条最坏等 N*settle。
            deadline = t0 + timeout
            results = []
            for c, job in jobs:
                rem = deadline - time.time()
                if rem <= 0:
                    results.append({"command": c, "ok": False, "exit_code": -1,
                                    "output": "批量执行超时：总预算已用尽", "job": job,
                                    "mode": trigger_mode})
                    continue
                r = self.wait(job, min(settle, rem))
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
            # 每批随机标记：固定字符串可能被用户脚本原样输出，被误当成分隔行导致结果错位。
            marker = "__VM_BATCH_SPLIT_" + secrets.token_hex(4) + "__"
            stop_marker = "__VM_BATCH_STOP_" + secrets.token_hex(4) + "__"
            parts = []
            for i, c in enumerate(commands):
                # 先打标记再执行命令；下一条的标记会成为本条输出的天然终点
                prefix = f"Write-Output '{marker}{i}'\n"
                if stop_on_error:
                    # 不能只看 $?：PowerShell 5.1 里管道后的 $? 不可靠，原生命令
                    # 返回非零时也可能为 True（r.ps1 已踩过这个坑）。命令前清空
                    # LASTEXITCODE，命令后同时捕获 $? 与实际退出码。
                    prefix += "$global:LASTEXITCODE = $null\n"
                parts.append(prefix + c)
                if stop_on_error:
                    # throw 是终止错误，会传播到 r.ps1 的 catch 并被记为 exit=1；
                    # 后续命令与标记都不会再输出，主机据此定位真正失败的那一条。
                    parts.append(
                        "$__vmstate = $?; $__vmcode = $global:LASTEXITCODE\n"
                        "if (($null -ne $__vmcode -and [int]$__vmcode -ne 0) "
                        f"-or ($null -eq $__vmcode -and -not $__vmstate)) "
                        f"{{ throw '{stop_marker}' }}")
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
            if stop_on_error:
                if stop_marker in r["output"]:
                    # 脚本在首个失败处中止。最后一个出现的标记即失败命令；
                    # 保留到它为止，并把已通过检查的前序命令标回成功。
                    last = max(outputs) if outputs else 0
                    results = results[:last + 1]
                    for x in results[:-1]:
                        x["ok"] = True
                        x["exit_code"] = 0
                    results[-1]["ok"] = False
                    results[-1]["exit_code"] = r["exit_code"] or 1
                    results[-1]["output"] += "\n[stop_on_error] 此命令失败，后续命令未执行"
                elif not r["ok"]:
                    # 通道层失败（超时/无结果），不是某条命令抛错：保留全部输出便于定位
                    for x in results:
                        x["note"] = "通道/执行器失败，逐条退出码不可用"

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
        name = self._safe_child_name(name, "script name")
        args = self._safe_text(args, "args", allow_empty=True, max_len=2048)
        if not self.direct_available():
            return {"ok": False, "error": "需要 direct 通道（guest 凭据）"}
        root = self.share.get("guest_root_unc") or self.share["guest_root"]
        runner = root + "\\" + name
        # root/name 拼接出的路径走 _ps_literal 转义：name 虽经 _safe_child_name
        # 校验，但该文件校验不挡单引号（Windows 文件名允许），手写 '{runner}'
        # 会被路径里的单引号提前闭合。args 是设计上要透传的 PowerShell 参数，保持原样。
        cmd = f"& {self._ps_literal(runner)}"
        if args:
            cmd += " " + args
        rc, out = self._vmrun_direct(cmd, timeout=timeout)
        return {"ok": rc == 0, "rc": rc, "output": out.strip()}

    def relax_security(self, restore: bool = False) -> dict:
        """调试机取消防护（防火墙/Defender/SmartScreen/UAC/IE ESC），可回滚。"""
        restore = _as_bool(restore, False)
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
        relax = _as_bool(relax, True)
        install_http = _as_bool(install_http, True)
        install_agent = _as_bool(install_agent, True)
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
        no_map = _as_bool(no_map, False)
        no_trust = _as_bool(no_trust, False)
        no_shortcuts = _as_bool(no_shortcuts, False)
        no_verify = _as_bool(no_verify, False)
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
        action = self._safe_action(action, "action")
        if action not in ("setup", "verify", "list", "unmap"):
            raise VMError(f"setup_tools 的 action 必须是 setup/verify/list/unmap，实际 {action!r}")
        self.ensure_layout()
        if not self.direct_available():
            return {"ok": False, "error": "一键配置需要 direct 通道（guest 凭据）"}
        rel = tools_relative or "Program Files"
        name = launcher_name or "调试工具"
        rel = self._safe_text(rel, "tools_relative", max_len=512)
        name = self._safe_text(name, "launcher_name", max_len=256)
        report_path = self.host_root / "tools_report.json"
        # 客户机 UNC 路径 -> 共享盘；vmrun 独立 session 不继承交互盘映射，必须用 UNC
        share_unc_report = (self.share.get("guest_root_unc") or self.share["guest_root"]) + chr(92) + "tools_report.json"
        args = ["-Action", action, "-ToolsRelative", self._ps_literal(rel),
                "-LauncherName", self._ps_literal(name),
                "-ShareReport", self._ps_literal(share_unc_report)]
        if no_map:
            args.append("-NoMap")
        if no_trust:
            args.append("-NoTrust")
        if no_shortcuts:
            args.append("-NoShortcuts")
        if no_verify:
            args.append("-NoVerify")
        # 记录报告旧时间戳：vmrun 不回传 stdout，只能靠报告文件回读结果。
        # 若不判断新鲜度，verify/list/unmap 或执行失败的调用会读到上一次 setup 的报告。
        before = report_path.stat().st_mtime_ns if report_path.is_file() else None
        r = self._run_guest_file("setup_tools.ps1", args=" ".join(args), timeout=180)
        r["action"] = action
        fresh = (report_path.is_file()
                 and (before is None or report_path.stat().st_mtime_ns > before))
        if fresh:
            try:
                report = json.loads(report_path.read_text(encoding="utf-8-sig"))
                for k in ("ok", "tools_root", "tool_count", "verified", "ok_count",
                          "fail_count", "failed", "steps", "tools"):
                    if k in report:
                        r[k] = report[k]
            except (ValueError, OSError):
                pass
        elif report_path.is_file():
            r["stale_report"] = True
            r["hint_old"] = "检测到 tools_report.json 未在本次执行中更新，未采用旧报告"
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
        try:
            return ext.VMwareRest()
        except ValueError as e:
            # VMREST_PORT 等环境变量写错时给业务错误，不让 MCP 回堆栈。
            raise VMError(f"REST 配置错误：{e}") from e

    # ---- 能力探测：vmcli / vmrest 是否可用 ----
    def ext_capabilities(self) -> dict:
        ext = self._ext_import()
        cli = ext.find_vmcli()
        rest = self.rest()
        # 纯探测：连不上就立即返回，不要触发 vmrest 自动拉起（那会阻塞 6 秒，
        # 让"看下环境能不能用"这样的快查询变成慢查询；真正业务调用仍会自动拉起）。
        probe = rest.request("GET", "/vms", autostart=False)
        return {
            "ok": True,
            "vmcli": cli or None,
            "vmcli_available": bool(cli),
            "rest_base": rest.base,
            "rest_available": probe.get("ok", False),
            # REST 错误信息可能含 Basic Auth 凭据或 URL 里的 token；脱敏后返回。
            "rest_note": self._redact(probe.get("error", "")),
        }

    # ---- VM 生命周期（vmcli / vmrun） ----
    def vm_list(self, source: str = "all") -> dict:
        """列出虚拟机。source: vmx=按 vmx 路径扫描 / running=vmrun list / rest=REST / all=全部合并。"""
        allowed = ("all", "vmx", "running", "rest")
        if source not in allowed:
            raise VMError(f"vm_list 的 source 必须是 {', '.join(allowed)} 之一，实际 {source!r}")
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
                # 限制扫描深度：注释承诺"深度 3"，但 rglob 是全深度递归——在大盘上会
                # 走进快照/备份等深层目录拖慢每次 vm_list，还可能捞到陈旧的 vmx 副本。
                # os.walk + 自顶向下剪枝，命中深度上限就不再往下走。
                max_depth = 3
                try:
                    for dirpath, dirnames, filenames in os.walk(root):
                        rel = Path(dirpath).relative_to(root)
                        depth = 0 if str(rel) == "." else len(rel.parts)
                        if depth >= max_depth:
                            dirnames[:] = []  # 不再深入
                        for fn in filenames:
                            if not fn.lower().endswith(".vmx"):
                                continue
                            p = Path(dirpath) / fn
                            k = str(p.resolve())
                            results.setdefault(k, {"path": str(p), "name": p.stem,
                                                   "source": "scan", "running": False})
                except (OSError, ValueError):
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
                    # REST 原始错误可能含 Basic Auth 凭据；脱敏后返回。
                    redacted = dict(r)
                    if isinstance(redacted.get("error"), str):
                        redacted["error"] = self._redact(redacted["error"])
                    return redacted
                rest_error = r.get("error", "REST 不可用")
        vms = list(results.values())
        hint = "用 vm_use(name 或 path) 切换后续工具操作的目标机"
        if rest_auto:
            hint += "（本次 REST 服务为自动拉起）"
        if rest_error:
            hint += f"；REST 源未纳入（{self._redact(rest_error)[:160]}）"
        out = {"ok": True, "count": len(vms), "vms": vms,
               "active": self.cfg.get("vmx"), "hint": hint}
        if rest_error:
            out["rest_error"] = self._redact(rest_error)
        return out

    def vm_use(self, target: str) -> dict:
        """切换当前操作目标 VM：按名称（模糊匹配）或完整 vmx 路径。仅影响本会话。"""
        if target is not None and not isinstance(target, str):
            raise VMError(f"vm_use 的 target 必须是字符串，实际 {type(target).__name__}")
        if not target:
            return {"ok": False, "error": "vm_use 需要 name 或 path"}
        target = self._safe_text(target, "target", max_len=4096)
        # 直接给了路径
        if target.lower().endswith(".vmx"):
            if Path(target).is_file():
                self.cfg["vmx"] = str(Path(target).resolve())
                self._power_cache = None
                return {"ok": True, "vmx": self.cfg["vmx"], "message": f"已切换到 {target}"}
            # 路径写法（.vmx 结尾）明确，但文件不存在。旧实现落进下面的名称子串匹配，
            # 把整条路径当名字搜，给出"找不到名称含 D:\...\x.vmx 的虚拟机"这种无用提示，
            # 用户看不出真实原因是文件被移动/删除或路径写错。
            return {"ok": False,
                    "error": f"vmx 路径不存在：{target}",
                    "hint": "确认路径拼写，或先用 vm_list 查看当前已发现的虚拟机"}
        # 名称匹配：VM 名 / 文件名(stem) / 所在目录名都算（如 TrainingVM 是目录名）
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
        # 同一台 VM 可能同时来自 config/scan/running/REST，先按真实路径去重。
        # 去重后仍有多台时，旧实现按"名字最短"静默挑一台，后续所有操作都会打错目标。
        uniq = {}
        for v in vms:
            uniq.setdefault(str(Path(v["path"]).resolve()), v)
        vms = list(uniq.values())
        if len(vms) > 1:
            return {"ok": False,
                    "error": f"名称 '{target}' 匹配到 {len(vms)} 台虚拟机；"
                             "请传完整 vmx 路径以免操作错目标",
                    "candidates": [{"name": v.get("name"), "path": v["path"],
                                    "source": v.get("source")} for v in vms]}
        chosen = vms[0]
        self.cfg["vmx"] = str(Path(chosen["path"]).resolve())
        self._power_cache = None
        return {"ok": True, "vmx": self.cfg["vmx"], "message": f"已切换到 {chosen['name']}"}

    def vm_clone(self, dest_path: str, clone_type: str = "full",
                 snapshot: str = "", clone_name: str = "",
                 confirm: bool = False) -> dict:
        """克隆当前 VM（vmrun clone）。破坏性操作在 core 层也要求 confirm。"""
        # 先校验参数，再请求确认：给非法参数显示"将要克隆"的预览会误导用户
        # 确认一个根本无法执行的操作，也让错误延后到确认之后才暴露。
        # CLI/MCP 的 enum 校验挡不住绕过上层直接调 core 的脚本；破坏性操作在
        # 共用入口自己复核，避免非法 type 被 vmrun 当成命令参数解释。
        if not isinstance(dest_path, str) or not dest_path.strip():
            raise VMError("vm_clone 需要有效的 dest_path（目标 vmx 路径）")
        if clone_type not in ("full", "linked"):
            raise VMError(f"vm_clone 的 clone_type 必须是 full 或 linked，实际 {clone_type!r}")
        for what, val in (("dest_path", dest_path), ("snapshot", snapshot),
                          ("clone_name", clone_name)):
            if not isinstance(val, str) or any(ord(ch) < 32 for ch in val):
                raise VMError(f"vm_clone 的 {what} 必须是无控制字符的字符串")
        gate = self._require_confirm(f"克隆虚拟机到 {dest_path}", confirm)
        if gate:
            return gate
        vmx = self.cfg["vmx"]
        try:
            if Path(dest_path).resolve() == Path(vmx).resolve():
                raise VMError("vm_clone 的目标 vmx 不能是当前虚拟机自身")
        except OSError as e:
            raise VMError(f"vm_clone 无法解析目标路径：{e}") from e
        ext = self._ext_import()
        args = ["clone", vmx, dest_path, clone_type]
        if snapshot:
            args.append(f"-snapshot={snapshot}")
        if clone_name:
            args.append(f"-cloneName={clone_name}")
        rc, out = self._vmrun(*args, timeout=300)
        return {"ok": rc == 0, "rc": rc, "dest": dest_path,
                "clone_type": clone_type, "raw": out.strip()}

    def vm_upgrade(self, confirm: bool = False) -> dict:
        """升级虚拟机硬件格式（vmrun upgradeVM）。"""
        gate = self._require_confirm("升级虚拟机硬件格式（可能影响旧版宿主兼容）", confirm)
        if gate:
            return gate
        rc, out = self._vmrun("upgradevm", self.cfg["vmx"], timeout=180)
        return {"ok": rc == 0, "rc": rc, "raw": out.strip()}

    def vm_create(self, name: str, dir_path: str, guest_type: str = "windows9-64",
                  confirm: bool = False) -> dict:
        """新建虚拟机（vmcli VM Create）。"""
        name = self._safe_text(name, "name", max_len=256)
        dir_path = self._safe_text(dir_path, "dir_path", max_len=4096)
        guest_type = self._safe_text(guest_type, "guest_type", max_len=64)
        gate = self._require_confirm(f"新建虚拟机「{name}」到 {dir_path}", confirm)
        if gate:
            return gate
        return self.vmcli().vm_create(name, dir_path, guest_type)

    # ---- 硬件配置：用 action 分派，减少 MCP 工具数量 ----
    def hardware(self, group: str, action: str, **kw) -> dict:
        """统一硬件配置入口。group: chipset/disk/nic/share/serial/sata/nvme/vprobes/config。"""
        # 闸门下沉到 core：即使调用方绕过 MCP/CLI 直接调用 VM.hardware 也不能
        # 一句调用就改硬件。query 只读放行，其余动作一律要 confirm。
        confirm = _as_bool(kw.pop("confirm", False), False)
        g, a = self._safe_action(group, "group"), self._safe_action(action, "action")
        # 这些设置动作的数值参数必须 > 0：schema 里它们的 default=0 只是"未提供"
        # 的哨兵值，0/负数对 CPU、内存、磁盘容量都是非法配置。MCP 的非负校验只
        # 拦负数、CLI 也没有 0 校验，二者都会把 0 透传到这里，故在共用入口收口。
        # disk_type=0 是合法的（默认类型），不在其列。
        positive = {("chipset", "cpu"): "count", ("chipset", "memory"): "size_mb",
                    ("chipset", "cores"): "cores", ("chipset", "threads"): "threads",
                    ("disk", "create"): "size_gb", ("disk", "extend"): "size_gb"}
        need = positive.get((g, a))
        if need:
            raw = kw.get(need)
            try:
                # 严格整数：bool/全角/小数此前会被裸 int() 静默转成 1/12/1
                num = _strict_number(raw, f"{g}/{a} 的 {need}", integer=True)
            except (TypeError, ValueError, OverflowError):
                raise VMError(f"{g}/{a} 的 {need} 必须是正整数：{raw!r}")
            if num <= 0:
                raise VMError(f"{g}/{a} 的 {need} 必须 > 0（收到 {num}）")
        if (g, a) == ("disk", "create"):
            # CLI 早有 disk_type 非负校验，MCP 的通用数值清单漏了它；在共用入口补齐。
            dtype = self._nonneg(kw.get("disk_type", 0), "disk_type", integer=True)
            kw = dict(kw, disk_type=dtype)
        # 这些参数是路径/标签/配置键值，会被 vmcli 原样拼进命令行。
        # MCP schema 挡不住直接调 core 的脚本：NUL 会让 subprocess 抛 ValueError
        # 泄漏堆栈，空值/控制字符/超长会生成无效命令。在共用入口统一校验。
        string_keys = ("label", "key", "value", "filepath", "adapter", "name", "conn_type")
        checked = {}
        for k in string_keys:
            if k not in kw or kw[k] is None:
                continue
            # value 在 present/enabled/read/write 等动作里是布尔开关（走 _as_bool），
            # 在 config set / nic device 等才是字符串。bool 一律放行给下游 _as_bool。
            if k == "value" and isinstance(kw[k], bool):
                continue
            if isinstance(kw[k], str):
                checked[k] = self._safe_text(kw[k], f"{g}/{a} 的 {k}",
                                             allow_empty=(k == "value"), max_len=2048)
            else:
                raise VMError(f"{g}/{a} 的 {k} 必须是字符串：{kw[k]!r}")
        if checked:
            kw = dict(kw, **checked)
        if a != "query":
            gate = self._require_confirm(f"修改虚拟机硬件配置：{g}/{a}", confirm)
            if gate:
                return gate
        cli = self.vmcli()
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
                return fn(kw["label"], _as_bool(kw.get("value"), True))
        elif g in ("share", "hgfs"):
            if a == "query": return cli.hgfs_query()
            m = {"enabled": cli.hgfs_set_enabled, "path": cli.hgfs_set_path,
                 "name": cli.hgfs_set_name, "read": cli.hgfs_set_read,
                 "write": cli.hgfs_set_write, "present": cli.hgfs_set_present}
            if a in m:
                fn = m[a]
                if a in ("enabled", "read", "write", "present"):
                    return fn(kw["label"], _as_bool(kw.get("value"), True))
                return fn(kw["label"], kw["value"])
        elif g in ("serial", "sata", "nvme"):
            q = {"serial": cli.serial_query, "sata": cli.sata_query, "nvme": cli.nvme_query}[g]
            sp = {"serial": cli.serial_set_present, "sata": cli.sata_set_present,
                  "nvme": cli.nvme_set_present}[g]
            purge = {"serial": cli.serial_purge, "sata": cli.sata_purge,
                     "nvme": cli.nvme_purge}[g]
            if a == "query": return q()
            if a == "present": return sp(kw["label"], _as_bool(kw.get("value"), True))
            if a == "purge": return purge(kw["label"])
        elif g == "vprobes":
            if a == "query": return cli.vprobes_query()
            if a == "enabled": return cli.vprobes_set_enabled(_as_bool(kw.get("value"), True))
            if a == "load": return cli.vprobes_load(kw["value"])
            if a == "reset": return cli.vprobes_reset()
        elif g == "config":
            if a == "query": return cli.config_query()
            if a == "set": return cli.config_set(kw["key"], kw["value"])
        return {"ok": False, "error": f"未知的硬件配置组合：group={group} action={action}"}

    # ---- Tools / 模板 ----
    def tools_action(self, action: str, vmx: str | None = None,
                     confirm: bool = False) -> dict:
        """vmcli Tools：query / install / upgrade。写操作在 core 层也要求 confirm。"""
        a = self._safe_action(action, "action")
        cli = self.vmcli(vmx)
        if a == "query": return cli.tools_query()
        if a in ("install", "upgrade"):
            gate = self._require_confirm(f"执行 VMware Tools {a}", confirm)
            if gate:
                return gate
        if a == "install": return cli.tools_install()
        if a == "upgrade": return cli.tools_upgrade()
        return {"ok": False, "error": f"未知 Tools 操作：{action}（可选 query/install/upgrade）"}

    def template_action(self, action: str, **kw) -> dict:
        """模板：create(从当前 VM) / deploy(从模板)。"""
        confirm = _as_bool(kw.pop("confirm", False), False)
        action = self._safe_action(action, "action")
        # 先校验参数再请求确认：给非法路径显示"将要创建/部署模板"的预览会误导用户。
        # 路径/名称会原样拼进 vmcli 命令行。MCP schema 挡不住直接调 core 的脚本：
        # NUL 会让 subprocess 抛 ValueError 泄漏堆栈，空路径会生成无效命令。
        tpl_path = self._safe_text(kw.get("template_path"), "template_path", max_len=2048)
        if action == "create":
            name = self._safe_text(kw.get("name"), "name", max_len=256)
        elif action == "deploy":
            dest = kw.get("dest_path")
            if dest is not None:
                kw["dest_path"] = self._safe_text(dest, "dest_path", allow_empty=True, max_len=2048) or None
        gate = self._require_confirm(f"模板操作 {action}（可能创建/覆盖虚拟机文件）", confirm)
        if gate:
            return gate
        cli = self.vmcli()
        if action == "create":
            return cli.template_create(tpl_path, name)
        if action == "deploy":
            return cli.template_deploy(tpl_path, kw.get("dest_path"))
        return {"ok": False, "error": f"未知模板操作：{action}（可选 create/deploy）"}

    # ---- REST 可选后端（生命周期 / 网络 / 共享文件夹） ----
    def rest_action(self, group: str, action: str, **kw) -> dict:
        """REST 入口。group: vm/power/nic/folder/network/portforward。服务未启动会返回明确提示。"""
        g, a = self._safe_action(group, "group"), self._safe_action(action, "action")
        confirm = _as_bool(kw.pop("confirm", False), False)
        # 先校验参数再请求确认：给非法 ID/协议显示"将要删除/克隆"的预览会误导用户。
        # 这些参数都会原样拼进 REST URL 的路径段。vm_id 之外，folder_id / vmnet /
        # protocol 同样可能被塞入 '/' 改变端点（实测 folder_id='a/b' 命中
        # /vms/vm-1/sharedfolders/a/b，vmnet='vmnet8/x' 命中 /vmnet/vmnet8/x/...）。
        # 统一收敛：ID 类走 _safe_rest_id，protocol 只允许 tcp/udp。
        path_ids = [k for k in ("vm_id", "folder_id", "vmnet") if kw.get(k) not in (None, "")]
        if path_ids:
            kw = dict(kw)
            for k in path_ids:
                kw[k] = self._safe_rest_id(kw[k], k)
        if kw.get("protocol") not in (None, ""):
            proto = str(kw["protocol"]).strip().lower()
            if proto not in ("tcp", "udp"):
                raise VMError(f"protocol 只能是 tcp 或 udp：{kw['protocol']!r}")
            kw = dict(kw)
            kw["protocol"] = proto
        # 其余字符串参数会进 REST body（json.dumps 编码，无 URL 注入），但
        # 直接用 core 的脚本可能传 NUL/控制字符/非字符串，导致下游类型混乱。
        # 只校验非空、无控制字符、长度；语义白名单交给各 REST 方法及服务端。
        body_keys = ("name", "state", "type", "host_path")
        checked = {}
        for k in body_keys:
            if k in kw and kw[k] is not None and isinstance(kw[k], str):
                checked[k] = self._safe_text(kw[k], k, max_len=512)
            elif k in kw and kw[k] is not None:
                raise VMError(f"{k} 必须是字符串：{kw[k]!r}")
        if checked:
            kw = dict(kw, **checked)
        r = self.rest()
        destructive = {"delete", "clone", "create", "set", "update"}
        if a in destructive:
            gate = self._require_confirm(f"REST {g}/{a}（可能修改或删除虚拟机资源）", confirm)
            if gate:
                return gate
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
            if a == "delete":
                idx = self._nonneg(kw["index"], "index", integer=True)
                return r.nic_delete(kw["vm_id"], idx)
        elif g == "folder":
            if a == "list": return r.folder_list(kw["vm_id"])
            if a == "create": return r.folder_create(kw["vm_id"], kw["folder_id"], kw["host_path"])
            if a == "delete": return r.folder_delete(kw["vm_id"], kw["folder_id"])
        elif g == "network":
            if a == "list": return r.network_list()
        elif g == "portforward":
            if a == "list": return r.portforward_list(kw["vmnet"])
            # 0 是 schema 的"未提供"哨兵；放到 REST 客户端再校验会抛 ValueError
            # 被 MCP 当成意外异常回堆栈，故在共用入口先转成 VMError。
            if a in ("set", "delete"):
                port = self._safe_port(kw.get("port"), "port")
            if a == "set": return r.portforward_set(kw["vmnet"], kw.get("protocol", "tcp"),
                                                     port, kw["guest_ip"],
                                                     self._safe_port(kw.get("guest_port"), "guest_port"))
            if a == "delete": return r.portforward_delete(kw["vmnet"],
                                                           kw.get("protocol", "tcp"), port)
        return {"ok": False, "error": f"未知的 REST 操作：group={group} action={action}"}
