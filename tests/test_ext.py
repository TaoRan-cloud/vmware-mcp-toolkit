# -*- coding: utf-8 -*-
"""
vmware_ext / vm_mcp 回归测试（零依赖，标准库 unittest）

运行：python -m unittest discover -s tests -v
"""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import vmware_ext
import vm_mcp
from vmcore import Config, VM


class TestYamlParsing(unittest.TestCase):
    def test_flat_mapping(self):
        text = "vcpuCount: 8\nmemorySize: 8192\nenabled: true\nversion: 13349"
        d = vmware_ext.parse_vmcli_yaml(text)
        self.assertEqual(d["vcpuCount"], 8)
        self.assertEqual(d["memorySize"], 8192)
        self.assertIs(d["enabled"], True)
        self.assertEqual(d["version"], 13349)

    def test_quoted_and_nested(self):
        text = "label: 'scsi0:0'\ndisks: \n  - backingType: disk\n    label: 'scsi0:0'\n    mode: persistent"
        d = vmware_ext.parse_vmcli_yaml(text)
        self.assertEqual(d["label"], "scsi0:0")
        self.assertIsInstance(d["disks"], list)
        self.assertEqual(d["disks"][0]["label"], "scsi0:0")

    def test_empty(self):
        self.assertEqual(vmware_ext.parse_vmcli_yaml(""), {})


class TestRestEndpoints(unittest.TestCase):
    """用假 urlopen 验证端点与 body 构造，不依赖真实 vmrest。"""

    def setUp(self):
        import urllib.request
        self._orig = urllib.request.urlopen
        self.calls = []

        class FakeResp:
            status = 200
            def read(self): return b'{"ok": true}'
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def fake(req, timeout=None):
            self.calls.append((req.get_method(), req.full_url,
                               req.data.decode() if req.data else None,
                               req.get_header("Authorization")))
            return FakeResp()

        urllib.request.urlopen = fake

    def tearDown(self):
        import urllib.request
        urllib.request.urlopen = self._orig

    def test_clone_endpoint(self):
        r = vmware_ext.VMwareRest(username="u", password="p")
        out = r.vm_clone("vm-1", "clone-name")
        self.assertTrue(out["ok"])
        method, url, body, auth = self.calls[0]
        self.assertEqual(method, "POST")
        self.assertEqual(url, "http://127.0.0.1:8697/api/vms")
        self.assertEqual(json.loads(body), {"name": "clone-name", "parentId": "vm-1"})
        self.assertTrue(auth.startswith("Basic "))

    def test_power_set_body_is_string(self):
        r = vmware_ext.VMwareRest()
        out = r.power_set("vm-1", "on")
        self.assertTrue(out["ok"])
        method, url, body, auth = self.calls[0]
        self.assertEqual(method, "PUT")
        self.assertEqual(url, "http://127.0.0.1:8697/api/vms/vm-1/power")
        self.assertEqual(body, '"on"')

    def test_update_vm(self):
        r = vmware_ext.VMwareRest()
        out = r.vm_update("vm-1", cpu=4, memory_mb=8192)
        self.assertTrue(out["ok"])
        method, url, body, auth = self.calls[0]
        self.assertEqual(method, "PUT")
        self.assertEqual(url, "http://127.0.0.1:8697/api/vms/vm-1")
        # 官方 VMParameter schema 是扁平结构，不是嵌套 {"cpu": {...}}
        self.assertEqual(json.loads(body), {"processors": 4, "memory": 8192})


