# -*- coding: utf-8 -*-
"""
vmware_ext / vm_mcp 回归测试（零依赖，标准库 unittest）

运行：python -m unittest discover -s tests -v
"""
import atexit
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _mcp_test_env():
    """给子进程用的隔离配置：全新 clone 无 config.json 时测试同样能跑。

    config.example.json 是脱敏模板；把它复制到临时目录并通过 VM_MCP_CONFIG 注入，
    既不依赖真实凭据，也不会在测试期间改动项目目录里的 config.json。
    """
    global _MCP_TEST_ENV
    if "_MCP_TEST_ENV" in globals():
        return _MCP_TEST_ENV
    td = tempfile.mkdtemp(prefix="vmware-mcp-tests-")
    atexit.register(lambda: __import__("shutil").rmtree(td, ignore_errors=True))
    cfg = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8-sig"))
    cfg["share"]["host_root"] = td
    p = Path(td) / "config.json"
    p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    env = os.environ.copy()
    env["VM_MCP_CONFIG"] = str(p)
    _MCP_TEST_ENV = env
    return env


import vmware_ext
import vm_mcp
import vmcore
import vmctl
from vmcore import Config, VM, VMError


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
            vmx = Path(td) / "Intouch.vmx"
            vmx.write_text("", encoding="utf-8")
            vm = VM.__new__(VM)
            vm.cfg = {"vmx": "D:/old.vmx"}
            vm.verbose = False
            vm._power_cache = None
            vm.vm_list = lambda *a, **k: {"vms": [
                {"name": "Intouch", "path": str(vmx), "source": "rest", "id": "ID-X"}]}
            out = vm.vm_use("Intouch")
            self.assertTrue(out["ok"], out.get("error"))
            self.assertEqual(vm.cfg["vmx"], str(vmx.resolve()))


