# -*- coding: utf-8 -*-
"""MCP 隧道（vmtunnel）+ 多行脚本修复 的回归测试。

运行：python -m unittest tests.test_tunnel -v
"""
from __future__ import annotations

import socket
import tempfile
import threading
import unittest
from pathlib import Path

from vmcore import Config, VM, VMError
from vmtunnel import (
    McpTunnel, TunnelError, normalize_tunnel_config, _port, _host,
)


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


class _VMMixin(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        (self.root / "share").mkdir(parents=True)
        self.vm = VM(_cfg(self.root))

    def tearDown(self):
        self._td.cleanup()


class TestTunnelConfig(unittest.TestCase):
    def test_defaults(self):
        c = normalize_tunnel_config()
        self.assertEqual(c["target_port"], 2513)
        self.assertEqual(c["listen_port"], 25131)
        self.assertEqual(c["local_host"], "127.0.0.1")

    def test_merge_overrides(self):
        raw = {"target_port": "9999", "local_port": 12345}
        c = normalize_tunnel_config(raw)
        self.assertEqual(c["target_port"], 9999)
        self.assertEqual(c["local_port"], 12345)

    def test_partial_override_keeps_config_file_values(self):
        """CLI/MCP 只传一个端口时，config.json 里的其余字段不能被打回默认值。"""
        cfg = {"mcp_tunnel": {"target_host": "127.0.0.2", "guest_host": "10.0.0.9"}}
        c = normalize_tunnel_config({"listen_port": 26000}, cfg)
        self.assertEqual(c["listen_port"], 26000)
        self.assertEqual(c["target_host"], "127.0.0.2")
        self.assertEqual(c["guest_host"], "10.0.0.9")

    def test_bad_ports(self):
        for bad in (0, 65536, True, "80.9", "１２", -1, None):
            with self.subTest(bad=bad):
                self.assertRaises(TunnelError, _port, bad, "p")

    def test_non_integer_float_port_rejected(self):
        # 回归：float 80.9 曾被 int() 静默截断成 80，连错端口；
        # 与字符串 "80.9"（已拒绝）形态不一致。NaN/inf 也要拒绝。
        for bad in (80.9, 80.1, 2513.9, float("nan"), float("inf"), float("-inf")):
            with self.subTest(bad=bad):
                self.assertRaises(TunnelError, _port, bad, "p")
        # 整数值的 float（如 80.0）应被接受，与 int 语义一致。
        self.assertEqual(_port(80.0, "p"), 80)

    def test_bad_hosts(self):
        for bad in ("", "http://x", "1.2.3.4:80", "a/b", "has space", "a\\b", None):
            with self.subTest(bad=bad):
                self.assertRaises(TunnelError, _host, bad, "h")

    def test_config_from_vm_cfg(self):
        c = normalize_tunnel_config(None, {"mcp_tunnel": {"target_port": 7777}})
        self.assertEqual(c["target_port"], 7777)

    def test_guest_host_from_config(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "share").mkdir()
            tun = McpTunnel(VM(_cfg(root)))
            self.assertEqual(tun._guest_host(), "192.168.169.128")


class TestGuestHostResolution(_VMMixin):
    def test_explicit_overrides_config(self):
        tun = McpTunnel(self.vm, {"guest_host": "10.0.0.5"})
        self.assertEqual(tun._guest_host(), "10.0.0.5")

    def test_missing_guest_ip_errors(self):
        cfg = _cfg(self.root)
        cfg.pop("guest_ip")
        vm = VM(cfg)
        tun = McpTunnel(vm)
        self.assertRaises(TunnelError, tun._guest_host)

    def test_relay_script_remote_unc(self):
        tun = McpTunnel(self.vm)
        self.assertTrue(tun._relay_script_remote().endswith("mcp_relay.ps1"))
        self.assertIn("vmware-host", tun._relay_script_remote())


class TestLocalProxy(unittest.TestCase):
    """用本地 echo server 验证 host 代理的字节流透明转发，不依赖真实虚拟机。"""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        (self.root / "share").mkdir(parents=True)

    def tearDown(self):
        self._td.cleanup()

    def test_proxy_relays_bytes_both_directions(self):
        # 起一个本地 echo TCP 服务，当作"客户机 relay"
        echo = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        echo.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        echo.bind(("127.0.0.1", 0))
        echo.listen(4)
        echo_port = echo.getsockname()[1]

        def echo_loop():
            while True:
                try:
                    c, _ = echo.accept()
                except OSError:
                    break
                def handle(sock=c):
                    try:
                        while True:
                            d = sock.recv(4096)
                            if not d:
                                break
                            sock.sendall(d)
                    except OSError:
                        pass
                    finally:
                        sock.close()
                threading.Thread(target=handle, daemon=True).start()
        threading.Thread(target=echo_loop, daemon=True).start()

        # 先选一个空闲本地端口
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        local_port = probe.getsockname()[1]
        probe.close()
        # host 代理：local_port -> echo（用 guest_host 指向本地回环模拟客户机 relay）
        cfg = _cfg(self.root, guest_ip="127.0.0.1")
        cfg["mcp_tunnel"] = {"listen_port": echo_port, "local_port": local_port}
        tun = McpTunnel(VM(cfg))

        th = threading.Thread(target=tun.serve_forever, daemon=True)
        th.start()
        import time
        for _ in range(30):
            try:
                s = socket.create_connection(("127.0.0.1", local_port), timeout=1)
                break
            except OSError:
                time.sleep(0.05)
        else:
            self.fail("本地代理未监听")

        payload = b"JSONRPC\r\n\x00binary\xff\r\n"
        s.sendall(payload)
        got = b""
        s.settimeout(3)
        while len(got) < len(payload):
            d = s.recv(4096)
            if not d:
                break
            got += d
        s.close()
        tun.stop_serve()
        echo.close()
        self.assertEqual(got, payload, "字节流应原样双向转发")


class TestMultiLineScriptFix(_VMMixin):
    """submit() 曾误用 _safe_text 拒绝 \\n，导致多行脚本全部失败。"""

    def test_multiline_script_accepted(self):
        job = self.vm.submit("$x = 1\nWrite-Output $x")
        target = self.vm.in_dir / (job + ".ps1")
        self.assertTrue(target.is_file())
        self.assertIn("\n", target.read_text(encoding="utf-8-sig"))

    def test_tab_accepted(self):
        job = self.vm.submit("Write-Output\t'ok'")
        self.assertTrue((self.vm.in_dir / (job + ".ps1")).is_file())

    def test_nul_rejected(self):
        self.assertRaises(VMError, self.vm.submit, "a\x00b")

    def test_surrogate_rejected(self):
        self.assertRaises(VMError, self.vm.submit, "a\ud800b")

    def test_crlf_accepted(self):
        job = self.vm.submit("line1\r\nline2")
        self.assertTrue((self.vm.in_dir / (job + ".ps1")).is_file())


class TestDiscoverNexusPort(_VMMixin):
    """discover() 应解析 IDA Nexus 实例中的动态端口，且不泄露 token。"""

    def _tun_with_output(self, output):
        tun = McpTunnel(self.vm)
        # 用桩替换 vm.run，返回模拟的 PowerShell 输出
        self.vm.run = lambda script, **kw: {"ok": True, "output": output}
        return tun

    def test_discovers_port_pid_idb(self):
        out = ("=== job ===\n"
               "PORT=50811\nPID=9912\nIDB=C:\\Users\\Administrator\\Desktop\\mcp_test_target.dll.i64\n"
               "=== exit ===\n")
        r = self._tun_with_output(out).discover()
        self.assertTrue(r["ok"])
        self.assertEqual(r["target_port"], 50811)
        self.assertEqual(r["pid"], 9912)
        self.assertIn("mcp_test_target", r["idb"])

    def test_no_instance(self):
        r = self._tun_with_output("=== job ===\nNO_INSTANCE\n=== exit ===\n").discover()
        self.assertFalse(r["ok"])
        self.assertEqual(r["instances"], 0)
        self.assertIn("IDA", r["hint"])

    def test_token_never_returned(self):
        token = "a1ba267f-af09-465b-b7b2-56d0a5b045df"
        out = f"PORT=50811\nPID=9912\nTOKEN={token}\n"
        r = self._tun_with_output(out).discover()
        self.assertTrue(r["ok"])
        self.assertNotIn(token, repr(r))

    def test_bad_port_rejected(self):
        out = "PORT=99999\nPID=9912\n"
        r = self._tun_with_output(out).discover()
        self.assertFalse(r["ok"])

    def test_fullwidth_pid_not_coerced(self):
        # \d 会匹配全角数字，int('１２')==12 会把污染的 PID 静默转成正常值
        out = "PORT=50811\nPID=１２\n"
        r = self._tun_with_output(out).discover()
        self.assertTrue(r["ok"])
        self.assertEqual(r["pid"], 0)  # 不匹配 -> 回退 0，而非 12

    def test_fullwidth_port_rejected(self):
        out = "PORT=５０８１１\nPID=9912\n"
        r = self._tun_with_output(out).discover()
        self.assertFalse(r["ok"])

    def test_multiple_instances_picks_latest_hint(self):
        out = ("PORT=50000\nPID=1\nIDB=a\nPORT=50811\nPID=2\nIDB=b\n")
        r = self._tun_with_output(out).discover()
        self.assertTrue(r["ok"])
        self.assertGreaterEqual(r["instances"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