class TestRestAuthAndAutostart(unittest.TestCase):
    """401 凭据提示 + 连接失败时自动拉起后重试。"""

    def setUp(self):
        import urllib.request
        self._orig = urllib.request.urlopen
        self._orig_cfg = vmware_ext.vmrest_cfg_path
        self._orig_start = vmware_ext.maybe_start_vmrest
        self._orig_state = dict(vmware_ext._VMREST_AUTOSTART)
        vmware_ext.vmrest_cfg_path = lambda: Path("C:/Users/test/vmrest.cfg")
        vmware_ext._VMREST_AUTOSTART.update({"state": 0, "pid": None, "attempted": False})

    def tearDown(self):
        import urllib.request
        urllib.request.urlopen = self._orig
        vmware_ext.vmrest_cfg_path = self._orig_cfg
        vmware_ext.maybe_start_vmrest = self._orig_start
        vmware_ext._VMREST_AUTOSTART.clear()
        vmware_ext._VMREST_AUTOSTART.update(self._orig_state)

    def test_401_hint(self):
        import urllib.error, io
        def boom(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))
        import urllib.request
        urllib.request.urlopen = boom
        out = vmware_ext.VMwareRest(username="u", password="bad").vm_list()
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], 401)
        self.assertIn("认证失败", out["error"])
        self.assertIn("VMREST_USERNAME", out["error"])

    def test_autostart_then_retry(self):
        import urllib.request, urllib.error
        calls = {"n": 0}
        class Resp:
            status = 200
            def read(self): return b'[{"id":"X","path":"D:\\\\x.vmx"}]'
            def __enter__(self): return self
            def __exit__(self, *a): return False
        def flaky(req, timeout=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.URLError("connection refused")
            return Resp()
        urllib.request.urlopen = flaky
        vmware_ext.maybe_start_vmrest = lambda port, timeout=6: {"ok": True, "message": "started"}
        out = vmware_ext.VMwareRest(username="u", password="p").vm_list()
        self.assertTrue(out["ok"], out.get("error"))
        self.assertTrue(out.get("autostarted"))
        self.assertEqual(calls["n"], 2, "连接失败后应重试一次")

    def test_no_autostart_without_cfg(self):
        import urllib.request, urllib.error
        vmware_ext.vmrest_cfg_path = lambda: None
        called = {"n": 0}
        def boom(req, timeout=None):
            called["n"] += 1
            raise urllib.error.URLError("refused")
        urllib.request.urlopen = boom
        out = vmware_ext.VMwareRest(username="u", password="p").vm_list()
        self.assertFalse(out["ok"])
        self.assertIn("自动拉起", out["error"])
        self.assertEqual(called["n"], 1, "无凭据文件不应重试")


class TestVMListMerge(unittest.TestCase):
    """vm_list 按路径归一化合并 REST 记录；vm_use 接受 REST 提供的本地 vmx。"""

    def test_rest_records_merged_and_deduped(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            vmx = Path(td) / "A.vmx"
            vmx.write_text("guestOS = \"windows9-64\"\n", encoding="utf-8")
            vm = VM.__new__(VM)  # 绕过 __init__，只测 vm_list 合并逻辑
            vm.cfg = {"vmx": str(vmx),
                      "vm_roots": [str(Path(td) / "no_such_dir")]}  # 隔离真实扫描目录
            vm.verbose = False
            vm._vmrun = lambda *a, **k: (0, "")
            class FakeRest:
                def vm_list(self):
                    return {"ok": True, "data": [
                        {"id": "ID-A", "path": str(vmx)},  # 与 config 同一台 → 合并
                        {"id": "ID-B", "path": str(Path(td) / "B.vmx")},  # 新机 → 新增
                    ]}
            vm.rest = lambda: FakeRest()
            out = vm.vm_list("all")
            self.assertTrue(out["ok"])
            # A.vmx 只出现一次，且带上了 REST id；B 新增一条
            a = [v for v in out["vms"] if v.get("path", "").endswith("A.vmx")]
            self.assertEqual(len(a), 1, "同一 vmx 不应重复")
            self.assertEqual(a[0].get("id"), "ID-A")
            self.assertEqual(out["count"], 2)

    def test_all_source_exposes_rest_error(self):
        vm = VM.__new__(VM)
        vm.cfg = {"vmx": ""}
        vm.verbose = False
        vm._vmrun = lambda *a, **k: (0, "")
        class FakeRest:
            def vm_list(self):
                return {"ok": False, "error": "REST 认证失败（HTTP 401）：凭据不对"}
        vm.rest = lambda: FakeRest()
        out = vm.vm_list("all")
        self.assertTrue(out["ok"], "all 源应仍返回本地 VM，整体 ok")
        self.assertIn("REST 认证失败", out.get("rest_error", ""))
        self.assertIn("REST 源未纳入", out["hint"])

    def test_vm_use_accepts_rest_path(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            vmx = Path(td) / "<第三台虚拟机>.vmx"
            vmx.write_text("", encoding="utf-8")
            vm = VM.__new__(VM)
            vm.cfg = {"vmx": "D:/old.vmx"}
            vm.verbose = False
            vm._power_cache = None
            vm.vm_list = lambda *a, **k: {"vms": [
                {"name": "<第三台虚拟机>", "path": str(vmx), "source": "rest", "id": "ID-X"}]}
            out = vm.vm_use("<第三台虚拟机>")
            self.assertTrue(out["ok"], out.get("error"))
            self.assertEqual(vm.cfg["vmx"], str(vmx.resolve()))


class TestMCPProtocol(unittest.TestCase):
    def setUp(self):
        self.p = subprocess.Popen(
            [sys.executable, str(ROOT / "vm_mcp.py")],
            cwd=str(ROOT), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1)

    def tearDown(self):
        try:
            self.p.stdin.close()
        except Exception:
            pass
        self.p.terminate()
        try:
            self.p.wait(timeout=3)
        except Exception:
            self.p.kill()
        for stream in (self.p.stdout, self.p.stderr):
            try:
                stream.close()
            except Exception:
                pass

    def _call(self, method, params=None, rid=1):
        msg = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        self.p.stdin.write(json.dumps(msg) + "\n")
        self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())

    def test_initialize_and_tools(self):
        r = self._call("initialize", {"protocolVersion": "2024-11-05"})
        self.assertEqual(r["result"]["serverInfo"]["version"], "3.0.0")
        self.assertIn("VM 生命周期", r["result"]["instructions"])
        r = self._call("tools/list", {})
        tools = r["result"]["tools"]
        names = {t["name"] for t in tools}
        for n in ("vm_capabilities", "vm_list", "vm_use", "vm_lifecycle",
                  "vm_hardware", "vm_tools_ext", "vm_template", "vm_rest"):
            self.assertIn(n, names)
        self.assertGreaterEqual(len(tools), 36)

    def test_schema_validation(self):
        # 缺必填
        r = self._call("tools/call", {"name": "vm_use", "arguments": {}}, 2)
        self.assertIn("缺少必填参数", r["result"]["content"][0]["text"])
        # 未知参数（v2.8 行为不应被破坏）
        r = self._call("tools/call", {"name": "vm_list", "arguments": {"sourc": "all"}}, 3)
        self.assertIn("不认识参数", r["result"]["content"][0]["text"])

    def test_confirm_gate(self):
        r = self._call("tools/call", {"name": "vm_hardware", "arguments": {
            "group": "chipset", "action": "cpu", "count": 2}}, 4)
        text = r["result"]["content"][0]["text"]
        self.assertIn('"preview": true', text)
        self.assertIn("confirm=true", text)


class TestCLI(unittest.TestCase):
    def test_help_lists_new_commands(self):
        out = subprocess.run([sys.executable, str(ROOT / "vmctl.py"), "--help"],
                             capture_output=True, text=True, cwd=str(ROOT)).stdout
        for cmd in ("vmlist", "vmuse", "hw", "lifecycle", "toolsx", "tpl", "restx", "caps"):
            self.assertIn(cmd, out)

    def test_version(self):
        out = subprocess.run([sys.executable, str(ROOT / "vmctl.py"), "--version"],
                             capture_output=True, text=True, cwd=str(ROOT)).stdout
        self.assertIn("3.0.0", out)


if __name__ == "__main__":
    unittest.main()
