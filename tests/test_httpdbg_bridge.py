# -*- coding: utf-8 -*-
"""HTTP Debugger MCP（exe 型 stdio）stdio→TCP 转发回归测试。

覆盖：
  1) mcp_stdio_bridge.py 的 command 模式：spawn 任意可执行文件路径 + 参数，
     字节流双向透传、按行读取不阻塞（用本机 python + 假 MCP 脚本模拟 exe）。
  2) HttpDebuggerBridge 配置校验 / UNC 路径 / 脚本发布 / start 脚本转义与校验分支。

运行：python -m unittest tests.test_httpdbg_bridge -v
"""
from __future__ import annotations

import base64
import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from vmcore import Config, VM
from vmtunnel import HttpDebuggerBridge, HTTPDBG_BRIDGE_DEFAULTS, TunnelError
import vmtunnel
import vmctl

BRIDGE = Path(__file__).resolve().parent.parent / "guest" / "mcp_stdio_bridge.py"


def _cfg(root: Path, **extra):
    d = {
        "host_root": str(root / "share"),
        "vmx": "x.vmx",
        "guest_ip": "192.168.169.128",
        "share": {"host_root": str(root / "share"),
                  "guest_root": "Z:\\D\\v",
                  "guest_root_unc": "\\\\vmware-host\\Shared Folders\\D\\v"},
    }
    d.update(extra)
    return Config(d)


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class TestCommandModeProtocol(unittest.TestCase):
    """command 模式：把 mcp_stdio_bridge.py 指向一个假 exe，验证 stdio 透传。"""

    def test_command_mode_line_roundtrip(self):
        td = tempfile.TemporaryDirectory()
        root = Path(td.name)
        # 假 MCP server：读一行 JSON，回一行带同 id 的响应（模拟 HTTPDebuggerMcp.exe 的 stdio 行为）
        fake = root / "fake_mcp_server.py"
        fake.write_text(
            "import sys, json\n"
            "for line in sys.stdin:\n"
            "    line = line.strip()\n"
            "    if not line: continue\n"
            "    o = json.loads(line)\n"
            "    sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':o.get('id'),"
            "'result':{'echo':o.get('id')}}) + '\\n')\n"
            "    sys.stdout.flush()\n",
            encoding="utf-8",
        )
        port = _free_port()
        proc = subprocess.Popen(
            [sys.executable, "-u", str(BRIDGE), "--listen-port", str(port),
             "--bind-ip", "127.0.0.1", "--command", sys.executable,
             "--cmd-arg", str(fake)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.time() + 5
            s = None
            while time.time() < deadline and s is None:
                try:
                    s = socket.create_connection(("127.0.0.1", port), timeout=1)
                except OSError:
                    time.sleep(0.1)
            self.assertIsNotNone(s, "桥接器未在 5s 内监听")
            s.settimeout(5)
            buf = b""
            got = []
            for wanted in (10, 11, 12):
                s.sendall((json.dumps({"id": wanted, "method": "ping"}) + "\n").encode())
                while len(got) < (wanted - 9):
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        if line.strip():
                            got.append(json.loads(line))
                    if len(got) < (wanted - 9):
                        buf += s.recv(65536)
            self.assertEqual([g["result"]["echo"] for g in got], [10, 11, 12])
            s.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
            td.cleanup()

    def test_bad_port_rejected(self):
        # command 模式下 --listen-port 仍需校验 1~65535
        r = subprocess.run(
            [sys.executable, str(BRIDGE), "--listen-port", "0",
             "--command", sys.executable],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(r.returncode, 2)

    def test_multiple_connections_with_log_file(self):
        """带 stderr 日志时连续多连接均正常：fd 未泄漏/未误关，子进程能被回收。"""
        td = tempfile.TemporaryDirectory()
        root = Path(td.name)
        fake = root / "fake_mcp_server.py"
        fake.write_text(
            "import sys\n"
            "for line in sys.stdin:\n"
            "    line = line.strip()\n"
            "    if line:\n"
            "        sys.stdout.write(line + '\\n')\n"
            "        sys.stdout.flush()\n",
            encoding="utf-8",
        )
        log = root / "bridge.log"
        port = _free_port()
        proc = subprocess.Popen(
            [sys.executable, "-u", str(BRIDGE), "--listen-port", str(port),
             "--bind-ip", "127.0.0.1", "--command", sys.executable,
             "--cmd-arg", str(fake), "--log-file", str(log)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.time() + 5
            while time.time() < deadline:
                try:
                    probe = socket.create_connection(("127.0.0.1", port), timeout=1)
                    probe.close()
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                self.fail("桥接器未在 5s 内监听")

            # 连续 12 条独立连接，每条回显一个不同标记
            for i in range(12):
                s = socket.create_connection(("127.0.0.1", port), timeout=3)
                s.settimeout(3)
                s.sendall((f"ping-{i}\n").encode())
                line = b""
                while b"\n" not in line:
                    chunk = s.recv(64)
                    if not chunk:
                        break
                    line += chunk
                s.close()
                self.assertEqual(line.strip(), f"ping-{i}".encode(),
                                 f"第 {i} 条连接回显异常: {line!r}")
            self.assertTrue(log.exists(), "日志文件应被创建")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
            td.cleanup()


class TestHttpDebuggerBridge(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        (self.root / "share").mkdir(parents=True)
        self.vm = VM(_cfg(self.root))

    def tearDown(self):
        self._td.cleanup()

    def test_defaults(self):
        b = HttpDebuggerBridge(self.vm)
        self.assertEqual(b.cfg["bridge_port"], 25133)
        self.assertEqual(b.cfg["bind_ip"], "0.0.0.0")
        self.assertIn("HTTPDebuggerMcp.exe", b.cfg["command"])
        self.assertEqual(b.cfg["remote_dir"], "httpdbg-mcp")

    def test_override_port_and_command(self):
        b = HttpDebuggerBridge(self.vm, {"bridge_port": 26001, "command": "C:\\my\\Mcp.exe"})
        self.assertEqual(b.cfg["bridge_port"], 26001)
        self.assertEqual(b.cfg["command"], "C:\\my\\Mcp.exe")

    def test_partial_override_keeps_config_values(self):
        """只覆盖端口时，config.json 里的 python/remote_dir/command 必须保留。"""
        self.vm.cfg["httpdbg_bridge"] = {
            "python": r"D:\Py\python.exe",
            "remote_dir": "my-httpdbg",
            "command": r"\\vmware-host\Shared Folders\D\Tools\Mcp.exe",
        }
        b = HttpDebuggerBridge(self.vm, {"bridge_port": 26001})
        self.assertEqual(b.cfg["bridge_port"], 26001)
        self.assertEqual(b.cfg["python"], r"D:\Py\python.exe")
        self.assertEqual(b.cfg["remote_dir"], "my-httpdbg")
        self.assertEqual(b.cfg["command"], r"\\vmware-host\Shared Folders\D\Tools\Mcp.exe")

    def test_invalid_port_rejected(self):
        with self.assertRaises(TunnelError):
            HttpDebuggerBridge(self.vm, {"bridge_port": 70000})
        with self.assertRaises(TunnelError):
            HttpDebuggerBridge(self.vm, {"bridge_port": "abc"})

    def test_cmd_args_validated(self):
        b = HttpDebuggerBridge(self.vm, {"cmd_args": ["--foo", "a b"]})
        self.assertEqual(b.cfg["cmd_args"], ["--foo", "a b"])
        with self.assertRaises(TunnelError):
            HttpDebuggerBridge(self.vm, {"cmd_args": ["bad\nx"]})
        with self.assertRaises(TunnelError):
            HttpDebuggerBridge(self.vm, {"cmd_args": "not-a-list"})

    def test_cmd_args_in_launch_script(self):
        b = HttpDebuggerBridge(self.vm, {"cmd_args": ["--script", "D:\\my dir\\fake.py"]})
        captured = {}
        self.vm.run = lambda script, **kw: (captured.update(s=script) or {"ok": True, "output": "STARTED=1"})
        self.vm._strip_markers = lambda s: s
        self.vm._redact = lambda s: s
        b.install = lambda **kw: {"ok": True}
        b._guest_host = lambda: "192.168.169.128"
        class FakeSock:
            def __init__(self, *a): pass
            def settimeout(self, *a): pass
            def connect(self, *a): raise OSError("no")
            def close(self): pass
        with mock.patch.object(vmtunnel.socket, "socket", FakeSock):
            b.start(timeout=1)
        self.assertIn("--cmd-arg", captured["s"])
        self.assertIn("--script", captured["s"])
        self.assertIn("D:\\my dir\\fake.py", captured["s"])

    def test_unc_paths(self):
        b = HttpDebuggerBridge(self.vm)
        self.assertTrue(b._bridge_remote().endswith("\\httpdbg-mcp\\mcp_stdio_bridge.py"))
        self.assertTrue(b._log_remote().endswith("\\httpdbg-mcp\\bridge.log"))
        self.assertEqual(b._guest_host(), "192.168.169.128")

    def test_install_publishes_script(self):
        b = HttpDebuggerBridge(self.vm)
        r = b.install()
        self.assertTrue(r.get("ok"), r)
        published = self.root / "share" / "httpdbg-mcp" / "mcp_stdio_bridge.py"
        self.assertTrue(published.is_file())
        self.assertIn("command", published.read_text(encoding="utf-8"))

    def test_start_script_has_command_and_checks(self):
        """start 下发的脚本：含 --command、exe 存在检查、python 存在检查；路径经 _ps_literal 转义。"""
        b = HttpDebuggerBridge(self.vm, {"command": "D:\\it's\\Mcp.exe"})
        captured = {}
        def fake_run(script, **kw):
            captured["script"] = script
            return {"ok": True, "output": "STARTED=1"}
        self.vm.run = fake_run
        self.vm._strip_markers = lambda s: s
        self.vm._redact = lambda s: s
        b.install = lambda **kw: {"ok": True}
        b._guest_host = lambda: "192.168.169.128"
        class FakeSock:
            def __init__(self, *a): pass
            def settimeout(self, *a): pass
            def connect(self, *a): raise OSError("no listener")
            def close(self): pass
        with mock.patch.object(vmtunnel.socket, "socket", FakeSock):
            b.start(timeout=1)
        s = captured["script"]
        self.assertIn("--command", s)
        self.assertIn("NO_PYTHON", s)
        self.assertIn("NO_EXE", s)
        # 单引号路径必须被 _ps_literal 翻倍，不能裸拼
        self.assertIn("it''s", s)
        self.assertNotIn("it's\\Mcp.exe", s)

    def test_start_missing_exe(self):
        b = HttpDebuggerBridge(self.vm)
        self.vm.run = lambda script, **kw: {"ok": True, "output": "NO_EXE"}
        self.vm._strip_markers = lambda s: s
        b.install = lambda **kw: {"ok": True}
        r = b.start(timeout=1)
        self.assertFalse(r["ok"])
        self.assertIn("command", r["hint"])

    def test_mcp_probe_success_and_error(self):
        """端口可达不等于 MCP 可用：握手要识别 result 与 application_not_running。"""
        b = HttpDebuggerBridge(self.vm)
        good = {"jsonrpc": "2.0", "id": 1, "result": {"capabilities": {}}}
        bad = {"jsonrpc": "2.0", "id": 1, "error": {
            "message": "HTTP Debugger MCP server is unavailable",
            "data": {"category": "application_not_running"}}}

        class FakeMcpSock:
            def __init__(self, obj):
                self.line = (json.dumps(obj, separators=(",", ":")) + "\n").encode()
                self.sent = b""

            def settimeout(self, *a):
                pass

            def sendall(self, data):
                self.sent += data

            def recv(self, n):
                if self.line:
                    out, self.line = self.line, b""
                    return out
                return b""

            def close(self):
                pass

        for obj, ok, err in ((good, True, ""), (bad, False, "application_not_running")):
            with mock.patch.object(vmtunnel.socket, "create_connection",
                                   return_value=FakeMcpSock(obj)):
                r = b._probe_mcp(timeout=1)
            self.assertEqual(r["ok"], ok, r)
            self.assertEqual(r["error"], err, r)

    def test_mcp_probe_malformed_responses_never_raise(self):
        """畸形 JSON-RPC 响应必须安全降级为分类错误，不能抛 AttributeError。"""
        b = HttpDebuggerBridge(self.vm)

        class FakeMcpSock:
            def __init__(self, line_bytes):
                self.line = line_bytes
                self.sent = b""

            def settimeout(self, *a):
                pass

            def sendall(self, data):
                self.sent += data

            def recv(self, n):
                if self.line:
                    out, self.line = self.line, b""
                    return out
                return b""

            def close(self):
                pass

        cases = [
            (b'{"error":"plain string error"}\n', "plain string error"),
            (b'{"error":["a","b"]}\n', "['a', 'b']"),
            (b'{"error":{"message":"oops","data":"mcp_disabled"}}\n', "mcp_disabled"),
            (b'[1,2,3]\n', "mcp_error"),
            (b'"just a string"\n', "mcp_error"),
            (b'42\n', "mcp_error"),
            (b'{"error":{"message":"x","data":[' + b'1,2]}}\n', "x"),
        ]
        for raw, expect in cases:
            with mock.patch.object(vmtunnel.socket, "create_connection",
                                   return_value=FakeMcpSock(raw)):
                r = b._probe_mcp(timeout=1)
            self.assertFalse(r["ok"], (raw, r))
            self.assertEqual(r["error"], expect, (raw, r))

    def test_mcp_hint_mapping(self):
        self.assertIn("HTTPDebuggerUI.exe",
                      HttpDebuggerBridge._mcp_hint("application_not_running"))
        self.assertIn("McpServerEnabled",
                      HttpDebuggerBridge._mcp_hint("mcp_disabled"))
        self.assertIn("HttpDebuggerMcp",
                      HttpDebuggerBridge._mcp_hint("pipe_unavailable"))
        self.assertIn("MCP 握手失败", HttpDebuggerBridge._mcp_hint("other_error"))

    def test_default_command_derived_from_share(self):
        """未显式配置 command 时，从共享盘 UNC 推导客户机 exe 路径，避免误填本地 D:。"""
        b = HttpDebuggerBridge(self.vm)
        self.assertEqual(
            b.cfg["command"],
            r"\\vmware-host\Shared Folders\D\Program Files\HTTP Debugger\HTTPDebuggerMcp.exe")

    def test_setup_preflight_script(self):
        b = HttpDebuggerBridge(self.vm)
        s = b._guest_preflight_script()
        self.assertIn("McpServerEnabled", s)
        self.assertIn("sc.exe", s)
        self.assertIn("HTTPDebuggerPro", s)
        self.assertIn("HttpDebuggerMcp", s)
        self.assertIn("HTTPDebuggerUI", s)

    def test_setup_happy_path(self):
        b = HttpDebuggerBridge(self.vm)
        self.vm.run = lambda script, **kw: {
            "ok": True, "output": "SERVICE=Running\nUI=RUNNING\nPIPE=OK\n"}
        self.vm._strip_markers = lambda s: s
        self.vm._redact = lambda s: s
        b._launch_guest_ui = lambda **kw: {"ok": True, "ui": "x"}
        b.start = lambda **kw: {"ok": True, "hint": "bridge ok"}
        r = b.setup(timeout=1)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["preflight"]["SERVICE"], "Running")
        self.assertEqual(r["preflight"]["UI"], "RUNNING")
        self.assertEqual(r["preflight"]["PIPE"], "OK")
        self.assertEqual(r["hint"], "bridge ok")

    def test_setup_no_exe(self):
        b = HttpDebuggerBridge(self.vm)
        self.vm.run = lambda script, **kw: {"ok": True, "output": "NO_EXE\n"}
        self.vm._strip_markers = lambda s: s
        r = b.setup(timeout=1)
        self.assertFalse(r["ok"])
        self.assertIn("command", r["hint"])

    def test_power_guard_short_circuits_when_vm_off(self):
        """虚拟机没开机时立即返回明确提示，不去空等 agent/VNC 超时。"""
        vmx = self.root / "real.vmx"
        vmx.write_text("", encoding="utf-8")
        self.vm.cfg["vmx"] = str(vmx)
        self.vm.power = lambda action: {"ok": True, "state": "stopped"}
        b = HttpDebuggerBridge(self.vm)
        r = b.status()
        self.assertFalse(r["ok"])
        self.assertEqual(r["power"], "stopped")
        self.assertIn("power start", r["hint"])

    def test_setup_waits_for_pipe_after_ui_launch(self):
        """UI 冷启动后管道晚就绪：轮询等待，不能第一次失败就报错。"""
        b = HttpDebuggerBridge(self.vm)
        outs = iter([
            "SERVICE=Running\nUI=STOPPED\nPIPE=FAIL\n",
            "UI=RUNNING\nPIPE=FAIL\n",
            "UI=RUNNING\nPIPE=OK\n",
        ])
        self.vm.run = lambda script, **kw: {"ok": True, "output": next(outs)}
        self.vm._strip_markers = lambda s: s
        self.vm._redact = lambda s: s
        launched = []
        b._launch_guest_ui = lambda **kw: (launched.append(1) or {"ok": True, "ui": "x"})
        b.start = lambda **kw: {"ok": True, "hint": "bridge ok"}
        r = b.setup(timeout=5)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["preflight"]["PIPE"], "OK")
        self.assertEqual(len(launched), 1)

    def test_preflight_trims_quoted_service_path(self):
        b = HttpDebuggerBridge(self.vm)
        self.assertIn("PathName.Trim", b._guest_preflight_script())

    def test_interactive_ui_path_uses_z_drive(self):
        """交互启动 UI 必须用客户机 Z: 映射盘，不依赖 share 配置（VMware 自带映射）。

        绿色版从 UNC 启动 GUI 曾导致客户机不稳定，用户日常手动启动也用 Z:\\D\\...。
        服务/桥接脚本仍在 Session 0 用 UNC，只有这里的 UI 路径换算成 Z:。
        """
        unc_cmd = r"\\vmware-host\Shared Folders\D\Program Files\HTTP Debugger\HTTPDebuggerMcp.exe"
        expect = r"Z:\D\Program Files\HTTP Debugger\HTTPDebuggerUI.exe"
        # 无任何 share 配置也必须能推导——这是用户"没特别配置就能用"的场景。
        vm = VM(_cfg(self.root))
        vm.cfg.pop("share", None)
        b = HttpDebuggerBridge(vm, {"command": unc_cmd})
        self.assertEqual(b._interactive_ui_path(), expect)
        # 显式 guest_root 自定义盘符时覆盖默认值。
        vm2 = VM(_cfg(self.root))
        vm2.cfg["share"]["guest_root"] = r"Y:\D\v"
        b2 = HttpDebuggerBridge(vm2, {"command": unc_cmd})
        self.assertEqual(b2._interactive_ui_path(),
                         r"Y:\D\Program Files\HTTP Debugger\HTTPDebuggerUI.exe")
        # command 已是盘符路径：原样返回，保持反斜杠风格。
        b3 = HttpDebuggerBridge(vm, {"command": r"Z:/D/Program Files/HTTP Debugger/HTTPDebuggerMcp.exe"})
        self.assertEqual(b3._interactive_ui_path(), expect)

    def test_launch_ui_uses_interactive_path_and_restores_z_drive(self):
        """交互启动用 EncodedCommand：先补回 Z: 映射，再拉起 Z:\\D\\... 的 UI。"""
        b = HttpDebuggerBridge(self.vm)
        self.vm.cfg["guest"] = {"user": "u", "password": "p"}
        self.vm._redact = lambda s: s
        expect = r"Z:\D\Program Files\HTTP Debugger\HTTPDebuggerUI.exe"
        b.cfg["command"] = r"\\vmware-host\Shared Folders\D\Program Files\HTTP Debugger\HTTPDebuggerMcp.exe"
        ok = SimpleNamespace(returncode=0, stdout="", stderr="")
        with mock.patch("vmcore.find_vmrun", return_value=Path(__file__)), \
                mock.patch.object(vmtunnel.subprocess, "run", return_value=ok) as run:
            r = b._launch_guest_ui(timeout=5)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["ui"], expect)
        argv = run.call_args[0][0]
        self.assertEqual(argv[-2], "-EncodedCommand")
        script = base64.b64decode(argv[-1]).decode("utf-16le")
        self.assertIn("net.exe use Z:", script)
        self.assertIn(r"\\vmware-host\Shared Folders\D", script)
        self.assertIn(expect, script)
        self.assertIn("Start-Process", script)

    def test_interactive_launch_script_skips_remap_for_drive_path(self):
        """command 已是盘符路径时不猜测 UNC，不强行覆盖用户自己的映射。"""
        b = HttpDebuggerBridge(self.vm, {"command": r"Z:/D/Program Files/HTTP Debugger/HTTPDebuggerMcp.exe"})
        script, ui = b._interactive_launch_script()
        self.assertNotIn("net.exe use", script)
        self.assertIn(r"Z:\D\Program Files\HTTP Debugger\HTTPDebuggerUI.exe", ui)

    def test_interactive_launch_script_uses_custom_drive(self):
        """share.guest_root 显式盘符时，补映射也用该盘符而不是硬编码 Z:。"""
        self.vm.cfg["share"]["guest_root"] = r"Y:\D\v"
        b = HttpDebuggerBridge(self.vm)
        script, ui = b._interactive_launch_script()
        self.assertIn("net.exe use Y:", script)
        self.assertIn(r"Y:\D\Program Files\HTTP Debugger\HTTPDebuggerUI.exe", ui)

    def test_launch_ui_retries_until_console_session_ready(self):
        """刚开机控制台未登录时 -interactive 会失败，应重试而不是直接放弃。"""
        b = HttpDebuggerBridge(self.vm)
        self.vm.cfg["guest"] = {"user": "u", "password": "p"}
        self.vm._redact = lambda s: s
        fail = SimpleNamespace(
            returncode=1, stdout="",
            stderr="Error: The specified guest user must be logged in interactively")
        ok = SimpleNamespace(returncode=0, stdout="", stderr="")
        with mock.patch("vmcore.find_vmrun", return_value=Path(__file__)), \
                mock.patch.object(vmtunnel.subprocess, "run", side_effect=[fail, ok]) as run, \
                mock.patch.object(vmtunnel.time, "sleep"):
            r = b._launch_guest_ui(timeout=10)
        self.assertTrue(r["ok"], r)
        self.assertEqual(run.call_count, 2)


    def test_cli_config_exposes_guest_stdio_and_host_tcp(self):
        """httpdbg config 同时给出 UI 的 Z: stdio 配置与宿主机 TCP 端点。"""
        a = SimpleNamespace(
            action="config", bridge_port=None, bind_ip=None, python=None,
            command=None, remote_dir=None, cmd_arg=None, json=True, mode="bridge")
        captured = []
        with mock.patch.object(vmctl, "emit", side_effect=lambda obj, *_: captured.append(obj)):
            rc = vmctl.cmd_httpdbg(self.vm, a)
        self.assertEqual(rc, 0)
        r = captured[0]
        cc = r["client_config"]
        self.assertEqual(cc["in_guest_stdio"]["command"],
                         r"Z:\D\Program Files\HTTP Debugger\HTTPDebuggerMcp.exe")
        self.assertEqual(cc["host_tcp"]["url"], "http://192.168.169.128:25133")
        self.assertEqual(r["mode"], "bridge")
        self.assertIn("host_tcp", r["selected"])
        self.assertIn('claude mcp add', cc["claude_code"])
        # TOML 基本字符串必须转义反斜杠，否则官方 UI 的片段直接粘贴会解析失败。
        self.assertIn(r"Z:\\D\\Program Files", cc["codex_toml"])

        # --mode 只切换展示哪段配置，默认 bridge 已可直接用；三种模式不改变服务端。
        a.mode = "claude"
        captured.clear()
        with mock.patch.object(vmctl, "emit", side_effect=lambda obj, *_: captured.append(obj)):
            vmctl.cmd_httpdbg(self.vm, a)
        self.assertEqual(captured[0]["mode"], "claude")
        self.assertIn("claude_code", captured[0]["selected"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