class TestMCPProtocol(unittest.TestCase):
    def setUp(self):
        self.p = subprocess.Popen(
            [sys.executable, str(ROOT / "vm_mcp.py")],
            cwd=str(ROOT), env=_mcp_test_env(),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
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

    def test_nonstandard_json_constants_are_rejected(self):
        # Python json.loads 默认接受 NaN；JSON-RPC/JSON 标准不接受。
        # 非标准常量会让 timeout=NaN 等参数绕过预算校验，必须在解析层挡住。
        self.p.stdin.write(
            '{"jsonrpc":"2.0","id":9,"method":"ping","params":{"x":NaN}}\n')
        self.p.stdin.flush()
        r = json.loads(self.p.stdout.readline())
        self.assertEqual(r["error"]["code"], -32700)

    def test_non_object_params_are_rejected(self):
        # 旧实现把 params=[] / "x" 静默改成 {}，AI 以为参数生效，实际全走默认值。
        r = self._call("tools/list", ["unexpected"], 10)
        self.assertEqual(r["error"]["code"], -32602)
        self.assertIn("params 必须是对象", r["error"]["message"])


class TestFiniteNumbers(unittest.TestCase):
    def test_mcp_call_tool_rejects_nonfinite_numbers(self):
        cases = (
            ("vm_run", {"script": "1", "timeout": float("nan")}),
            ("vm_type", {"text": "a", "delay": float("inf")}),
            ("vm_clean", {"hours": float("nan")}),
        )
        for name, args in cases:
            with self.subTest(name=name):
                r = vm_mcp.call_tool(object(), name, args)
                self.assertTrue(r.get("isError"))
                self.assertIn("有限数值", r["content"][0]["text"])

    def test_config_rejects_nonfinite_json(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bad.json"
            p.write_text('{"default_timeout": NaN}', encoding="utf-8")
            with self.assertRaises(VMError):
                Config.load(p)

    def test_config_rejects_overflow_number_literal(self):
        # 1e400 是合法 JSON 数字字面量，parse_constant 拦不住，json.loads 得到 inf。
        # 必须在 Config.load 层拦掉，否则 inf 流到 apply_config_defaults 会崩。
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "big.json"
            p.write_text('{"vmx": "x.vmx", "mcp_max_text": 1e400}', encoding="utf-8")
            with self.assertRaises(VMError):
                Config.load(p)

    def test_apply_defaults_survives_direct_infinite_max_text(self):
        # 直接构造 Config（绕过 load）时，apply_config_defaults 也不该刷 OverflowError。
        orig = vm_mcp.MAX_TEXT
        try:
            cfg = Config({"mcp_max_text": float("inf")})
            vm_mcp.apply_config_defaults(cfg)  # 不应抛异常
            self.assertGreaterEqual(vm_mcp.MAX_TEXT, 200)
        finally:
            vm_mcp.MAX_TEXT = orig

    def test_vm_run_rejects_nonfinite_timeout_from_core(self):
        vm = VM.__new__(VM)
        with self.assertRaises(VMError):
            vm.run("1", timeout=float("nan"))

    def test_http_path_gets_leading_slash(self):
        cfg = {"http": {"host": "127.0.0.1", "port": 8080, "path": "vmmcp/"}}
        h = VM.http_config(cfg)
        self.assertEqual(h["path"], "/vmmcp/")
        cfg["http"]["path"] = 123
        with self.assertRaises(VMError):
            VM.http_config(cfg)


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

    def test_cli_rejects_nan_timeout(self):
        r = subprocess.run([sys.executable, str(ROOT / "vmctl.py"), "run", "--cmd", "whoami",
                            "--timeout", "nan"],
                           capture_output=True, text=True, cwd=str(ROOT))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("有限数值", r.stderr)


class TestOptimizations(unittest.TestCase):
    """本轮优化：打包脱敏、布尔解析、硬件参数透传、update 零值保护。"""

    def test_packaging_excludes_real_config(self):
        import tomllib
        with open(ROOT / "pyproject.toml", "rb") as f:
            d = tomllib.load(f)
        patterns = d["tool"]["setuptools"]["package-data"]["*"]
        self.assertNotIn("config.json", patterns, "真实 config.json 含凭据，不得打包")
        self.assertIn("config.example.json", patterns)

    def test_as_bool_strings(self):
        from vmcore import _as_bool
        for v in ("false", "0", "no", "off", "disabled", "False", " 0 "):
            self.assertIs(_as_bool(v), False, v)
        for v in ("true", "1", "yes", "on", "True"):
            self.assertIs(_as_bool(v), True, v)
        self.assertIs(_as_bool(None), True)      # 缺省保持原行为
        self.assertIs(_as_bool(""), True)
        self.assertIs(_as_bool(0), False)
        self.assertIs(_as_bool(1), True)

    def test_vm_update_rejects_zero_and_empty(self):
        r = vmware_ext.VMwareRest(username="u", password="p").vm_update("X", cpu=0)
        self.assertFalse(r["ok"])
        self.assertIn("CPU", r["error"])
        r = vmware_ext.VMwareRest(username="u", password="p").vm_update("X")
        self.assertFalse(r["ok"])
        self.assertIn("至少一个", r["error"])

    def test_call_tool_vm_rest_update_zero_is_none(self):
        # 通过 mock rest_action 捕获传给下层的 cpu/memory_mb，确认 0 被转 None
        vm = VM.__new__(VM)
        seen = {}
        def fake_rest(group, action, **kw):
            seen.update(kw)
            return {"ok": True, "data": None}
        vm.rest_action = fake_rest
        r = vm_mcp.call_tool(vm, "vm_rest", {
            "group": "vm", "action": "update", "vm_id": "X",
            "cpu": 0, "memory_mb": 0, "confirm": True})
        self.assertNotIn('"preview": true', r["content"][0]["text"])
        self.assertIsNone(seen.get("cpu"))
        self.assertIsNone(seen.get("memory_mb"))

    def test_call_tool_hardware_passes_all_params(self):
        # 全量透传：自定义新参数应到达 vm.hardware，而不是被白名单丢弃
        vm = VM.__new__(VM)
        seen = {}
        def fake_hw(group, action, **kw):
            seen.update(kw)
            return {"ok": True, "data": {}}
        vm.hardware = fake_hw
        vm_mcp.call_tool(vm, "vm_hardware", {
            "group": "nic", "action": "connect", "label": "ethernet0",
            "value": "bridged", "confirm": True})
        self.assertEqual(seen.get("label"), "ethernet0")
        self.assertEqual(seen.get("value"), "bridged")
        # confirm 现在必须下沉到 core，防止绕过 MCP/CLI 直接调 VM.hardware
        self.assertIs(seen.get("confirm"), True)


class TestHardening(unittest.TestCase):
    """本轮加固：确认闸门大小写、脱敏模板、扫描深度、探测不拉起。"""

    def test_config_example_exists_and_sanitized(self):
        p = ROOT / "config.example.json"
        self.assertTrue(p.is_file(), "pyproject 打包了 config.example.json，文件必须存在")
        d = json.loads(p.read_text(encoding="utf-8-sig"))
        # 模板里不得含真实密码/token
        self.assertEqual(d.get("vnc", {}).get("password", ""), "")
        self.assertEqual(d.get("guest", {}).get("password", ""), "")
        self.assertEqual(d.get("http", {}).get("token", ""), "")
        self.assertIn("_ENV", d, "模板应说明可用环境变量")
        # 三组 MCP 转发配置都已在代码中实现，模板必须同步给出（否则复制后无据可依）。
        for key, required in (
            ("mcp_tunnel", ("target_host", "target_port", "listen_port", "local_port")),
            ("x64dbg_bridge", ("bridge_port", "python", "module", "remote_dir")),
            ("httpdbg_bridge", ("bridge_port", "python", "command", "cmd_args", "remote_dir")),
        ):
            self.assertIn(key, d, f"config.example.json 缺少 {key} 配置段")
            for k in required:
                self.assertIn(k, d[key], f"{key} 缺少字段 {k}")
        # 模板里 httpdbg 的 exe 路径留空（自动从 share 推导），不得写死本机路径。
        self.assertEqual(d["httpdbg_bridge"].get("command", ""), "")

    def test_confirm_gate_case_insensitive_rest_delete(self):
        seen = {}
        vm = VM.__new__(VM)
        def fake_rest(group, action, **kw):
            seen["called"] = True
            return {"ok": True, "data": None}
        vm.rest_action = fake_rest
        # 大写 DELETE 也必须被闸门拦住（曾可绕过直接删除 VM）
        r = vm_mcp.call_tool(vm, "vm_rest", {
            "group": "vm", "action": "DELETE", "vm_id": "X"})
        self.assertIn('"preview": true', r["content"][0]["text"])
        self.assertNotIn("called", seen, "未确认的删除不得到达下层")

    def test_confirm_gate_case_insensitive_hw(self):
        vm = VM.__new__(VM)
        called = []
        vm.hardware = lambda *a, **k: called.append(a) or {"ok": True}
        r = vm_mcp.call_tool(vm, "vm_hardware", {
            "group": "chipset", "action": "CPU", "count": 4})
        self.assertIn('"preview": true', r["content"][0]["text"])
        self.assertEqual(called, [])
        # 大写 QUERY 是只读，不应被误拦
        r = vm_mcp.call_tool(vm, "vm_hardware", {
            "group": "chipset", "action": "QUERY"})
        self.assertEqual(len(called), 1)

    def test_capabilities_probe_no_autostart(self):
        # 能力探测传 autostart=False，连不上立即返回，不该调用 maybe_start_vmrest
        orig = vmware_ext.maybe_start_vmrest
        called = []
        vmware_ext.maybe_start_vmrest = lambda *a, **k: called.append(1) or {"ok": False}
        try:
            import urllib.request, urllib.error
            orig_open = urllib.request.urlopen
            def boom(req, timeout=None):
                raise urllib.error.URLError("refused")
            urllib.request.urlopen = boom
            try:
                r = vmware_ext.VMwareRest().request("GET", "/vms", autostart=False)
            finally:
                urllib.request.urlopen = orig_open
            self.assertFalse(r["ok"])
            self.assertEqual(called, [], "探测模式不得触发自动拉起")
        finally:
            vmware_ext.maybe_start_vmrest = orig

    def test_vmlist_scan_depth_limited(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            deep = root / "a" / "b" / "c" / "d"
            deep.mkdir(parents=True)
            (deep / "Deep.vmx").write_text("", encoding="utf-8")
            shallow = root / "a" / "Shallow.vmx"
            shallow.write_text("", encoding="utf-8")
            vm = VM.__new__(VM)
            vm.cfg = {"vmx": "", "vm_roots": [str(root)]}
            vm.verbose = False
            vm._vmrun = lambda *a, **k: (0, "")
            vm.rest = lambda: type("R", (), {"vm_list": lambda self: {"ok": False}})()
            out = vm.vm_list("vmx")
            names = [v["name"] for v in out["vms"]]
            self.assertIn("Shallow", names)
            self.assertNotIn("Deep", names, "超过深度 3 的 vmx 不应被扫描到")

    def test_mcp_disconnect_no_stacktrace(self):
        # 客户端读到 initialize 响应就关闭 stdin：服务端应干净退出，stderr 无 Traceback
        p = subprocess.Popen(
            [sys.executable, str(ROOT / "vm_mcp.py")],
            cwd=str(ROOT), env=_mcp_test_env(),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1)
        msg = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
               "params": {"protocolVersion": "2024-11-05"}}
        p.stdin.write(json.dumps(msg) + "\n")
        p.stdin.flush()
        p.stdout.readline()  # 读走响应
        p.stdin.close()
        try:
            p.wait(timeout=5)
        except Exception:
            p.kill()
            self.fail("客户端断开后服务端未及时退出")
        err = p.stderr.read()
        p.stdout.close()
        p.stderr.close()
        self.assertNotIn("Traceback", err, f"断开时不应刷栈：{err[:500]}")


class TestPathSafety(unittest.TestCase):
    """put/submit 的 name 不得逃出共享目录（安全回归）。"""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        td = Path(self._td.name)
        root = td / "share"
        for d in ("in", "run", "out", "debug"):
            (root / d).mkdir(parents=True)
        self.root = root
        vm = VM.__new__(VM)
        vm.cfg = {"share": {"host_root": str(root), "guest_root": "Z:\\D\\v"}, "vmx": ""}
        vm.share = vm.cfg["share"]
        vm.host_root = root
        vm.in_dir = root / "in"; vm.run_dir = root / "run"
        vm.out_dir = root / "out"; vm.debug_dir = root / "debug"
        vm.verbose = False; vm._published = {}; vm._power_cache = None
        self.vm = vm
        self.src = td / "src.txt"
        self.src.write_text("x", encoding="utf-8")

    def tearDown(self):
        self._td.cleanup()

    def test_put_rejects_traversal(self):
        for bad in ("../escape.txt", "..\\escape.txt", "C:/abs.txt",
                    "sub/file.txt", ".", "..", "a:b.txt"):
            with self.subTest(name=bad):
                with self.assertRaises(Exception):
                    self.vm.put(str(self.src), name=bad)
        # 确认没有写到 in/ 之外
        self.assertFalse((self.root / "escape.txt").is_file())

    def test_put_allows_simple_filename(self):
        r = self.vm.put(str(self.src), name="报告 v1.txt")
        self.assertEqual((self.root / "in" / "报告 v1.txt").name, "报告 v1.txt")

    def test_submit_rejects_traversal(self):
        for bad in ("../pwn", "C:/x", "a/b"):
            with self.subTest(name=bad):
                with self.assertRaises(Exception):
                    self.vm.submit("'x'", name=bad)
        self.assertFalse((self.root / "pwn.ps1").is_file())
        self.assertEqual(self.vm.submit("'x'", name="jgood"), "jgood")

    def test_submit_refuses_reusing_active_job(self):
        (self.root / "in" / "jactive.ps1").write_text("'old'", encoding="utf-8")
        (self.root / "out" / "jactive.txt").write_text("old output", encoding="utf-8")
        (self.root / "out" / "jactive.done").write_text("0", encoding="utf-8")
        with self.assertRaises(VMError):
            self.vm.submit("'new'", name="jactive")
        # 不能删旧结果，也不能覆盖仍在队列里的脚本
        self.assertEqual((self.root / "in" / "jactive.ps1").read_text(encoding="utf-8"), "'old'")
        self.assertEqual((self.root / "out" / "jactive.txt").read_text(encoding="utf-8"),
                         "old output")
        self.assertTrue((self.root / "out" / "jactive.done").is_file())

    def test_submit_publishes_atomically(self):
        script = "'原子发布完成'"
        job = self.vm.submit(script, name="jatomic")
        self.assertEqual(job, "jatomic")
        target = self.vm.in_dir / "jatomic.ps1"
        self.assertEqual(target.read_text(encoding="utf-8-sig"), script)
        # 临时文件要么被 replace 掉，要么失败时清理，绝不能留在 in/ 里
        self.assertEqual(list(self.vm.in_dir.glob("*.tmp")), [])

    def test_submit_failure_leaves_no_partial_script(self):
        original = os.replace
        try:
            os.replace = lambda a, b: (_ for _ in ()).throw(OSError("disk full"))
            with self.assertRaises(OSError):
                self.vm.submit("'x'", name="jfail")
        finally:
            os.replace = original
        self.assertFalse((self.vm.in_dir / "jfail.ps1").exists(),
                         "发布失败时不能留下不完整脚本供 agent 执行")
        self.assertEqual(list(self.vm.in_dir.glob("*.tmp")), [])

    def test_result_rejects_traversal(self):
        (self.root / "secret.txt").write_text("TOP-SECRET", encoding="utf-8")
        (self.root / "secret.done").write_text("0", encoding="utf-8")
        with self.assertRaises(Exception):
            self.vm.result("../secret")

    def test_rest_action_rejects_vm_id_injection(self):
        class Spy:
            def __getattr__(self, name):
                return lambda *a, **k: {"ok": True, "called": name}
        vm = VM.__new__(VM)
        vm.rest = lambda: Spy()  # 若校验失效会真的发出请求
        for bad in ("1/../network", "1?x=2", "1#frag", "..\\network"):
            with self.subTest(vm_id=bad):
                with self.assertRaises(Exception):
                    vm.rest_action("vm", "get", vm_id=bad)


class TestProtocolCompliance(unittest.TestCase):
    """本轮：JSON-RPC 通知语义 / name 类型 / 负数参数 / max_text 边界。"""

    def _call_raw(self, p, msg):
        p.stdin.write(json.dumps(msg) + "\n")
        p.stdin.flush()

    def test_notification_gets_no_response(self):
        # JSON-RPC 2.0: 任何无 id 的请求都是通知，服务端不得回应。
        p = subprocess.Popen(
            [sys.executable, str(ROOT / "vm_mcp.py")],
            cwd=str(ROOT), env=_mcp_test_env(),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1)
        try:
            # 先发一个通知（无 id），再发一个有 id 的 ping；若通知被错误回应，
            # 第一次 readline 读到的会是通知的响应（id=null）而不是 ping 的。
            self._call_raw(p, {"jsonrpc": "2.0", "method": "tools/list"})
            self._call_raw(p, {"jsonrpc": "2.0", "id": 77, "method": "ping"})
            line = p.stdout.readline()
            r = json.loads(line)
            self.assertEqual(r.get("id"), 77, f"通知不应产生响应，却读到：{line[:120]}")
        finally:
            p.stdin.close(); p.terminate()
            try: p.wait(timeout=3)
            except Exception: p.kill()
            p.stdout.close(); p.stderr.close()

    def test_vmerror_has_no_traceback(self):
        # 用真实构造的 VM，put 指向不存在的文件抛 VMError（业务错误），不应带 traceback
        vm = VM(Config.load(str(ROOT / "config.example.json")))
        r = vm_mcp.call_tool(vm, "vm_put", {"local_path": "Z:\\no\\such\\file.txt"})
        text = r["content"][0]["text"]
        self.assertIn("文件不存在", text)
        self.assertNotIn("Traceback", text, "业务错误不应泄漏堆栈")

    def test_non_string_tool_name_is_friendly(self):
        r = vm_mcp.call_tool(object(), ["x"], {})
        text = r["content"][0]["text"]
        self.assertIn("name", text)
        self.assertNotIn("Traceback", text)
        self.assertNotIn("unhashable", text)

    def test_negative_numeric_args_rejected(self):
        cases = [
            ("vm_history", {"limit": -1}, "limit"),
            ("vm_result", {"job": "j1", "head": -5}, "head"),
            ("vm_click", {"x": -10, "y": 5}, "x"),
            ("vm_clean", {"hours": -2}, "hours"),
        ]
        for name, args, key in cases:
            with self.subTest(name=name):
                r = vm_mcp.call_tool(VM.__new__(VM), name, args)
                text = r["content"][0]["text"]
                self.assertIn(key, text, text)
                self.assertIn("负数", text)

    def test_config_max_text_lower_bound(self):
        orig = vm_mcp.MAX_TEXT
        try:
            vm_mcp.apply_config_defaults({"mcp_max_text": -1})
            self.assertGreaterEqual(vm_mcp.MAX_TEXT, 200)
            clipped = vm_mcp._clip("x" * 1000)
            self.assertIn("中间省略", clipped)
            self.assertNotIn("省略 -", clipped)
        finally:
            vm_mcp.MAX_TEXT = orig

    def test_clip_omitted_count_matches(self):
        orig = vm_mcp.MAX_TEXT
        try:
            vm_mcp.MAX_TEXT = 200  # _clip 有 200 下限
            text = "A" * 140 + "\\" + "B" * 200
            out = vm_mcp._clip(text, job="j1")
            m = re.search(r"中间省略 (\d+) 字符，原文共 (\d+) 字符", out)
            self.assertIsNotNone(m)
            # 实际保留 = len(text) - 省略数；hint 里的两个数应自洽
            self.assertGreater(int(m.group(1)), 0)
            self.assertEqual(int(m.group(2)), len(text))
        finally:
            vm_mcp.MAX_TEXT = orig


class TestRestIdempotency(unittest.TestCase):
    """写操作在结果未知时不得自动重试；只读/明确未送达的重试必须保留。"""

    def setUp(self):
        import urllib.request
        self._orig_urlopen = urllib.request.urlopen
        self._orig_start = vmware_ext.maybe_start_vmrest
        vmware_ext.maybe_start_vmrest = lambda port, timeout=6.0: {
            "ok": True, "message": "started"}
        self.calls = []

    def tearDown(self):
        import urllib.request
        urllib.request.urlopen = self._orig_urlopen
        vmware_ext.maybe_start_vmrest = self._orig_start

    def _install_flaky(self, first_error):
        import urllib.request
        class Resp:
            status = 201
            def read(self): return b'{"ok": true}'
            def __enter__(self): return self
            def __exit__(self, *a): return False
        def flaky(req, timeout=None):
            self.calls.append((req.get_method(), req.full_url))
            if len(self.calls) == 1:
                raise first_error
            return Resp()
        urllib.request.urlopen = flaky

    def test_post_timeout_not_retried(self):
        self._install_flaky(TimeoutError("timed out"))
        out = vmware_ext.VMwareRest(username="u", password="p").vm_clone("X", "dup")
        self.assertEqual(len(self.calls), 1, "克隆超时后重试会创建第二台 VM")
        self.assertFalse(out["ok"])
        self.assertTrue(out.get("retry_skipped"))
        self.assertIn("核实实际状态", out["error"])

    def test_post_connection_refused_still_retried(self):
        import urllib.error
        self._install_flaky(urllib.error.URLError("connection refused"))
        out = vmware_ext.VMwareRest(username="u", password="p").vm_clone("X", "dup")
        self.assertEqual(len(self.calls), 2, "请求明确没送达时重试是安全的")
        self.assertTrue(out["ok"], out.get("error"))

    def test_get_timeout_still_retried(self):
        self._install_flaky(TimeoutError("timed out"))
        out = vmware_ext.VMwareRest(username="u", password="p").vm_list()
        self.assertEqual(len(self.calls), 2, "GET 幂等，超时可安全重试")
        self.assertTrue(out["ok"], out.get("error"))

    def test_rest_path_injection_blocked(self):
        self._install_flaky(TimeoutError("timed out"))
        r = vmware_ext.VMwareRest(username="u", password="p")
        for bad in ("/vms/../network", "/vms/1?x=2", "/vms/1#frag", "/vms/1\\x"):
            with self.subTest(path=bad):
                out = r.request("GET", bad)
                self.assertFalse(out["ok"])
                self.assertIn("非法 REST 路径", out["error"])
        self.assertEqual(self.calls, [], "非法路径绝不能触发真实请求")


class TestSetupToolsReport(unittest.TestCase):
    """setup_tools 只能认本次运行新写的报告，参数必须转义 PowerShell 单引号。"""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        root = Path(self._td.name)
        vm = VM.__new__(VM)
        vm.host_root = root
        vm.share = {"guest_root": r"Z:\D\v",
                    "guest_root_unc": r"\\vmware-host\Shared Folders\D\v"}
        vm.cfg = {}; vm.verbose = False; vm._published = {}
        vm.ensure_layout = lambda: None
        vm.direct_available = lambda: True
        self.vm = vm
        self.report = root / "tools_report.json"

    def tearDown(self):
        self._td.cleanup()

    def test_stale_report_is_ignored(self):
        self.report.write_text(json.dumps({"ok": True, "tool_count": 99,
                                           "verified": "stale"}), encoding="utf-8-sig")
        self.vm._run_guest_file = lambda name, args="", timeout=90: {"ok": True, "output": ""}
        r = self.vm.setup_tools(action="verify")
        self.assertTrue(r.get("stale_report"))
        self.assertNotIn("tool_count", r, "旧报告的统计不能冒充本次 verify 结果")
        self.assertNotIn("verified", r)

    def test_fresh_report_is_loaded(self):
        def fake(name, args="", timeout=90):
            self.report.write_text(json.dumps({"ok": True, "tool_count": 12}),
                                   encoding="utf-8-sig")
            return {"ok": True, "output": ""}
        self.vm._run_guest_file = fake
        r = self.vm.setup_tools(action="setup")
        self.assertEqual(r.get("tool_count"), 12)
        self.assertNotIn("stale_report", r)

    def test_ps_literal_escapes_single_quotes(self):
        self.assertEqual(VM._ps_literal("O'Brien"), "'O''Brien'")
        seen = {}
        def fake(name, args="", timeout=90):
            seen["args"] = args
            return {"ok": True, "output": ""}
        self.vm._run_guest_file = fake
        self.vm.setup_tools(tools_relative="O'Brien/Tools", launcher_name="工具's")
        self.assertIn("'O''Brien/Tools'", seen["args"])
        self.assertIn("'工具''s'", seen["args"])


class TestBatchStopOnError(unittest.TestCase):
    """stop_on_error 必须真的在第二处失败时停下，并保留失败命令的信息。"""

    def setUp(self):
        vm = VM.__new__(VM)
        vm.cfg = {}; vm.verbose = False
        self.script = None
        def fake_run(script, timeout=None):
            self.script = script
            # 标记每批随机，测试替身必须从生成的脚本里取，不能写死。
            m = re.search(r"__VM_BATCH_SPLIT_[0-9a-f]+__", script).group(0)
            stop = re.search(r"__VM_BATCH_STOP_[0-9a-f]+__", script)
            stop = stop.group(0) if stop else ""
            return {"ok": False, "exit_code": 1, "job": "jtest", "mode": "agent",
                    "elapsed": 0.1,
                    "output": (f"=== job: jtest ===\n{m}0\nfirst ok\n{m}1\n"
                               f"boom\nERROR: {stop}\n=== exit: 1 ===")}
        vm.run = fake_run
        self.vm = vm

    def test_generated_script_stops_after_failure(self):
        self.vm.batch(["cmd0", "cmd1", "cmd2"], stop_on_error=True)
        # 不能只靠 $?：管道后它可能误判；必须同时取 LASTEXITCODE。
        self.assertIn("$global:LASTEXITCODE = $null", self.script)
        self.assertIn("$__vmstate = $?; $__vmcode = $global:LASTEXITCODE", self.script)
        self.assertIn("[int]$__vmcode -ne 0", self.script)
        self.assertRegex(self.script, r"__VM_BATCH_STOP_[0-9a-f]+__")
        # 重置必须发生在每条命令之前，否则会把命令的真实退出码抹掉。
        self.assertLess(self.script.index("$global:LASTEXITCODE = $null"),
                        self.script.index("cmd0"))

    def test_results_keep_failing_command(self):
        r = self.vm.batch(["cmd0", "cmd1", "cmd2"], stop_on_error=True)
        self.assertEqual(r["count"], 2, "应保留到失败命令为止")
        self.assertEqual(r["results"][-1]["command"], "cmd1")
        self.assertTrue(r["results"][0]["ok"])
        self.assertFalse(r["results"][-1]["ok"])
        self.assertFalse(r["ok"])
        self.assertIn("boom", r["results"][-1]["output"])

    def test_without_stop_on_error_keeps_all(self):
        r = self.vm.batch(["cmd0", "cmd1", "cmd2"])
        self.assertEqual(r["count"], 3)


class TestHttpChannelSafety(unittest.TestCase):
    """HTTP token 不得出现在 MCP/CLI 响应里；配置错误给友好提示。"""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        root = Path(self._td.name)
        vm = VM.__new__(VM)
        vm.host_root = root
        vm.cfg = {}
        vm.share = {"guest_root": "Z:\\D\\v"}
        vm.verbose = False
        vm._published = {}
        vm.ensure_layout = lambda: None
        self.vm = vm

    def tearDown(self):
        self._td.cleanup()

    def test_status_redacts_token(self):
        vm = self.vm
        vm.http_config = lambda cfg: {"host": "192.168.1.9", "port": 8080,
                                      "path": "/vmmcp/", "token": "SUPER-SECRET-TOKEN",
                                      "timeout": 20}
        vm.http_alive = lambda: True
        r = vm_mcp.call_tool(vm, "vm_http", {"action": "status"})
        text = r["content"][0]["text"]
        self.assertNotIn("SUPER-SECRET-TOKEN", text)
        self.assertIn('"token_set": true', text)
        self.assertIn('"host": "192.168.1.9"', text)

    def test_install_result_redacts_token(self):
        vm = self.vm
        vm.direct_available = lambda: True
        vm.http_config = lambda cfg: {"host": "192.168.1.9", "port": 8080,
                                      "path": "/vmmcp/", "token": "SUPER-SECRET-TOKEN",
                                      "timeout": 20}
        vm._vmrun_direct = lambda cmd, timeout=90: (0, "ok")
        r = vm.http_install()
        self.assertNotIn("SUPER-SECRET-TOKEN", json.dumps(r))
        self.assertTrue(r.get("token_set"))
        self.assertNotIn("token", r["config"])
        # 但客户机安装脚本仍能从共享盘读到真 token
        cfg_file = vm.host_root / "http_config.json"
        self.assertEqual(json.loads(cfg_file.read_text(encoding="utf-8"))["token"],
                         "SUPER-SECRET-TOKEN")
        self.assertEqual(list(vm.host_root.glob("*.tmp")), [])

    def test_install_config_uses_custom_runner_path(self):
        vm = self.vm
        vm.share = {"guest_root": "Z:\\D\\v",
                    "guest_root_unc": "\\\\vmware-host\\Shared Folders\\Custom"}
        vm.direct_available = lambda: True
        vm.http_config = lambda cfg: {"host": "192.168.1.9", "port": 8080,
                                      "path": "/vmmcp/", "token": "tok",
                                      "timeout": 20}
        vm._vmrun_direct = lambda cmd, timeout=90: (0, "ok")
        vm.http_install()
        cfg = json.loads((vm.host_root / "http_config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["runner_path"],
                         "\\\\vmware-host\\Shared Folders\\Custom\\r.ps1")
        # 客户机安装脚本要读取该字段，且 token 必须加引号（含空格时不能被拆参数）
        src = (ROOT / "guest" / "http_install.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("$cfg.runner_path", src)
        self.assertIn("' -Token \"'", src)

    def test_unc_path_single_quote_escaped_in_direct_commands(self):
        # 可配置 UNC 路径含单引号时，拼进 & '...' 会被提前闭合。
        # direct_trigger / http_install / _run_guest_file 三处都须走 _ps_literal。
        vm = self.vm
        unc = "\\\\vmware-host\\Shared Folders\\it's share"
        vm.share = {"guest_root": "Z:\\D\\v", "guest_root_unc": unc}
        vm.direct_available = lambda: True
        captured = []

        def capture(cmd, timeout=90):
            captured.append(cmd)
            return 0, "ok"

        vm._vmrun_direct = capture
        vm.direct_trigger()
        vm._run_guest_file("relax_security.ps1")
        vm.http_config = lambda cfg: {"host": "192.168.1.9", "port": 8080,
                                      "path": "/vmmcp/", "token": "tok", "timeout": 20}
        vm.http_install()
        self.assertEqual(len(captured), 3)
        for cmd in captured:
            self.assertIn("it''s share", cmd, cmd)      # 转义后的形式
            self.assertNotIn("it's share", cmd)          # 裸单引号不应残留

    def test_invalid_config_is_vmerror(self):
        for bad in ({"port": "abc"}, {"port": 70000}, {"timeout": 0}, {"timeout": "x"}):
            with self.subTest(bad=bad):
                cfg = {"http": {"host": "192.168.1.9", **bad}}
                with self.assertRaises(VMError):
                    VM.http_config(cfg)

    def test_atomic_write_helper(self):
        target = self.vm.host_root / "atomic.txt"
        VM._write_text_atomic(target, "内容", encoding="utf-8")
        self.assertEqual(target.read_text(encoding="utf-8"), "内容")
        self.assertEqual(list(self.vm.host_root.glob("*.tmp")), [])


class TestRoundEleven(unittest.TestCase):
    """第十一轮：配置默认值校验、清理闸门、脚本原子发布。"""

    def test_config_defaults_validate_before_injection(self):
        import contextlib
        import io
        t_run = next(x for x in vm_mcp.TOOLS
                     if x["name"] == "vm_run")["inputSchema"]["properties"]["timeout"]
        t_type = next(x for x in vm_mcp.TOOLS
                      if x["name"] == "vm_type")["inputSchema"]["properties"]["delay"]
        orig = (t_run["default"], t_type["default"])
        try:
            with contextlib.redirect_stderr(io.StringIO()) as err:
                vm_mcp.apply_config_defaults({"default_timeout": -5, "type_delay": "fast"})
            self.assertEqual(t_run["default"], orig[0], "负数不应污染 schema default")
            self.assertEqual(t_type["default"], orig[1], "字符串不应污染数值 schema default")
            self.assertIn("default_timeout", err.getvalue())
            self.assertIn("type_delay", err.getvalue())
            with contextlib.redirect_stderr(io.StringIO()):
                vm_mcp.apply_config_defaults({"default_timeout": 77, "type_delay": 0.03})
            self.assertEqual(t_run["default"], 77)
            self.assertEqual(t_type["default"], 0.03)
            with contextlib.redirect_stderr(io.StringIO()):
                vm_mcp.apply_config_defaults({"default_timeout": float("nan")})
            self.assertEqual(t_run["default"], 77, "NaN 不应被注入")
        finally:
            with contextlib.redirect_stderr(io.StringIO()):
                vm_mcp.apply_config_defaults({"default_timeout": orig[0],
                                              "type_delay": orig[1]})

    def test_vm_clean_preview_gate(self):
        vm = VM.__new__(VM)
        calls = []
        def fake_clean(**kw):
            calls.append(kw)
            return {"ok": True, "removed": 0, "files": [], "hint": ""}
        vm.clean = fake_clean
        r = vm_mcp.call_tool(vm, "vm_clean", {"dry_run": False})
        data = json.loads(r["content"][0]["text"])
        self.assertTrue(data.get("preview"))
        self.assertIn("confirm=true", data["message"])
        self.assertEqual(calls, [], "预览阶段不得真的删除")
        # dry_run 是只读清单，不该被闸门挡住
        vm_mcp.call_tool(vm, "vm_clean", {"dry_run": True})
        self.assertEqual(calls[-1]["dry_run"], True)
        # 显式确认后执行真正删除
        vm_mcp.call_tool(vm, "vm_clean", {"confirm": True})
        self.assertEqual(calls[-1]["dry_run"], False)

    def test_guest_scripts_published_atomically(self):
        import vmcore
        with tempfile.TemporaryDirectory() as td:
            guest = Path(td) / "guest"
            guest.mkdir()
            (guest / "r.ps1").write_text("# 中文注释\nWrite-Output 'ok'\n", encoding="utf-8")
            (guest / "a.cmd").write_text("@echo off\n", encoding="utf-8")
            root = Path(td) / "share"
            orig = vmcore.GUEST_SRC
            try:
                vmcore.GUEST_SRC = guest
                vm = VM.__new__(VM)
                vm.host_root = root
                vm.in_dir, vm.run_dir = root / "in", root / "run"
                vm.out_dir, vm.debug_dir = root / "out", root / "debug"
                vm.verbose, vm._published = False, {}
                vm.ensure_layout()
                ps = (root / "r.ps1").read_bytes()
                self.assertTrue(ps.startswith(b"\xef\xbb\xbf"), "ps1 必须带 BOM")
                self.assertIn("中文注释".encode("utf-8"), ps)
                self.assertEqual((root / "a.cmd").read_bytes()[:1], b"@", "cmd 不得加 BOM")
                self.assertEqual(list(root.glob("*.tmp")), [], "不得残留临时文件")
            finally:
                vmcore.GUEST_SRC = orig


class TestRoundTwelve(unittest.TestCase):
    """第十二轮：子进程超时、配置解析错误、CLI 数值边界。"""

    def test_vmrun_timeout_is_friendly(self):
        import subprocess
        import vmcore
        from unittest.mock import patch
        vm = VM.__new__(VM)
        with patch.object(vmcore, "VMRUN", ROOT / "vmcore.py"), \
             patch.object(subprocess, "run",
                          side_effect=subprocess.TimeoutExpired("vmrun", 180)):
            rc, out = vm._vmrun("list")
        self.assertEqual(rc, -1)
        self.assertIn("超时", out)
        self.assertIn("list", out)

    def test_malformed_config_raises_vmerror(self):
        with tempfile.TemporaryDirectory() as td:
            for content in ("[1, 2]", "{bad json"):
                with self.subTest(content=content):
                    p = Path(td) / "cfg.json"
                    p.write_text(content, encoding="utf-8")
                    with self.assertRaises(VMError) as cm:
                        Config.load(p)
                    self.assertIn("配置文件", str(cm.exception))

    def test_cli_rejects_negative_numbers(self):
        import contextlib
        import io
        import vmctl
        for argv in (["history", "-n", "-1"],
                     ["result", "j", "--tail", "-3"],
                     ["clean", "--hours", "-1"]):
            with self.subTest(argv=argv):
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    rc = vmctl.main(argv)
                self.assertEqual(rc, 2)
                self.assertIn("不能为负数", err.getvalue())


class TestRoundThirteen(unittest.TestCase):
    """第十三轮：环境变量原值、并行批预算、随机分隔标记。"""

    def test_env_override_is_verbatim(self):
        import os
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "cfg.json"
            p.write_text(json.dumps({"guest": {"password": "${VM_TEST_X}"}}),
                         encoding="utf-8")
            with patch.dict(os.environ, {"VM_TEST_X": "EXPANDED"}):
                self.assertEqual(Config.load(p)["guest"]["password"], "EXPANDED",
                                 "config.json 里的占位符仍应展开")
            with patch.dict(os.environ, {"VM_TEST_X": "EXPANDED",
                                         "VM_GUEST_PASSWORD": "pw-${VM_TEST_X}"}):
                self.assertEqual(Config.load(p)["guest"]["password"], "pw-${VM_TEST_X}",
                                 "环境变量提供的密码必须原样使用")

    def test_parallel_batch_respects_total_budget(self):
        import vmcore
        from unittest.mock import patch
        vm = VM.__new__(VM)
        vm.cfg = {"prefer_direct": False}
        vm.verbose = False
        vm.ensure_layout = lambda: None
        vm.direct_available = lambda: False
        vm.agent_alive = lambda: True
        clock = [0.0]
        waits = []
        vm.submit = lambda script, name=None: "j" + str(len(waits))
        def fake_wait(job, timeout):
            waits.append(timeout)
            clock[0] += timeout  # 模拟每条都等满窗口
            return None
        vm.wait = fake_wait
        with patch.object(vmcore.time, "time", lambda: clock[0]):
            r = vm.batch(["a", "b", "c"], timeout=10, parallel=True)
        self.assertEqual(waits, [8, 2], "第三条不应再分配新预算")
        self.assertEqual(r["count"], 3)
        self.assertIn("总预算已用尽", r["results"][-1]["output"])

    def test_batch_markers_are_random_per_call(self):
        scripts = []
        vm = VM.__new__(VM)
        vm.cfg = {}
        vm.verbose = False
        def fake_run(script, timeout=None):
            scripts.append(script)
            return {"ok": True, "exit_code": 0, "job": "j", "mode": "agent",
                    "elapsed": 0.1, "output": "plain output"}
        vm.run = fake_run
        vm.batch(["x"])
        vm.batch(["x"])
        a = re.search(r"__VM_BATCH_SPLIT_[0-9a-f]+__", scripts[0]).group(0)
        b = re.search(r"__VM_BATCH_SPLIT_[0-9a-f]+__", scripts[1]).group(0)
        self.assertNotEqual(a, b, "固定标记可能被用户脚本输出伪造")


class TestResultAndYamlEdge(unittest.TestCase):
    """result 截断边界 / YAML 前导零 回归。"""

    def _vm(self, td):
        root = Path(td) / "share"
        for d in ("in", "run", "out", "debug"):
            (root / d).mkdir(parents=True)
        vm = VM.__new__(VM)
        vm.cfg = {"share": {"host_root": str(root), "guest_root": "Z:\\v"}, "vmx": ""}
        vm.share = vm.cfg["share"]
        vm.host_root = root
        vm.in_dir = root / "in"
        vm.run_dir = root / "run"
        vm.out_dir = root / "out"
        vm.debug_dir = root / "debug"
        vm.verbose = False
        vm._published = {}
        return vm, root

    def test_result_head_tail_overlap_returns_full(self):
        with tempfile.TemporaryDirectory() as td:
            vm, root = self._vm(td)
            (root / "out" / "j1.done").write_text("0", encoding="utf-8")
            (root / "out" / "j1.txt").write_text("ABCDEFGHIJ", encoding="utf-8")
            r = vm.result("j1", head=8, tail=8)
            self.assertEqual(r["output"], "ABCDEFGHIJ", "head+tail 覆盖全文时不应重复输出")
            self.assertFalse(r["truncated"])
            self.assertEqual(r["total_chars"], 10)

    def test_result_tail_only_truncates_correctly(self):
        with tempfile.TemporaryDirectory() as td:
            vm, root = self._vm(td)
            (root / "out" / "j2.done").write_text("0", encoding="utf-8")
            (root / "out" / "j2.txt").write_text("0123456789", encoding="utf-8")
            r = vm.result("j2", tail=3)
            self.assertEqual(r["output"], "789")
            self.assertTrue(r["truncated"])
            self.assertEqual(r["total_chars"], 10)

    def test_yaml_leading_zero_kept_as_string(self):
        self.assertEqual(vmware_ext.parse_vmcli_yaml("count: 007"), {"count": "007"})
        self.assertEqual(vmware_ext.parse_vmcli_yaml("n: 0"), {"n": 0})
        self.assertEqual(vmware_ext.parse_vmcli_yaml("n: -5"), {"n": -5})
        self.assertEqual(vmware_ext.parse_vmcli_yaml("v: 1.50"), {"v": 1.5})

    def test_history_fullwidth_exit_code_not_coerced(self):
        # isdigit() 对全角数字也返回 True；history() 不应把 '１２' 静默转成 12
        with tempfile.TemporaryDirectory() as td:
            vm, root = self._vm(td)
            (root / "out" / "fullwidth.done").write_text("１２", encoding="utf-8")
            (root / "out" / "arabic.done").write_text("٥", encoding="utf-8")
            (root / "out" / "normal.done").write_text("-12", encoding="utf-8")
            r = vm.history(limit=10)
            by_job = {i["job"]: i["exit_code"] for i in r["items"]}
            self.assertEqual(by_job["fullwidth"], "１２")
            self.assertEqual(by_job["arabic"], "٥")
            self.assertEqual(by_job["normal"], -12)

    def test_history_streams_large_log(self):
        # 大日志仍能正确摘要、不会因读取方式变化而丢行或 OOM
        with tempfile.TemporaryDirectory() as td:
            vm, root = self._vm(td)
            (root / "out" / "big.done").write_text("0", encoding="utf-8")
            (root / "out" / "big.txt").write_text(
                "=== job: big ===\nfirst line\nsecond line\n" + "x" * 20000,
                encoding="utf-8")
            r = vm.history(limit=5)
            item = next(i for i in r["items"] if i["job"] == "big")
            self.assertEqual(item["preview"], "first line / second line")


class TestRestPathParams(unittest.TestCase):
    """REST 路径参数注入防护：folder_id / vmnet / protocol。"""

    def _vm(self):
        vm = VM.__new__(VM)
        vm.cfg = {}
        vm.verbose = False
        return vm

    def test_folder_id_rejects_slash(self):
        vm = self._vm()
        with self.assertRaises(VMError):
            vm.rest_action("folder", "delete", vm_id="vm-1", folder_id="a/b", confirm=True)
        with self.assertRaises(VMError):
            vm.rest_action("folder", "delete", vm_id="vm-1", folder_id="..", confirm=True)

    def test_vmnet_rejects_slash(self):
        vm = self._vm()
        with self.assertRaises(VMError):
            vm.rest_action("portforward", "list", vmnet="vmnet8/x")

    def test_protocol_restricted_to_tcp_udp(self):
        vm = self._vm()
        with self.assertRaises(VMError):
            vm.rest_action("portforward", "delete", vmnet="vmnet8",
                           protocol="tcp/x", port=80, confirm=True)
        with self.assertRaises(VMError):
            vm.rest_action("portforward", "delete", vmnet="vmnet8",
                           protocol="icmp", port=80, confirm=True)

    def test_protocol_case_normalized(self):
        vm = self._vm()
        seen = {}
        vm.rest = lambda: _FakeRest(seen)
        vm.rest_action("portforward", "delete", vmnet="vmnet8",
                       protocol="TCP", port=80, confirm=True)
        self.assertEqual(seen["protocol"], "tcp")


class _FakeRest:
    def __init__(self, seen): self.seen = seen
    def portforward_delete(self, vmnet, protocol, port):
        self.seen.update(vmnet=vmnet, protocol=protocol, port=port)
        return {"ok": True}


class TestHardwarePositiveValues(unittest.TestCase):
    """硬件设置的正数校验：0/负数不得透传给 vmcli。"""

    def _vm(self):
        vm = VM.__new__(VM)
        vm.cfg = {}
        vm.verbose = False
        return vm

    def test_cpu_rejects_zero_and_negative(self):
        vm = self._vm()
        for bad in (0, -4, "abc", None):
            with self.subTest(v=bad):
                with self.assertRaises(VMError):
                    vm.hardware("chipset", "cpu", count=bad)

    def test_memory_cores_threads_size(self):
        vm = self._vm()
        cases = [("chipset", "memory", "size_mb"), ("chipset", "cores", "cores"),
                 ("chipset", "threads", "threads"), ("disk", "create", "size_gb"),
                 ("disk", "extend", "size_gb")]
        for g, a, key in cases:
            with self.subTest(g=g, a=a):
                with self.assertRaises(VMError):
                    vm.hardware(g, a, **{key: 0})

    def test_valid_positive_passes_and_query_unaffected(self):
        vm = self._vm()
        calls = []
        class FakeCli:
            def chipset_set_cpu(self, n): calls.append(("cpu", n)); return {"ok": True}
            def chipset_query(self): calls.append(("query",)); return {"ok": True}
        from unittest import mock
        with mock.patch.object(VM, "vmcli", lambda self, vmx=None: FakeCli()):
            r = vm.hardware("chipset", "cpu", count=2, confirm=True)
            self.assertTrue(r["ok"])
            self.assertEqual(calls[-1], ("cpu", 2))
            vm.hardware("chipset", "query")  # query 无数值参数，不受影响
            self.assertEqual(calls[-1], ("query",))


class TestNumericCaps(unittest.TestCase):
    """delay/timeout 上限：防止超大值让 MCP/CLI 进程长时间无响应。"""

    def test_call_tool_rejects_huge_delay(self):
        vm = VM.__new__(VM); vm.cfg = {}; vm.verbose = False
        r = vm_mcp.call_tool(vm, "vm_type", {"text": "hi", "delay": 1e9})
        t = r["content"][0]["text"]
        self.assertIn("不能超过 10", t)
        self.assertNotIn("Traceback", t)

    def test_call_tool_rejects_huge_timeout(self):
        vm = VM.__new__(VM); vm.cfg = {}; vm.verbose = False
        r = vm_mcp.call_tool(vm, "vm_run", {"script": "'x'", "timeout": 1e9})
        t = r["content"][0]["text"]
        self.assertIn("不能超过 3600", t)

    def test_config_default_over_cap_is_ignored(self):
        # 配置里的超大 timeout 不应污染 schema default
        vm_mcp.apply_config_defaults({"default_timeout": 99999})
        t = next(x for x in vm_mcp.TOOLS if x["name"] == "vm_run")
        self.assertEqual(t["inputSchema"]["properties"]["timeout"]["default"], 120)
        vm_mcp.apply_config_defaults({})  # 还原

    def test_normal_values_still_accepted(self):
        vm = VM.__new__(VM); vm.cfg = {}; vm.verbose = False
        # delay 正常值走下去会调用 type_text，用一个假对象避免真 VNC
        vm.type_text = lambda text, delay=None: None
        r = vm_mcp.call_tool(vm, "vm_type", {"text": "hi", "delay": 0.5})
        self.assertIn("已输入", r["content"][0]["text"])


class TestRoundEighteen(unittest.TestCase):
    """直连超时、结果配对、端口边界：第十八轮加固回归。"""

    def _vm(self, td):
        root = Path(td) / "share"
        for d in ("in", "run", "out", "debug"):
            (root / d).mkdir(parents=True)
        vm = VM.__new__(VM)
        vm.cfg = {"share": {"host_root": str(root), "guest_root": "Z:\\v"},
                  "vmx": "", "guest": {"user": "u", "password": "p"}}
        vm.share = vm.cfg["share"]
        vm.host_root = root
        vm.in_dir = root / "in"
        vm.run_dir = root / "run"
        vm.out_dir = root / "out"
        vm.debug_dir = root / "debug"
        vm.verbose = False
        vm._published = {}
        return vm, root

    def test_direct_timeout_is_friendly(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as td:
            vm, _ = self._vm(td)
            with mock.patch.object(VM, "direct_available", lambda self: True), \
                 mock.patch("vmcore.subprocess.run",
                            side_effect=subprocess.TimeoutExpired(cmd="vmrun", timeout=5)):
                rc, out = vm._vmrun_direct("'x'", timeout=5)
            self.assertEqual(rc, -1)
            self.assertIn("vmrun 直连超时（5s）", out)
            self.assertNotIn("Traceback", out)
            self.assertNotIn("-gp", out)  # 凭据不能出现在错误信息里

    def test_direct_spawn_error_is_friendly(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as td:
            vm, _ = self._vm(td)
            with mock.patch.object(VM, "direct_available", lambda self: True), \
                 mock.patch("vmcore.subprocess.run", side_effect=OSError("boom")):
                rc, out = vm._vmrun_direct("'x'", timeout=5)
            self.assertEqual(rc, -1)
            self.assertIn("vmrun 直连启动失败", out)

    def test_result_exact_name_wins_over_newer_prefix(self):
        with tempfile.TemporaryDirectory() as td:
            vm, root = self._vm(td)
            out = root / "out"
            (out / "j1.done").write_text("0", encoding="utf-8")
            (out / "j1.txt").write_text("OLD", encoding="utf-8")
            (out / "j10.done").write_text("0", encoding="utf-8")
            (out / "j10.txt").write_text("NEW", encoding="utf-8")
            r = vm.result("j1")
            self.assertEqual(r["job"], "j1")
            self.assertEqual(r["output"], "OLD")
            self.assertTrue(r["complete"])

    def test_result_prefers_completed_over_newer_partial(self):
        with tempfile.TemporaryDirectory() as td:
            vm, root = self._vm(td)
            out = root / "out"
            (out / "jA.done").write_text("0", encoding="utf-8")
            (out / "jA.txt").write_text("FINISHED", encoding="utf-8")
            (out / "jB.txt").write_text("RUNNING", encoding="utf-8")
            r = vm.result("j")
            self.assertEqual(r["job"], "jA")
            self.assertEqual(r["output"], "FINISHED")
            self.assertTrue(r["complete"])
            self.assertEqual(r["exit_code"], 0)

    def test_result_reports_incomplete_when_only_txt_exists(self):
        with tempfile.TemporaryDirectory() as td:
            vm, root = self._vm(td)
            (root / "out" / "jX.txt").write_text("PART", encoding="utf-8")
            r = vm.result("jX")
            self.assertFalse(r["complete"])
            self.assertIsNone(r["exit_code"])
            self.assertEqual(r["output"], "PART")

    def test_safe_port_bounds(self):
        self.assertEqual(VM._safe_port(22, "port"), 22)
        self.assertEqual(VM._safe_port("8080", "port"), 8080)
        for bad in (0, -1, 65536, "abc", None):
            with self.subTest(bad=bad), self.assertRaises(VMError):
                VM._safe_port(bad, "port")

    def test_port_forward_validates_before_spawning_vmrun(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as td:
            vm, _ = self._vm(td)
            with mock.patch.object(VM, "_vmrun_raw") as raw:
                with self.assertRaises(VMError):
                    vm.port_forward_set("vmnet8", "tcp", 0, "192.168.1.2", 22, confirm=True)
                with self.assertRaises(VMError):
                    vm.port_forward_delete("vmnet8", "sctp", 8080, confirm=True)
                raw.assert_not_called()
                r = vm.port_forward_set("vmnet8", "TCP", 8080, "192.168.1.2", 22, confirm=True)
                self.assertTrue(r["ok"])
                args = raw.call_args[0]
                self.assertEqual(args[:5], ("setPortForwarding", "vmnet8", "tcp", "8080", "192.168.1.2"))

    def test_rest_port_validation_raises_value_error(self):
        r = vmware_ext.VMwareRest()
        for bad in (0, 65536, "abc"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                r.portforward_set("vmnet8", "tcp", bad, "1.2.3.4", 22)
        with self.assertRaises(ValueError):
            r.portforward_delete("vmnet8", "icmp", 80)

    def test_mcp_and_cli_reject_huge_ports(self):
        import io
        import contextlib
        import vmctl
        vm = VM.__new__(VM)
        vm.cfg, vm.verbose = {}, False
        r = vm_mcp.call_tool(vm, "vm_net", {"action": "pf_set", "network": "vmnet8",
                                            "host_port": 70000, "guest_ip": "1.2.3.4",
                                            "guest_port": 22})
        self.assertIn("不能大于 65535", r["content"][0]["text"])
        self.assertNotIn("Traceback", r["content"][0]["text"])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = vmctl.main(["net", "pf-set", "--network", "vmnet8",
                               "--host-port", "70000", "--guest-ip", "1.2.3.4",
                               "--guest-port", "22"])
        self.assertEqual(code, 2)
        self.assertIn("不能大于 65535", err.getvalue())


class TestRoundNineteen(unittest.TestCase):
    """共用入口数值边界、batch 选项冲突、REST 端口配置：第十九轮回归。"""

    def _vm(self, td):
        root = Path(td) / "share"
        for d in ("in", "run", "out", "debug"):
            (root / d).mkdir(parents=True)
        vm = VM.__new__(VM)
        vm.cfg = {"share": {"host_root": str(root), "guest_root": "Z:\\v"},
                  "vmx": "", "guest": {"user": "u", "password": "p"}}
        vm.share = vm.cfg["share"]
        vm.host_root = root
        vm.in_dir = root / "in"
        vm.run_dir = root / "run"
        vm.out_dir = root / "out"
        vm.debug_dir = root / "debug"
        vm.verbose = False
        vm._published = {}
        return vm, root

    def test_history_result_reject_negative_at_core(self):
        with tempfile.TemporaryDirectory() as td:
            vm, _ = self._vm(td)
            (vm.out_dir / "j1.done").write_text("0", encoding="utf-8")
            (vm.out_dir / "j1.txt").write_text("ABCD", encoding="utf-8")
            for fn, kw in ((vm.history, {"limit": -1}),
                           (vm.history, {"limit": 1.9}),
                           (vm.result, {"job": "j1", "head": -2}),
                           (vm.result, {"job": "j1", "tail": -2})):
                with self.subTest(fn=fn.__name__, kw=kw), self.assertRaises(VMError):
                    fn(**kw)

    def test_clean_rejects_negative_and_nan_without_deleting(self):
        with tempfile.TemporaryDirectory() as td:
            vm, _ = self._vm(td)
            done = vm.out_dir / "old.done"
            done.write_text("0", encoding="utf-8")
            os.utime(done, (1, 1))
            for bad in (-1, float("nan"), float("inf")):
                with self.subTest(hours=bad), self.assertRaises(VMError):
                    vm.clean(hours=bad, keep=0)
            with self.assertRaises(VMError):
                vm.clean(hours=1, keep=-1)
            self.assertTrue(done.is_file(), "参数校验失败时绝不能删文件")

    def test_guest_kill_rejects_zero_pid(self):
        with tempfile.TemporaryDirectory() as td:
            vm, _ = self._vm(td)
            for bad in (0, -1):
                with self.subTest(pid=bad), self.assertRaises(VMError):
                    vm.guest_kill(bad, confirm=True)

    def test_batch_parallel_conflicts_with_stop_on_error(self):
        with tempfile.TemporaryDirectory() as td:
            vm, _ = self._vm(td)
            with self.assertRaises(VMError) as ctx:
                vm.batch(["'a'"], parallel=True, stop_on_error=True)
            self.assertIn("不能同时使用", str(ctx.exception))

    def test_rest_port_env_validation(self):
        from unittest import mock
        with mock.patch.dict(os.environ, {"VMREST_PORT": "abc"}):
            with self.assertRaises(ValueError):
                vmware_ext.find_vmrest_port()
        with mock.patch.dict(os.environ, {"VMREST_PORT": "70000"}):
            with self.assertRaises(ValueError):
                vmware_ext.find_vmrest_port()
        with mock.patch.dict(os.environ, {"VMREST_PORT": "8899"}):
            self.assertEqual(vmware_ext.find_vmrest_port(), 8899)
        with self.assertRaises(ValueError):
            vmware_ext.VMwareRest(port=70000)

    def test_vm_rest_reports_config_error_without_traceback(self):
        from unittest import mock
        vm = VM.__new__(VM)
        vm.cfg, vm.verbose = {}, False
        with mock.patch.dict(os.environ, {"VMREST_PORT": "oops"}):
            r = vm_mcp.call_tool(vm, "vm_capabilities", {})
        text = r["content"][0]["text"]
        self.assertIn("REST 配置错误", text)
        self.assertNotIn("Traceback", text)

    def test_mcp_zero_pid_is_friendly(self):
        vm = VM.__new__(VM)
        vm.cfg, vm.verbose = {}, False
        r = vm_mcp.call_tool(vm, "vm_process", {"action": "kill", "pid": 0})
        text = r["content"][0]["text"]
        self.assertIn("pid 必须大于 0", text)
        self.assertNotIn("Traceback", text)


class TestJSONRPCBatchNotifications(unittest.TestCase):
    """JSON-RPC 2.0：全通知批次必须静默，空数组必须报错。"""

    @staticmethod
    def _serve(lines):
        import io
        src, dst = io.StringIO("\n".join(lines) + "\n"), io.StringIO()
        old_in, old_out = sys.stdin, sys.stdout
        try:
            sys.stdin, sys.stdout = src, dst
            vm_mcp.serve(object())  # ping 不需要 VM
        finally:
            sys.stdin, sys.stdout = old_in, old_out
        return dst.getvalue()

    def test_notification_only_batch_writes_nothing(self):
        batch = '[{"jsonrpc":"2.0","method":"ping"},{"jsonrpc":"2.0","method":"ping"}]'
        out = self._serve([batch, '{"jsonrpc":"2.0","id":7,"method":"ping"}'])
        self.assertEqual(out.count("\n"), 1, f"通知批次不应产生响应：{out!r}")
        self.assertEqual(json.loads(out)["id"], 7)

    def test_empty_batch_returns_invalid_request(self):
        out = self._serve(["[]"])
        msg = json.loads(out)
        self.assertEqual(msg["error"]["code"], -32600)


class TestRestNonJSONResponse(unittest.TestCase):
    """服务已回 200 但正文非 JSON：不能误报服务不可用，也不能触发自动拉起。"""

    def test_non_json_200_is_success(self):
        import urllib.request
        orig = urllib.request.urlopen
        calls = []

        class Resp:
            status = 200
            def read(self): return b"<html>proxy interception</html>"
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def fake(req, timeout=None):
            calls.append(req.full_url)
            return Resp()

        urllib.request.urlopen = fake
        try:
            out = vmware_ext.VMwareRest().request("GET", "/vms")
        finally:
            urllib.request.urlopen = orig
        self.assertTrue(out["ok"], out.get("error"))
        self.assertTrue(out["non_json"])
        self.assertIn("proxy interception", out["raw"])
        self.assertEqual(len(calls), 1, "请求已成功，不应自动拉起并重试")


class TestVMCliLaunchError(unittest.TestCase):
    """vmcli 启动失败要给出可读提示，不能把 OSError traceback 回给客户端。"""

    def test_oserror_is_friendly(self):
        from unittest import mock
        cli = vmware_ext.VMCli(vmcli_path=__file__)
        with mock.patch.object(vmware_ext.subprocess, "run",
                               side_effect=PermissionError("access denied")):
            out = cli.power_query()
        self.assertFalse(out["ok"])
        self.assertIn("vmcli 启动失败", out["error"])
        self.assertIn("access denied", out["error"])


class TestBatchStopOnErrorExposure(unittest.TestCase):
    """CLI 早已支持 --stop-on-error，MCP 之前会当未知参数拒绝。"""

    def test_mcp_passes_stop_on_error(self):
        tool = next(t for t in vm_mcp.TOOLS if t["name"] == "vm_batch")
        self.assertIn("stop_on_error", tool["inputSchema"]["properties"])

        seen = {}

        class FakeVM:
            def batch(self, commands, **kw):
                seen.update(kw)
                return {"ok": True, "count": len(commands), "results": []}

        r = vm_mcp.call_tool(FakeVM(), "vm_batch",
                             {"commands": ["'a'"], "stop_on_error": True})
        self.assertFalse(r.get("isError"))
        self.assertTrue(seen["stop_on_error"])
        self.assertFalse(seen["parallel"])


class TestVmrunPathResolution(unittest.TestCase):
    """VMRUN_PATH / PATH 探测要与 vmware_ext 的文档承诺一致。"""

    def test_env_path_wins(self):
        from unittest import mock
        with mock.patch.object(vmcore, "VMRUN", Path("Z:/missing/vmrun.exe")), \
                mock.patch.dict(os.environ, {"VMRUN_PATH": __file__}):
            self.assertEqual(vmcore.find_vmrun(), Path(__file__))

    def test_direct_available_uses_resolved_path(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as td:
            vmx = Path(td) / "a.vmx"
            vmx.write_text("", encoding="utf-8")
            vm = VM.__new__(VM)
            vm.cfg = {"guest": {"user": "u", "password": "p"}, "vmx": str(vmx)}
            vm.verbose = False
            with mock.patch.object(vmcore, "VMRUN", Path("Z:/missing/vmrun.exe")), \
                    mock.patch.dict(os.environ, {"VMRUN_PATH": __file__}):
                self.assertTrue(vm.direct_available())

    def test_vmrun_invocation_uses_resolved_path(self):
        from unittest import mock
        from types import SimpleNamespace
        vm = VM.__new__(VM)
        vm.cfg, vm.verbose = {}, False
        with mock.patch.object(vmcore, "VMRUN", Path("Z:/missing/vmrun.exe")), \
                mock.patch.dict(os.environ, {"VMRUN_PATH": __file__}), \
                mock.patch.object(vmcore.subprocess, "run",
                                  return_value=SimpleNamespace(returncode=0, stdout="", stderr="")) as run:
            vm._vmrun("list")
        self.assertEqual(run.call_args.args[0][0], str(Path(__file__)))


class TestCliBatchSplit(unittest.TestCase):
    """CLI 按分号拆命令时不能拆碎引号内的分号。"""

    def test_quoted_semicolons_kept(self):
        self.assertEqual(
            vmctl._split_ps_commands("Get-Date; 'a;b'; whoami"),
            ["Get-Date", "'a;b'", "whoami"])

    def test_backtick_escape_kept(self):
        self.assertEqual(
            vmctl._split_ps_commands("'a`;b'; c"),
            ["'a`;b'", "c"])

    def test_unclosed_quote_and_escape_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "引号未闭合"):
            vmctl._split_ps_commands("'a;b; c")
        with self.assertRaisesRegex(ValueError, "反引号转义"):
            vmctl._split_ps_commands("whoami; echo `")
        # 单引号内反引号是普通字符，不应被当成未闭合转义
        self.assertEqual(vmctl._split_ps_commands("'a`b'; c"), ["'a`b'", "c"])

    def test_cmd_batch_reports_bad_quote_without_dispatch(self):
        import argparse
        from unittest import mock

        class FakeVM:
            def batch(self, commands, **kw):
                raise AssertionError("切分失败不应投递任何命令")

        a = argparse.Namespace(commands="'a;b; whoami", timeout=None,
                               stop_on_error=False, parallel=False, json=True)
        with mock.patch("builtins.print") as p:
            self.assertEqual(vmctl.cmd_batch(FakeVM(), a), 2)
        self.assertIn("引号未闭合", p.call_args.args[0])

    def test_cmd_batch_passes_split_commands(self):
        import argparse
        from unittest import mock
        seen = {}

        class FakeVM:
            def batch(self, commands, **kw):
                seen["commands"] = commands
                return {"ok": True, "count": len(commands), "results": [],
                        "succeeded": len(commands), "elapsed": 0.1}

        a = argparse.Namespace(commands="'a;b'; whoami", timeout=None,
                               stop_on_error=False, parallel=False, json=True)
        with mock.patch("builtins.print"):
            vmctl.cmd_batch(FakeVM(), a)
        self.assertEqual(seen["commands"], ["'a;b'", "whoami"])


class TestCleanActiveJob(unittest.TestCase):
    """清理不能删掉正在执行（run/ 里还有脚本）的任务输出。"""

    def test_running_job_output_kept(self):
        import time
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vm = VM.__new__(VM)
            vm.verbose = False
            vm.host_root = root
            vm.in_dir, vm.run_dir = root / "in", root / "run"
            vm.out_dir, vm.debug_dir = root / "out", root / "debug"
            for d in (vm.in_dir, vm.run_dir, vm.out_dir, vm.debug_dir):
                d.mkdir()
            vm.ensure_layout = lambda: None
            old = time.time() - 7200
            active = vm.out_dir / "active.txt"
            orphan = vm.out_dir / "orphan.txt"
            active.write_text("running", encoding="utf-8")
            orphan.write_text("dead", encoding="utf-8")
            os.utime(active, (old, old))
            os.utime(orphan, (old, old))
            (vm.run_dir / "active.ps1").write_text("'x'", encoding="utf-8")

            r = vm.clean(hours=1, keep=0, dry_run=True)
            self.assertNotIn("active.txt", r["files"])
            self.assertIn("orphan.txt", r["files"])


class TestNumericEdgeCases(unittest.TestCase):
    """端口布尔值与两处直接调用 core 的数值脏值。"""

    def test_bool_is_not_a_port(self):
        with self.assertRaises(VMError):
            VM._safe_port(True)

    def test_rest_nic_delete_index_validated(self):
        vm = VM.__new__(VM)
        vm.rest = lambda: object()
        with self.assertRaises(VMError):
            vm.rest_action("nic", "delete", vm_id="vm-1", index="abc", confirm=True)

    def test_hardware_disk_type_nonnegative(self):
        vm = VM.__new__(VM)
        vm.vmcli = lambda *a: object()
        with self.assertRaises(VMError):
            vm.hardware("disk", "create", filepath="x.vmdk", size_gb=10, disk_type=-1)

    def test_mcp_rejects_negative_disk_type(self):
        r = vm_mcp.call_tool(object(), "vm_hardware",
                             {"group": "disk", "action": "create",
                              "size_gb": 10, "disk_type": -1})
        self.assertTrue(r.get("isError"))
        self.assertIn("disk_type 不能为负数", r["content"][0]["text"])


class TestConfirmStringParsing(unittest.TestCase):
    """直接调用 VM 类时 confirm='false' 不能被当成已确认。"""

    def _bare_vm(self):
        vm = VM.__new__(VM)
        vm.cfg = {}
        return vm

    def test_false_values_stay_in_preview(self):
        for val in ("false", "False", "0", "no", "off", "", None, 0):
            with self.subTest(val=val):
                gate = self._bare_vm()._require_confirm("删除测试文件", val)
                self.assertTrue(gate and gate.get("preview"))

    def test_true_values_pass(self):
        for val in (True, "true", "TRUE", "1", "yes", 1):
            with self.subTest(val=val):
                self.assertIsNone(self._bare_vm()._require_confirm("删除测试文件", val))

    def test_guest_delete_not_executed_on_false_string(self):
        from unittest import mock
        vm = VM.__new__(VM)
        vm.cfg = {"vmx": "x.vmx"}
        vm._vmrun_raw = mock.Mock()
        r = vm.guest_file_delete("C:\\x.txt", confirm="false")
        self.assertTrue(r.get("preview"))
        vm._vmrun_raw.assert_not_called()


class TestVmrestAutostartRecovery(unittest.TestCase):
    def test_stale_running_state_triggers_restart(self):
        """vmrest 崩溃后缓存不能一直说'已运行'，否则本会话再也不自愈。"""
        from unittest import mock
        with mock.patch.dict(vmware_ext._VMREST_AUTOSTART,
                             {"state": 1, "pid": 999, "attempted": True}, clear=True), \
             mock.patch("socket.create_connection", side_effect=OSError("closed")), \
             mock.patch.object(vmware_ext, "vmrest_cfg_path", return_value=Path("vmrest.cfg")), \
             mock.patch.object(vmware_ext, "_find_exe", return_value="vmrest.exe"), \
             mock.patch("subprocess.Popen") as popen:
            popen.return_value.pid = 4242
            r = vmware_ext.maybe_start_vmrest(8697, timeout=0.01)
            self.assertFalse(r["ok"])
            popen.assert_called_once()
            self.assertEqual(vmware_ext._VMREST_AUTOSTART["pid"], 4242)


class TestGuestExitCodes(unittest.TestCase):
    """客户机脚本必须用 $LASTEXITCODE 判退出码，且不能在常驻进程里直接跑 exit。

    PowerShell 陷阱（已在本机 5.1 实测）：
      - `& 脚本 | Out-File` 后的 $? 只反映 Out-File，会把 exit 3 / throw 压成 0/1；
      - scriptblock 里的 `exit N` 会直接终止宿主进程，一次调用就打断常驻 HTTP 服务。
    """

    def test_runner_uses_lastexitcode_not_pipeline_q(self):
        text = (ROOT / "guest" / "r.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("$LASTEXITCODE", text)
        self.assertNotIn("if (-not $?)", text)

    def test_http_server_isolates_user_script_in_child_process(self):
        text = (ROOT / "guest" / "http_server.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("$LASTEXITCODE", text)
        # 不能再有 scriptblock 直接执行 —— 用户脚本的 exit 会杀死常驻进程
        self.assertNotIn("[scriptblock]::Create", text)
        self.assertIn("powershell.exe", text)
        self.assertNotIn("if (-not $?)", text)


class TestHttpTestOutputClipped(unittest.TestCase):
    def test_http_test_output_respects_max_text(self):
        # vm_http test 允许任意 script，output 必须像其他执行工具一样受上限约束，
        # 否则一次大输出就能绕过 mcp_max_text 把 MCP 响应撑爆。
        orig = vm_mcp.MAX_TEXT
        try:
            vm_mcp.MAX_TEXT = 300
            big = "X" * 5000

            class FakeVM:
                def http_exec(self, script):
                    return 0, big

            r = vm_mcp.call_tool(FakeVM(), "vm_http", {"action": "test", "script": "1"})
            text = r["content"][0]["text"]
            data = json.loads(text)
            self.assertLess(len(data["output"]), len(big))
            self.assertIn("中间省略", data["output"])
        finally:
            vm_mcp.MAX_TEXT = orig


class TestVmUseMissingPath(unittest.TestCase):
    def test_vmx_path_missing_gives_clear_error(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            missing = str(Path(td) / "MovedVM.vmx")  # 不存在
            vm = VM.__new__(VM)
            vm.cfg = {"vmx": ""}
            vm._power_cache = None
            vm.vm_list = lambda src: {"vms": []}
            r = vm.vm_use(missing)
            self.assertFalse(r["ok"])
            self.assertIn("路径不存在", r["error"])
            self.assertIn(missing, r["error"])
            self.assertIn("vm_list", r.get("hint", ""))

    def test_existing_path_still_switches(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            vmx = Path(td) / "Live.vmx"
            vmx.write_text("", encoding="utf-8")
            vm = VM.__new__(VM)
            vm.cfg = {"vmx": ""}
            vm._power_cache = None
            r = vm.vm_use(str(vmx))
            self.assertTrue(r["ok"])
            self.assertEqual(r["vmx"], str(vmx.resolve()))


class TestJsonRpcRequestValidation(unittest.TestCase):
    """JSON-RPC 2.0 请求合法性：畸形请求必须回 -32600，通知必须静默。"""

    def setUp(self):
        self.vm = object()

    def test_missing_method_is_invalid_request(self):
        r = vm_mcp.handle(self.vm, {"jsonrpc": "2.0", "id": 1})
        self.assertEqual(r["error"]["code"], -32600)
        self.assertIn("method", r["error"]["message"])

    def test_bad_jsonrpc_version_and_id_type(self):
        for req in ({"jsonrpc": "1.0", "id": 1, "method": "ping"},
                    {"jsonrpc": "2.0", "id": {"x": 1}, "method": "ping"},
                    {"jsonrpc": "2.0", "id": True, "method": "ping"}):
            with self.subTest(req=req):
                r = vm_mcp.handle(self.vm, req)
                self.assertEqual(r["error"]["code"], -32600)

    def test_valid_notification_is_silent(self):
        self.assertIsNone(vm_mcp.handle(
            self.vm, {"jsonrpc": "2.0", "method": "tools/list"}))
        # 畸形通知仍按协议规定回 id:null 错误，不能静默吞掉
        r = vm_mcp.handle(self.vm, {"jsonrpc": "2.0", "method": ""})
        self.assertEqual(r["error"]["code"], -32600)
        self.assertIsNone(r["id"])

    def test_ping_still_works(self):
        r = vm_mcp.handle(self.vm, {"jsonrpc": "2.0", "id": 7, "method": "ping"})
        self.assertEqual(r["result"], {})


class TestGuestExistsFailureIsNotAbsence(unittest.TestCase):
    """vmrun 查询失败不能被当成"文件不存在"，否则会误导后续破坏性操作。"""

    def setUp(self):
        vm = VM.__new__(VM)
        vm.cfg = {"vmx": "C:\\VM\\test.vmx"}
        self.vm = vm

    def test_zero_means_exists(self):
        self.vm._vmrun_raw = lambda *a, **kw: {"ok": True, "rc": 0, "out": "The file exists."}
        self.assertEqual(self.vm.guest_file_exists("C:\\a.txt")["exists"], True)

    def test_127_means_absent_and_ok(self):
        self.vm._vmrun_raw = lambda *a, **k: {"ok": False, "rc": 127,
                                              "out": "The file does not exist."}
        r = self.vm.guest_dir_exists("C:\\missing")
        self.assertEqual(r["exists"], False)
        self.assertTrue(r["ok"])

    def test_other_failure_is_reported(self):
        for rc in (1, -1):
            with self.subTest(rc=rc):
                self.vm._vmrun_raw = lambda *a, rc=rc, **k: {
                    "ok": False, "rc": rc, "out": "Login failed"}
                r = vm_mcp.call_tool(self.vm, "vm_file",
                                     {"action": "exists", "path": "C:\\x"})
                self.assertTrue(r["isError"])
                data = json.loads(r["content"][0]["text"])
                self.assertIsNone(data["exists"])
                self.assertFalse(data["ok"])
                self.assertIn("无法确认", data["error"])


class TestHttpChannelHardening(unittest.TestCase):
    """HTTP 备用通道：超时校验、安装配置、常驻服务抗失控脚本。"""

    def test_http_exec_rejects_invalid_timeout(self):
        vm = VM.__new__(VM)
        vm.cfg = {}
        vm.http_config = lambda cfg: {"host": "127.0.0.1", "port": 8080,
                                      "path": "/vmmcp/", "token": "t", "timeout": 20}
        from unittest import mock
        for bad in (float("nan"), float("inf"), -1, 0, "fast", True):
            with self.subTest(bad=bad):
                with mock.patch("urllib.request.urlopen") as urlopen:
                    with self.assertRaises(VMError):
                        vm.http_exec("1", timeout=bad)
                    urlopen.assert_not_called()

    def test_config_derives_shorter_exec_timeout(self):
        cfg = {"http": {"host": "127.0.0.1", "port": 8080, "timeout": 20}}
        h = VM.http_config(cfg)
        self.assertLess(h["exec_timeout"], h["timeout"])
        self.assertGreaterEqual(h["exec_timeout"], 5)

    def test_install_passes_exec_timeout_without_leaking_token(self):
        vm = VM.__new__(VM)
        vm.cfg = {}
        vm.host_root = Path(tempfile.mkdtemp(prefix="vmmcp-http-install-"))
        vm.share = {"guest_root": "Z:\\D\\v"}
        vm.verbose = False
        vm._published = {}
        vm.ensure_layout = lambda: None
        vm.direct_available = lambda: True
        vm.http_config = lambda cfg: {"host": "127.0.0.1", "port": 8080,
                                      "path": "/vmmcp/", "token": "SECRET",
                                      "timeout": 20, "exec_timeout": 17}
        vm._vmrun_direct = lambda cmd, timeout=90: (0, "ok")
        r = vm.http_install()
        cfg = json.loads((vm.host_root / "http_config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["exec_timeout"], 17)
        self.assertNotIn("SECRET", json.dumps(r))

    def test_server_has_body_limit_and_process_timeout(self):
        text = (ROOT / "guest" / "http_server.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("ExecTimeoutSec", text)
        self.assertIn("MaxBodyKB", text)
        self.assertIn("WaitForExit($waitMs)", text)
        self.assertIn("$proc.Kill()", text)
        self.assertIn("HttpMethod -ne 'POST'", text)
        self.assertIn("StringComparison]::Ordinal", text)
        self.assertIn("ReadToEndAsync()", text)

    def test_install_script_passes_exec_timeout(self):
        text = (ROOT / "guest" / "http_install.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("-ExecTimeoutSec", text)
        self.assertIn("$cfg.exec_timeout", text)

    def test_guest_scripts_keep_utf8_bom(self):
        # Windows PowerShell 5.1 把无 BOM 的 UTF-8 当 ANSI 解析；中文注释里的
        # 字节被误读后可产生伪引号/括号，整份脚本直接语法错误（实测踩过）。
        for p in (ROOT / "guest").glob("*.ps1"):
            with self.subTest(script=p.name):
                self.assertEqual(p.read_bytes()[:3], b"\xef\xbb\xbf")


class TestArgumentHygiene(unittest.TestCase):
    """参数对象不能被工具层悄悄改写，空列表也不能伪装成空对象。"""

    def test_tools_call_empty_list_arguments_is_rejected(self):
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "vm_status", "arguments": []}}
        r = vm_mcp.handle(object(), req)
        self.assertEqual(r["error"]["code"], -32602)
        self.assertIn("arguments", r["error"]["message"])

    def test_call_tool_does_not_mutate_caller_dict(self):
        class FakeVM:
            def history(self, limit=10):
                return {"ok": True, "limit": limit, "items": []}

        args = {}
        vm_mcp.call_tool(FakeVM(), "vm_history", args)
        self.assertEqual(args, {}, "默认值注入不应污染调用方的 dict")


class TestResponseBodyCaps(unittest.TestCase):
    """HTTP / REST 响应必须限长，服务端异常输出不能撑爆 MCP 进程。"""

    class Resp:
        def __init__(self, data):
            self.data = data
            self.off = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            if n is None or n < 0:
                n = len(self.data) - self.off
            chunk = self.data[self.off:self.off + n]
            self.off += len(chunk)
            return chunk

    def test_http_exec_truncates_huge_response(self):
        vm = VM.__new__(VM)
        vm.cfg = {}
        vm.http_config = lambda cfg: {"host": "127.0.0.1", "port": 8080,
                                      "path": "/vmmcp/", "token": "t", "timeout": 20}
        from unittest import mock
        huge = b"VMMCP_EXIT=0\n" + b"X" * 5000
        with mock.patch.object(vmcore, "MAX_HTTP_RESPONSE", 500), \
                mock.patch("urllib.request.urlopen",
                           return_value=self.Resp(huge)):
            code, out = vm.http_exec("1")
        self.assertEqual(code, 0)
        self.assertLess(len(out), 700)
        self.assertIn("已截断", out)

    def test_rest_read_capped_handles_bytes_and_stream(self):
        self.assertIn("已截断",
                      vmware_ext._read_capped(b"X" * 200, 50))
        self.assertEqual(vmware_ext._read_capped(b"short", 50), "short")
        self.assertEqual(vmware_ext._read_capped(self.Resp(b"abc"), 50), "abc")


class TestInputGuardDetails(unittest.TestCase):
    """边界校验的细节：保留文件名、溢出端口、布尔端口。"""

    def test_windows_reserved_names_rejected(self):
        for bad in ("CON", "nul.txt", "COM1", "LPT9.ps1", "report."):
            with self.subTest(bad=bad):
                with self.assertRaises(VMError):
                    VM._safe_child_name(bad, "name")

    def test_safe_port_rejects_overflow(self):
        with self.assertRaises(VMError):
            VM._safe_port(float("inf"))

    def test_rest_port_rejects_bool(self):
        with self.assertRaises(ValueError):
            vmware_ext.safe_rest_port(True)


class TestFailureIsNotSuccess(unittest.TestCase):
    """查询/投递失败不能被伪装成正常结果，否则后续判断全错。"""

    def test_power_query_failure_is_unknown_not_stopped(self):
        vm = VM.__new__(VM)
        vm.cfg = {"vmx": "C:\\VM\\x.vmx"}
        vm._power_cache = None
        calls = []

        def fake_vrun(*a, **kw):
            calls.append(a)
            return 1, "vmrun: could not connect"

        vm._vmrun = fake_vrun
        r = vm.power("status")
        self.assertFalse(r["ok"])
        self.assertEqual(r["state"], "unknown")
        self.assertIn("无法查询", r["error"])
        # 失败结果不缓存：下一次仍要重新探测
        vm.power("status")
        self.assertEqual(len(calls), 2)

    def test_submit_refuses_when_stale_result_cannot_be_removed(self):
        import tempfile
        from unittest import mock
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name in ("in", "run", "out", "debug"):
                (root / name).mkdir()
            stale = root / "out" / "job1.done"
            stale.write_text("0", encoding="utf-8")
            vm = VM.__new__(VM)
            vm.host_root = root
            vm.in_dir, vm.run_dir, vm.out_dir = root / "in", root / "run", root / "out"
            vm.debug_dir, vm.verbose, vm._published = root / "debug", False, {}
            vm.ensure_layout = lambda: None
            vm._write_text_atomic = lambda *a, **kw: None
            with mock.patch("pathlib.Path.unlink", side_effect=OSError("file locked")):
                with self.assertRaisesRegex(VMError, "无法清理旧任务结果"):
                    vm.submit("1", name="job1")
            self.assertTrue(stale.is_file(), "清理失败不能继续投递，否则会读到旧输出")
            self.assertFalse((root / "in" / "job1.ps1").exists())


class TestCoreConfirmGates(unittest.TestCase):
    """确认闸门下沉到 core：绕过 MCP/CLI 直接调 VM 也不能静默做破坏性操作。"""

    def setUp(self):
        vm = VM.__new__(VM)
        vm.cfg = {"vmx": "C:\\VM\\x.vmx"}
        vm.verbose = False
        calls = []
        vm._vmrun = lambda *a, **kw: calls.append(a) or (0, "ok")
        vm.vmcli = lambda *a, **kw: _CoreCli(calls)
        vm.rest = lambda: _CoreRest(calls)
        self.vm, self.calls = vm, calls

    def test_lifecycle_write_needs_confirm(self):
        for fn in (lambda: self.vm.vm_clone("D:\\clone.vmx"),
                   lambda: self.vm.vm_create("new", "D:\\vms"),
                   lambda: self.vm.vm_upgrade()):
            r = fn()
            self.assertTrue(r.get("preview"), r)
            self.assertIn("confirm=true", r["message"])
        self.assertEqual(self.calls, [], "未确认不能产生任何底层调用")

    def test_clone_rejects_unsafe_arguments_even_when_confirmed(self):
        bad = [
            ("D:\\clone.vmx", "linked/../full", "", ""),
            ("D:\\clone.vmx", "full", "snap\nname", ""),
            ("C:\\VM\\x.vmx", "full", "", ""),  # 目标就是当前虚拟机自身
            ("", "full", "", ""),
        ]
        for dest, ctype, snap, name in bad:
            with self.subTest(dest=dest, ctype=ctype, snap=snap, name=name):
                with self.assertRaises(VMError):
                    self.vm.vm_clone(dest, ctype, snap, name, confirm=True)
        self.assertEqual(self.calls, [], "参数校验失败不能产生任何底层调用")

    def test_hardware_tools_template_rest_need_confirm(self):
        cases = (
            lambda: self.vm.hardware("disk", "purge", label="scsi0:0"),
            lambda: self.vm.tools_action("install"),
            lambda: self.vm.template_action("deploy", template_path="t.vmtx"),
            lambda: self.vm.rest_action("vm", "delete", vm_id="vm-1"),
        )
        for fn in cases:
            r = fn()
            self.assertTrue(r.get("preview"), r)
        self.assertEqual(self.calls, [])

    def test_query_paths_are_still_read_only(self):
        r = self.vm.hardware("chipset", "query")
        self.assertTrue(r["ok"])
        self.assertEqual(self.calls, [])


class _CoreCli:
    def __init__(self, calls): self.calls = calls
    def chipset_query(self): return {"ok": True}
    def disk_purge(self, label): self.calls.append(("purge", label)); return {"ok": True}
    def tools_install(self): self.calls.append(("tools",)); return {"ok": True}
    def template_deploy(self, path, dest=None): self.calls.append(("deploy", path)); return {"ok": True}


class _CoreRest:
    def __init__(self, calls): self.calls = calls
    def vm_delete(self, vm_id): self.calls.append(("delete", vm_id)); return {"ok": True}


class TestConfigOverflowGuards(unittest.TestCase):
    """配置里的超大整数不能把启动流程炸掉，也不能让客户机比主机更晚超时。"""

    def test_huge_int_defaults_are_rejected_not_crashing(self):
        import contextlib
        import io
        t_run = next(x for x in vm_mcp.TOOLS
                     if x["name"] == "vm_run")["inputSchema"]["properties"]["timeout"]
        t_type = next(x for x in vm_mcp.TOOLS
                      if x["name"] == "vm_type")["inputSchema"]["properties"]["delay"]
        orig = (t_run["default"], t_type["default"])
        try:
            with contextlib.redirect_stderr(io.StringIO()) as err:
                vm_mcp.apply_config_defaults({"default_timeout": 10 ** 400,
                                              "type_delay": 10 ** 400})
            self.assertEqual(t_run["default"], orig[0])
            self.assertEqual(t_type["default"], orig[1])
            self.assertIn("default_timeout", err.getvalue())
            self.assertIn("type_delay", err.getvalue())
        finally:
            with contextlib.redirect_stderr(io.StringIO()):
                vm_mcp.apply_config_defaults({"default_timeout": orig[0],
                                              "type_delay": orig[1]})

    def test_huge_mcp_max_text_is_capped(self):
        import contextlib
        import io
        orig = vm_mcp.MAX_TEXT
        try:
            with contextlib.redirect_stderr(io.StringIO()) as err:
                vm_mcp.apply_config_defaults({"mcp_max_text": 10 ** 400})
            self.assertEqual(vm_mcp.MAX_TEXT, vm_mcp._MAX_CONFIG_TEXT)
            self.assertIn("mcp_max_text", err.getvalue())
        finally:
            vm_mcp.MAX_TEXT = orig

    def test_http_config_rejects_huge_int_timeout(self):
        cfg = {"http": {"host": "127.0.0.1", "port": 8080, "timeout": 10 ** 400}}
        with self.assertRaisesRegex(VMError, "http 配置错误"):
            VM.http_config(cfg)

    def test_short_http_timeout_gets_shorter_exec_timeout(self):
        h = VM.http_config({"http": {"host": "127.0.0.1", "port": 8080, "timeout": 4}})
        self.assertLess(h["exec_timeout"], h["timeout"])
        self.assertEqual(h["exec_timeout"], 1)

    def test_install_script_keeps_short_exec_timeout(self):
        text = (ROOT / "guest" / "http_install.ps1").read_text(encoding="utf-8-sig")
        self.assertNotIn("$execTimeout -lt 5", text,
                         "客户机不能把主机推导的 1~4 秒上限又钳回 5 秒")
        self.assertIn("$execTimeout -lt 1", text)

    def test_missing_share_and_vnc_give_friendly_errors(self):
        with self.assertRaisesRegex(VMError, "share.host_root"):
            VM({"vmx": "x.vmx"})
        vm = VM.__new__(VM)
        vm.cfg = {"share": {"host_root": "C:/share"}}
        with self.assertRaises(vmcore.VNCUnavailable):
            vm._vnc_cfg()
        self.assertFalse(vm.vnc_alive(), "未配置 VNC 不应让 status/doctor 抛异常")

    def test_malformed_config_types_give_clear_errors(self):
        with self.assertRaisesRegex(VMError, "http 配置错误"):
            VM.http_config({"http": "oops"})
        with self.assertRaisesRegex(VMError, "token"):
            VM.http_config({"http": {"host": "127.0.0.1", "token": ""}})
        with self.assertRaisesRegex(VMError, "token"):
            VM.http_config({"http": {"host": "127.0.0.1", "token": 'bad"token'}})
        with self.assertRaisesRegex(VMError, "host"):
            VM.http_config({"http": {"host": "bad host", "token": "t"}})
        from unittest import mock
        vm = VM.__new__(VM)
        vm.cfg = {"guest": "oops", "vmx": ""}
        with mock.patch.object(vmcore, "find_vmrun",
                               return_value=Path("C:/vmrun.exe")):
            self.assertFalse(vm.direct_available(), "类型错误的凭据不能当成可用")


class TestOutputBudget(unittest.TestCase):
    """外部进程/工具文本都必须受 MCP 响应预算约束，且已截断的文本不重复截断。"""

    def test_vmcli_output_is_capped(self):
        from unittest import mock
        import types
        proc = types.SimpleNamespace(stdout="X" * (vmware_ext._MAX_VMCLI_OUTPUT + 100),
                                     stderr="", returncode=0)
        cli = vmware_ext.VMCli(vmcli_path="vmcli.exe")
        with mock.patch.object(vmware_ext.VMCli, "available",
                               new_callable=mock.PropertyMock, return_value=True), \
                mock.patch("subprocess.run", return_value=proc):
            r = cli._run("Chipset", "query")
        self.assertIn("output", r)
        self.assertIn("已截断", r["output"])
        self.assertLess(len(r["output"]), vmware_ext._MAX_VMCLI_OUTPUT + 200)

    def test_text_is_clipped_once(self):
        orig = vm_mcp.MAX_TEXT
        try:
            vm_mcp.MAX_TEXT = 300
            once = vm_mcp._text("X" * 1000)["content"][0]["text"]
            self.assertIn("中间省略", once)
            twice = vm_mcp._text(once, preclipped=True)["content"][0]["text"]
            self.assertEqual(once, twice, "显式声明已截断后不应二次截断")
            self.assertLessEqual(len(once), 600)
            # 读取器自己的"已截断"只代表 4MB/8MB 上限，仍要受 MCP 预算二次收敛
            reader_capped = "响应体过大，已截断\n" + "Y" * 1000
            self.assertIn("中间省略",
                          vm_mcp._text(reader_capped)["content"][0]["text"])
            # 回归：正文里出现"中间省略"不能让超长响应绕过预算。
            # 旧实现靠内容猜"是否已截断"，客户机脚本输出这四个字就能绕过。
            forged = "中间省略\n" + "Z" * 1000
            out = vm_mcp._text(forged)["content"][0]["text"]
            self.assertLessEqual(len(out), 600)
            self.assertNotEqual(out, forged)
        finally:
            vm_mcp.MAX_TEXT = orig


    def test_clip_hint_in_output_cannot_bypass_budget(self):
        """正文含"中间省略"不能冒充已截断文本——旧实现因此可被脚本绕过。"""
        orig = vm_mcp.MAX_TEXT
        try:
            vm_mcp.MAX_TEXT = 200
            for forged in ("中间省略", "响应体过大，已截断", "HTTP 响应超过"):
                with self.subTest(hint=forged):
                    payload = forged + "\n" + "Z" * 1000
                    out = vm_mcp._text(payload)["content"][0]["text"]
                    self.assertLessEqual(len(out), 600)
                    self.assertNotEqual(out, payload)
        finally:
            vm_mcp.MAX_TEXT = orig


class TestSnapshotArgSafety(unittest.TestCase):
    """快照名会作为 vmrun 位置参数，空值/控制字符必须在入口挡住。"""

    def test_snapshot_names_are_validated_before_vmrun(self):
        vm = VM.__new__(VM)
        vm.cfg = {"vmx": "C:\\VM\\x.vmx"}
        vm.verbose = False
        calls = []
        vm._vmrun_raw = lambda *a, **kw: calls.append(a) or (0, "")
        bad = ("snap\nname", "snap\tname", "   ", "")
        for name in bad:
            with self.subTest(name=name):
                with self.assertRaises(VMError):
                    vm.snapshot_create(name)
                with self.assertRaises(VMError):
                    vm.snapshot_revert(name, confirm=True)
                with self.assertRaises(VMError):
                    vm.snapshot_delete(name, confirm=True)
        self.assertEqual(calls, [], "非法快照名不能产生任何 vmrun 调用")


class TestBatchRollback(unittest.TestCase):
    """并行批量投递中途失败时，不能把已落盘的前半批留给常驻 agent 执行。"""

    def test_pending_jobs_are_removed_when_later_submit_fails(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            in_dir = root / "in"
            in_dir.mkdir()
            vm = VM.__new__(VM)
            vm.cfg = {"default_timeout": 10, "prefer_direct": False}
            vm.verbose = False
            vm.in_dir = in_dir
            vm.ensure_layout = lambda: None
            vm.log = lambda *a: None
            vm.agent_alive = lambda: True

            def fake_submit(script, name=None):
                if "second" in script:
                    raise VMError("投递失败")
                job = "first"
                (in_dir / (job + ".ps1")).write_text(script, encoding="utf-8")
                return job

            vm.submit = fake_submit
            with self.assertRaisesRegex(VMError, "投递失败"):
                vm.batch(["first", "second"], parallel=True)
            self.assertFalse((in_dir / "first.ps1").exists(),
                             "整批失败时不能留下未触发的半个批次")


class TestRound43Hardening(unittest.TestCase):
    """第四十三轮：配置类型、清理结果、模糊匹配、执行器触发与 CLI 错误路径。"""

    def test_init_requires_vmx(self):
        with self.assertRaisesRegex(VMError, "vmx"):
            VM({"share": {"host_root": "C:/share"}})

    def test_doctor_tolerates_wrong_guest_type(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            vm = VM.__new__(VM)
            vm.cfg = {"vmx": "x.vmx", "guest": "oops"}
            vm.verbose = False
            vm.host_root = Path(td)
            vm.power = lambda a: {"state": "stopped"}
            vm.vnc_alive = lambda: False
            vm.ensure_layout = lambda: None
            vm.direct_available = lambda: False
            vm.agent_alive = lambda: False
            report = vm.doctor()
            self.assertIn("checks", report)
            direct = next(c for c in report["checks"] if c["name"] == "直连通道")
            self.assertIn("未配置 guest 凭据", direct["detail"])

    def test_clean_reports_failed_deletions(self):
        import tempfile
        from unittest import mock
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out = root / "out"
            out.mkdir()
            done = out / "old.done"
            done.write_text("0", encoding="utf-8")
            log = out / "old.txt"
            log.write_text("output", encoding="utf-8")
            old = __import__("time").time() - 7200
            os.utime(done, (old, old))
            os.utime(log, (old, old))
            vm = VM.__new__(VM)
            vm.cfg = {}
            vm.verbose = False
            vm.out_dir, vm.run_dir = out, root / "run"
            vm.ensure_layout = lambda: None
            vm.log = lambda *a: None
            with mock.patch("pathlib.Path.unlink", side_effect=OSError("file locked")):
                r = vm.clean(hours=0, keep=0)
            self.assertFalse(r["ok"], "删除失败时不能仍报 ok=true")
            self.assertEqual(r["removed"], 0)
            self.assertTrue(r["failed"])
            self.assertIn("file locked", r["failed"][0]["error"])

    def test_guest_path_outside_root_is_vmerror(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            vm = VM.__new__(VM)
            vm.host_root = Path(td)
            vm.share = {"guest_root": "C:\\share"}
            with self.assertRaisesRegex(VMError, "不在共享盘内"):
                vm.guest_path(Path(td) / ".." / "outside.txt")

    def test_vm_list_rejects_unknown_source(self):
        vm = VM.__new__(VM)
        vm.cfg = {}
        with self.assertRaisesRegex(VMError, "source"):
            vm.vm_list("bogus")

    def test_vm_use_ambiguous_match_returns_candidates(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            a = Path(td) / "vmA.vmx"
            b = Path(td) / "vmB.vmx"
            a.write_text("", encoding="utf-8")
            b.write_text("", encoding="utf-8")
            vm = VM.__new__(VM)
            vm.cfg = {"vmx": str(a)}
            vm.verbose = False
            vm._power_cache = None
            vm.vm_list = lambda *args, **kw: {"vms": [
                {"name": "vmA", "path": str(a), "source": "scan"},
                {"name": "vmB", "path": str(b), "source": "rest"}]}
            r = vm.vm_use("vm")
            self.assertFalse(r["ok"])
            self.assertEqual(len(r["candidates"]), 2)
            self.assertEqual(vm.cfg["vmx"], str(a), "歧义时不能偷偷切换目标")

    def test_dispatch_helpers_reject_non_string_actions(self):
        vm = VM.__new__(VM)
        vm.cfg = {}
        with self.assertRaisesRegex(VMError, "group"):
            vm.hardware(None, "query")
        with self.assertRaisesRegex(VMError, "action"):
            vm.tools_action(123)
        with self.assertRaisesRegex(VMError, "action"):
            vm.template_action(123)
        with self.assertRaisesRegex(VMError, "group"):
            vm.rest_action(None, "list")

    def test_batch_no_trigger_rolls_back_and_reports(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            in_dir = Path(td) / "in"
            in_dir.mkdir()
            vm = VM.__new__(VM)
            vm.cfg = {"prefer_direct": False, "default_timeout": 5}
            vm.verbose = False
            vm.in_dir = in_dir
            vm.ensure_layout = lambda: None
            vm.log = lambda *a: None
            vm.launch = lambda: None
            vm.agent_alive = lambda: False

            def fake_submit(script, name=None):
                (in_dir / "job1.ps1").write_text(script, encoding="utf-8")
                return "job1"

            vm.submit = fake_submit
            r = vm.batch(["whoami"], parallel=True)
            self.assertFalse(r["ok"])
            self.assertFalse(r["triggered"])
            self.assertIn("均无法触发", r["error"])
            self.assertFalse((in_dir / "job1.ps1").exists())

    def test_cli_wraps_value_and_os_errors(self):
        import argparse
        from unittest import mock
        parser = argparse.ArgumentParser()
        parser.add_argument("--config")
        parser.set_defaults(func=lambda vm, a: 0, verbose=False)
        for exc, label in ((ValueError("bad port"), "参数错误"),
                           (OSError("disk busy"), "系统错误")):
            with self.subTest(label=label):
                class Boom:
                    def __init__(self, *a, **kw):
                        raise exc
                with mock.patch.object(vmctl, "build_parser", return_value=parser), \
                        mock.patch.object(vmctl.Config, "load", return_value={}), \
                        mock.patch.object(vmctl, "VM", Boom), \
                        mock.patch("builtins.print") as pr:
                    self.assertEqual(vmctl.main(["--config", "x"]), 2)
                texts = [str(c) for c in pr.call_args_list]
                self.assertTrue(any(label in t for t in texts), texts)

    def test_agent_script_validates_interval_and_lock(self):
        text = (ROOT / "guest" / "agent.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("if ($IntervalSeconds -lt 1)", text)
        self.assertIn("if ($IntervalSeconds -gt 3600)", text)
        self.assertIn("CommandLine -like '*agent.ps1*'", text)
        # 锁文件 PID 必须先做纯数字校验再拼进 WQL，否则共享盘上的损坏内容会
        # 造成注入/误判；确认为数字后才用 [long] 转换并约束到合法 PID 范围。
        self.assertIn("^[0-9]+$", text)
        self.assertIn("[long]$oldPid", text)
        self.assertIn("4294967295", text)
        # 校验必须发生在 WQL 拼接之前（顺序不能反）。
        self.assertLess(text.index("^[0-9]+$"), text.index('Filter "ProcessId='))


class TestRound100Hardening(unittest.TestCase):
    """第 100+ 点优化：核心层校验 helper、脱敏、竞态容错、配置规范化。"""

    def setUp(self):
        global mock
        from unittest import mock as _mock
        mock = _mock

    def test_safe_text_rejects_types_control_chars_and_oversize(self):
        for bad in (None, 123, ["x"]):
            with self.subTest(bad=bad), self.assertRaises(VMError):
                VM._safe_text(bad, "x")
        with self.assertRaises(VMError):
            VM._safe_text("a\nb", "x")
        with self.assertRaises(VMError):
            VM._safe_text("x" * 10, "x", max_len=5)
        self.assertEqual(VM._safe_text("  ok  ", "x"), "  ok  ")
        self.assertEqual(VM._safe_text("", "x", allow_empty=True), "")

    def test_safe_timeout_and_int(self):
        for bad in (0, -1, float("nan"), float("inf"), "abc", True, 10 ** 9):
            with self.subTest(bad=bad), self.assertRaises(VMError):
                VM._safe_timeout(bad, "t", maximum=100)
        self.assertEqual(VM._safe_timeout("5", "t"), 5.0)
        for bad in (True, 1.5, "x", -1, 10 ** 12):
            with self.subTest(bad=bad), self.assertRaises(VMError):
                VM._safe_int(bad, "n", maximum=100)
        self.assertEqual(VM._safe_int("3", "n"), 3)

    def test_click_validates_coordinates(self):
        vm = VM.__new__(VM)
        for bad in (-1, 70000, "abc", True):
            with self.subTest(bad=bad), self.assertRaises(VMError):
                vm.click(bad, 0)
        with self.assertRaises(VMError):
            vm.click(1, 2, button=9)

    def test_type_text_rejects_non_ascii_and_prompts_paste(self):
        vm = VM.__new__(VM)
        with self.assertRaisesRegex(VMError, "paste_text"):
            vm.type_text("中文")

    def test_key_rejects_empty_combo(self):
        vm = VM.__new__(VM)
        with self.assertRaises(VMError):
            vm.key("   ")

    def test_guest_paths_reject_control_chars(self):
        vm = VM.__new__(VM)
        vm.cfg = {"vmx": "C:\\x.vmx"}
        vm._vmrun_raw = mock.Mock(return_value={"ok": True, "rc": 0, "out": ""})
        for fn in (vm.guest_file_exists, vm.guest_dir_exists, vm.guest_list_dir,
                   vm.guest_file_delete):
            with self.subTest(fn=fn.__name__), self.assertRaises(VMError):
                fn("C:\\a\nb")
        vm._vmrun_raw.assert_not_called()

    def test_variable_and_device_reject_control_chars(self):
        vm = VM.__new__(VM)
        vm.cfg = {"vmx": "C:\\x.vmx"}
        vm._vmrun_raw = mock.Mock(return_value={"ok": True, "rc": 0, "out": ""})
        with self.assertRaises(VMError):
            vm.variable_read("bad\nname")
        with self.assertRaises(VMError):
            vm.device_switch("dev\x00ice", confirm=True)
        vm._vmrun_raw.assert_not_called()

    def test_power_rejects_non_string_action(self):
        vm = VM.__new__(VM)
        vm.cfg = {"vmx": "C:\\x.vmx"}
        with self.assertRaises(VMError):
            vm.power(["status"])

    def test_vmkdir_security_helpers(self):
        """_safe_child_name 的保留名与结尾点空格在批量校验中仍生效。"""
        for bad in ("CON", "nul.txt", "com1", "a.", "b.."):
            with self.subTest(bad=bad), self.assertRaises(VMError):
                VM._safe_child_name(bad, "name")

    def test_read_result_handles_oserror(self):
        vm = VM.__new__(VM)
        vm.out_dir = Path(tempfile.mkdtemp())
        done = vm.out_dir / "j.done"
        done.write_text("0", encoding="utf-8")
        original = Path.read_text
        def boom(self, *a, **k):
            if self.name == "j.done":
                raise OSError("locked")
            return original(self, *a, **k)
        with mock.patch.object(Path, "read_text", boom):
            self.assertIsNone(vm._read_result("j"))

    def test_vmrun_direct_redacts_credentials(self):
        vm = VM.__new__(VM)
        vm.cfg = {"guest": {"user": "u", "password": "SUPERSECRET"},
                  "vmx": "C:\\x.vmx"}
        vm.verbose = False
        with mock.patch("vmcore.subprocess.run") as run:
            run.return_value = mock.Mock(
                returncode=0,
                stdout="error used password SUPERSECRET here",
                stderr="")
            with mock.patch("vmcore.find_vmrun", return_value=Path("C:\\vmrun.exe")), \
                    mock.patch.object(VM, "direct_available", return_value=True):
                _, out = vm._vmrun_direct("whoami")
        self.assertNotIn("SUPERSECRET", out)
        self.assertIn("***", out)

    def test_normalize_timing_config(self):
        vm = VM.__new__(VM)
        vm.cfg = {"default_timeout": "fast", "launch_retries": -5,
                  "agent_heartbeat_seconds": float("nan"), "type_delay": 999}
        vm._normalize_timing_config()
        self.assertEqual(vm.cfg["default_timeout"], 120.0)
        self.assertEqual(vm.cfg["launch_retries"], 3)
        self.assertEqual(vm.cfg["agent_heartbeat_seconds"], 10.0)
        self.assertEqual(vm.cfg["type_delay"], 0.012)

    def test_vmcli_positive_and_rest_power_state(self):
        with self.assertRaises(ValueError):
            vmware_ext.VMCli._positive(0, "x")
        with self.assertRaises(ValueError):
            vmware_ext.VMCli._positive(True, "x")
        self.assertEqual(vmware_ext.VMCli._positive("4", "x"), 4)
        with self.assertRaises(ValueError):
            vmware_ext.VMwareRest(timeout=float("inf"))
        rest = vmware_ext.VMwareRest()
        r = rest.power_set("vm-1", "bogus")
        self.assertFalse(r["ok"])
        self.assertIn("state", r["error"])

    def test_http_server_script_validates_params(self):
        text = (ROOT / "guest" / "http_server.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("if ($Port -lt 1 -or $Port -gt 65535)", text)
        self.assertIn("if ($ExecTimeoutSec -lt 1", text)
        self.assertIn("if ($MaxBodyKB -lt 1", text)
        rtext = (ROOT / "guest" / "r.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("$null -ne $output", rtext)
        atext = (ROOT / "guest" / "agent.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("Remove-Item -LiteralPath $LockF", atext)

    def test_mcp_tools_call_requires_name(self):
        vm = mock.Mock()
        r = vm_mcp.handle(vm, {"jsonrpc": "2.0", "id": 1,
                               "method": "tools/call", "params": {"arguments": {}}})
        self.assertEqual(r["error"]["code"], -32602)

    def test_mcp_number_string_overflow_guard(self):
        vm = mock.Mock()
        r = vm_mcp.handle(vm, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": "vm_result",
                                          "arguments": {"job": "j", "head": "9" * 100}}})
        text = r["result"]["content"][0]["text"]
        self.assertIn("过长", text)


if __name__ == "__main__":
    unittest.main()
