# -*- coding: utf-8 -*-
"""x64dbg-mcp stdio→TCP 桥接器回归测试。

覆盖：X64dbgBridge 配置校验 + 桥接器本地协议行为（用本机 spawn 一个假的
MCP server 子进程，验证字节流双向透传、按行读取不阻塞、多客户端隔离）。

运行：python -m unittest tests.test_x64dbg_bridge -v
"""
from __future__ import annotations

import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from vmcore import Config, VM
from vmtunnel import X64dbgBridge, X64DBG_BRIDGE_DEFAULTS, TunnelError, _port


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


class TestX64dbgBridgeConfig(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        (self.root / "share").mkdir(parents=True)
        self.vm = VM(_cfg(self.root))

    def tearDown(self):
        self._td.cleanup()

    def test_defaults(self):
        b = X64dbgBridge(self.vm)
        self.assertEqual(b.cfg["bridge_port"], 25132)
        self.assertEqual(b.cfg["bind_ip"], "0.0.0.0")
        self.assertEqual(b.cfg["module"], "mcp_server.server")

    def test_override_port(self):
        b = X64dbgBridge(self.vm, {"bridge_port": 26000})
        self.assertEqual(b.cfg["bridge_port"], 26000)

    def test_partial_override_keeps_config_values(self):
        """只覆盖端口时，config.json 里的 python/module/remote_dir 必须保留。"""
        self.vm.cfg["x64dbg_bridge"] = {
            "python": r"D:\Py\python.exe",
            "module": "custom.server",
            "remote_dir": "my-x64dbg",
        }
        b = X64dbgBridge(self.vm, {"bridge_port": 26000})
        self.assertEqual(b.cfg["bridge_port"], 26000)
        self.assertEqual(b.cfg["python"], r"D:\Py\python.exe")
        self.assertEqual(b.cfg["module"], "custom.server")
        self.assertEqual(b.cfg["remote_dir"], "my-x64dbg")

    def test_invalid_port_rejected(self):
        with self.assertRaises(TunnelError):
            X64dbgBridge(self.vm, {"bridge_port": 70000})
        with self.assertRaises(TunnelError):
            X64dbgBridge(self.vm, {"bridge_port": "abc"})

    def test_unc_paths(self):
        b = X64dbgBridge(self.vm)
        self.assertTrue(b._bridge_remote().endswith("\\x64dbg-mcp\\mcp_stdio_bridge.py"))
        self.assertTrue(b._log_remote().endswith("\\x64dbg-mcp\\bridge.log"))
        self.assertEqual(b._guest_host(), "192.168.169.128")

    def test_install_publishes_script(self):
        b = X64dbgBridge(self.vm)
        r = b.install()
        self.assertTrue(r.get("ok"), r)
        published = self.root / "share" / "x64dbg-mcp" / "mcp_stdio_bridge.py"
        self.assertTrue(published.is_file())
        self.assertIn("def serve", published.read_text(encoding="utf-8"))

    def test_python_path_single_quote_escaped_everywhere(self):
        # py 出现在 launch_cmd 与两处内联检查里；必须全部用 _ps_literal 转义。
        # 路径含单引号时，手写 '{py}' 会提前闭合字符串导致语法破损/注入。
        captured = {}

        def fake_run(script, **kw):
            captured["script"] = script
            return {"ok": True, "output": "STARTED=123"}

        self.vm.run = fake_run
        self.vm._strip_markers = lambda s: s
        self.vm._redact = lambda s: s
        py = "C:\\it's\\python.exe"
        b = X64dbgBridge(self.vm, {"python": py})
        b.install = lambda **kw: {"ok": True}
        # patch 掉 socket 让端口探测立即"成功"，跳过 12s 重试循环
        with mock.patch("vmtunnel.socket.socket") as Sock:
            Sock.return_value.connect.return_value = None
            b.start(timeout=1)
        script = captured["script"]
        # 三处 py 都应是翻倍转义的 'C:\it''s\python.exe'，不能出现裸的 'C:\it's\python.exe'
        self.assertNotIn("'C:\\it's\\python.exe'", script)
        self.assertIn("'C:\\it''s\\python.exe'", script)
        # Test-Path 1 次 + & 调用 1 次 + cmdline 里 2 次 = 4
        self.assertEqual(script.count("C:\\it''s\\python.exe"), 4)


# 一个最小假的 MCP-over-stdio server：读一行 JSON，回一行 JSON。
_FAKE_SERVER = (
    "import sys,json\n"
    "for line in sys.stdin:\n"
    "    line=line.strip()\n"
    "    if not line: continue\n"
    "    o=json.loads(line)\n"
    "    sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':o.get('id'),"
    "'result':{'echo':o.get('method')}})+'\\n')\n"
    "    sys.stdout.flush()\n"
)


class TestBridgeProtocol(unittest.TestCase):
    """在本地起桥接器 + 假 server，验证协议透传（不依赖真实 VM/x64dbg）。"""

    @classmethod
    def setUpClass(cls):
        cls.port = cls._free_port()
        # 动态生成 fake server 模块到项目根，供 --module 加载
        cls.mod = Path(__file__).resolve().parent.parent / "_fake_mcp_server.py"
        cls.mod.write_text(_FAKE_SERVER, encoding="utf-8")
        cls.proc = subprocess.Popen(
            [sys.executable, "-u", "-m", "guest.mcp_stdio_bridge",
             "--listen-port", str(cls.port), "--bind-ip", "127.0.0.1",
             "--python", sys.executable, "--module", "_fake_mcp_server"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            cwd=str(Path(__file__).resolve().parent.parent),
        )
        deadline = time.time() + 8
        while time.time() < deadline:
            s = socket.socket()
            s.settimeout(0.5)
            try:
                s.connect(("127.0.0.1", cls.port))
                s.close()
                break
            except OSError:
                time.sleep(0.1)
            finally:
                s.close()
        else:
            raise RuntimeError("bridge did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
        try:
            cls.mod.unlink(missing_ok=True)
        except Exception:
            pass

    @staticmethod
    def _free_port():
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    def _roundtrip(self, obj, timeout=5):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=timeout)
        s.settimeout(timeout)
        try:
            s.sendall((json.dumps(obj) + "\n").encode())
            buf = b""
            while b"\n" not in buf:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
            line = buf.split(b"\n", 1)[0]
            return json.loads(line)
        finally:
            s.close()

    def test_single_request_roundtrip(self):
        r = self._roundtrip({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertEqual(r.get("id"), 1)
        self.assertEqual(r.get("result", {}).get("echo"), "initialize")

    def test_multiple_requests_same_connection(self):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        s.settimeout(5)
        try:
            for i in (10, 11, 12):
                s.sendall((json.dumps({"jsonrpc": "2.0", "id": i,
                                       "method": f"m{i}"}) + "\n").encode())
            got = []
            buf = b""
            while len(got) < 3:
                # 先消费 buf 里已有的完整行；收够了就退出，绝不能再 recv。
                # 旧实现无条件在循环尾 recv 一次：内层刚凑满 3 条时仍会阻塞
                # 等待第 4 条（桥接器不会再发），导致稳定超时（测试自身缺陷）。
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if line.strip():
                        got.append(json.loads(line))
                    if len(got) >= 3:
                        break
                if len(got) >= 3:
                    break
                buf += s.recv(4096)
            self.assertEqual([g["id"] for g in got], [10, 11, 12])
        finally:
            s.close()

    def test_two_clients_isolated(self):
        r1 = self._roundtrip({"jsonrpc": "2.0", "id": 21, "method": "a"})
        r2 = self._roundtrip({"jsonrpc": "2.0", "id": 22, "method": "b"})
        self.assertEqual(r1["result"]["echo"], "a")
        self.assertEqual(r2["result"]["echo"], "b")


if __name__ == "__main__":
    unittest.main()
