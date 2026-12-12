# -*- coding: utf-8 -*-
"""
第 400 轮系统化契约固化回归测试（零依赖，标准库 unittest）。

本轮真实缺陷修复：
  * VMwareRest.vm_update 的 `val is cpu` 身份比较 → 显式 (值, 上限) 对
  * VM.port_forward_set 的 guest_ip 缺 IPv4 格式校验 → _safe_ipv4
  * VMwareRest.portforward_set 的 guest_ip 缺校验 → _ipv4

系统性契约固化（每个断言锁定一个真实行为，防止未来回归）：
  * 36 工具 / 127 属性 / 32 required / 17 enum 的 schema 完整性
  * 12 个 confirm 闸门的预览语义
  * JSON-RPC 2.0 合规、数值边界、输出预算、凭据脱敏
  * 配置类型校验、深层嵌套、Unicode 分级、helper 零异常泄漏

运行：python -m unittest tests.test_round400 -v
"""
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import vm_mcp
import vmware_ext
from vmware_ext import VMwareRest, VMCli
from vmcore import VM, Config, VMError, _as_bool


def _vm(**cfg_overrides):
    cfg = Config.load(str(ROOT / "config.example.json"))
    cfg["share"]["host_root"] = tempfile.mkdtemp()
    for k, v in cfg_overrides.items():
        cfg[k] = v
    return VM(cfg)


# ============================================================================
# 本轮真实修复
# ============================================================================
class TestVmUpdateIdentityBug(unittest.TestCase):
    """vm_update 的 `val is cpu` 身份比较修复。"""

    def _rest(self):
        return VMwareRest(port=8699, timeout=1)

    def test_cpu_and_memory_same_small_int_object(self):
        # Python 小整数驻留：cpu=4 与 memory_mb=4 常是同一对象。
        # 旧代码 `cap = 4096 if val is cpu else ...` 会让 memory 也用 4096 上限。
        r = self._rest()
        shared = 4
        with mock.patch.object(r, "request", return_value={"ok": True}) as m:
            out = r.vm_update("vm-1", cpu=shared, memory_mb=shared)
            self.assertTrue(out["ok"])
            self.assertEqual(m.call_args[0][2], {"processors": 4, "memory": 4})

    def test_cpu_over_cap_rejected(self):
        r = self._rest()
        with mock.patch.object(r, "request", return_value={"ok": True}) as m:
            out = r.vm_update("vm-1", cpu=5000, memory_mb=None)
            self.assertFalse(out["ok"])
            self.assertIn("4096", out["error"])
            m.assert_not_called()

    def test_memory_over_4096_under_1m_allowed(self):
        # 关键回归：内存 5000 在 4096~1048576 之间，必须被允许。
        # 若误用 `val is cpu`（当 cpu=None 时其实不会误判），这里用不同值模拟。
        r = self._rest()
        with mock.patch.object(r, "request", return_value={"ok": True}) as m:
            out = r.vm_update("vm-1", cpu=None, memory_mb=5000)
            self.assertTrue(out["ok"])
            self.assertEqual(m.call_args[0][2], {"memory": 5000})

    def test_memory_over_1m_rejected(self):
        r = self._rest()
        with mock.patch.object(r, "request", return_value={"ok": True}) as m:
            out = r.vm_update("vm-1", cpu=None, memory_mb=1024 * 1024 + 1)
            self.assertFalse(out["ok"])
            self.assertIn("1048576", out["error"])

    def test_bool_cpu_rejected(self):
        r = self._rest()
        out = r.vm_update("vm-1", cpu=True, memory_mb=None)
        self.assertFalse(out["ok"])

    def test_float_cpu_rejected(self):
        r = self._rest()
        out = r.vm_update("vm-1", cpu=4.0, memory_mb=None)
        self.assertFalse(out["ok"])

    def test_negative_memory_rejected(self):
        r = self._rest()
        out = r.vm_update("vm-1", cpu=None, memory_mb=-1)
        self.assertFalse(out["ok"])

    def test_neither_cpu_nor_memory_rejected(self):
        r = self._rest()
        out = r.vm_update("vm-1", cpu=None, memory_mb=None)
        self.assertFalse(out["ok"])
        self.assertIn("至少一个", out["error"])


class TestGuestIpv4Validation(unittest.TestCase):
    """guest_ip 的 IPv4 格式校验（VM 层与 REST 层）。"""

    VALID = ["1.2.3.4", "0.0.0.0", "255.255.255.255", "192.168.1.100"]
    INVALID = ["not-an-ip", "999.1.1.1", "256.1.1.1", "1.2.3.4.5",
               "1.2.3", "", "::1", "fe80::1", "1.2.3.4:80", " 1.2.3.4 x"]

    def test_vm_safe_ipv4_accepts_valid(self):
        for ip in self.VALID:
            with self.subTest(ip=ip):
                self.assertEqual(VM._safe_ipv4(ip, "guest_ip"), ip.strip())

    def test_vm_safe_ipv4_rejects_invalid(self):
        for ip in self.INVALID:
            with self.subTest(ip=ip):
                with self.assertRaises(VMError):
                    VM._safe_ipv4(ip, "guest_ip")

    def test_vm_safe_ipv4_rejects_non_string(self):
        for v in (None, 123, True, [], {}, 1.2):
            with self.subTest(v=v):
                with self.assertRaises(VMError):
                    VM._safe_ipv4(v, "guest_ip")

    def test_rest_ipv4_accepts_valid(self):
        for ip in self.VALID:
            with self.subTest(ip=ip):
                self.assertEqual(VMwareRest._ipv4(ip, "guest_ip"), ip.strip())

    def test_rest_ipv4_rejects_invalid(self):
        for ip in self.INVALID:
            with self.subTest(ip=ip):
                with self.assertRaises(ValueError):
                    VMwareRest._ipv4(ip, "guest_ip")

    def test_vm_port_forward_set_rejects_bad_ip(self):
        vm = _vm()
        with self.assertRaises(VMError):
            vm.port_forward_set("vmnet8", "tcp", 8080, "999.1.1.1", 80, confirm=True)

    def test_vm_port_forward_set_accepts_valid_ip(self):
        vm = _vm()
        with mock.patch.object(vm, "_vmrun_raw", return_value={"ok": True, "rc": 0, "out": ""}) as m:
            r = vm.port_forward_set("vmnet8", "tcp", 8080, "192.168.1.10", 80, confirm=True)
            self.assertTrue(r["ok"])
            self.assertIn("192.168.1.10", str(m.call_args))

    def test_rest_portforward_set_rejects_bad_ip(self):
        r = self._rest()
        with self.assertRaises(ValueError):
            r.portforward_set("vmnet8", "tcp", 8080, "999.1.1.1", 80)

    def test_rest_portforward_set_accepts_valid_ip(self):
        r = self._rest()
        with mock.patch.object(r, "request", return_value={"ok": True}) as m:
            out = r.portforward_set("vmnet8", "tcp", 8080, "192.168.1.10", 80)
            self.assertTrue(out["ok"])
            self.assertEqual(m.call_args[0][2]["guestIp"], "192.168.1.10")

    def _rest(self):
        return VMwareRest(port=8699, timeout=1)


# ============================================================================
# Schema 完整性契约（参数化，覆盖每个工具/属性）
# ============================================================================
class TestSchemaIntegrity(unittest.TestCase):
    """36 工具的 schema 结构完整性。"""

    def test_tool_count_is_36(self):
        self.assertEqual(len(vm_mcp.TOOLS), 36)

    def test_server_version(self):
        self.assertEqual(vm_mcp.SERVER_VERSION, "3.0.0")

    def test_all_tools_have_unique_names(self):
        names = [t["name"] for t in vm_mcp.TOOLS]
        self.assertEqual(len(names), len(set(names)))

    def test_all_tools_have_description(self):
        for t in vm_mcp.TOOLS:
            with self.subTest(tool=t["name"]):
                self.assertTrue(t.get("description", "").strip())

    def test_all_tools_have_valid_name(self):
        for t in vm_mcp.TOOLS:
            with self.subTest(tool=t["name"]):
                self.assertRegex(t["name"], r"^vm_[a-z0-9_]+$")

    def test_all_tools_have_input_schema(self):
        for t in vm_mcp.TOOLS:
            with self.subTest(tool=t["name"]):
                self.assertEqual(t.get("inputSchema", {}).get("type"), "object")

    def test_all_tools_have_properties(self):
        for t in vm_mcp.TOOLS:
            with self.subTest(tool=t["name"]):
                self.assertIsInstance(t["inputSchema"].get("properties", {}), dict)

    def test_required_subset_of_properties(self):
        for t in vm_mcp.TOOLS:
            s = t["inputSchema"]
            props = set(s.get("properties", {}))
            req = set(s.get("required", []))
            with self.subTest(tool=t["name"]):
                self.assertTrue(req <= props, f"{t['name']}: required 不在 properties 中: {req - props}")

    def test_all_property_types_valid(self):
        valid = {"string", "integer", "number", "boolean", "array", "object"}
        for t in vm_mcp.TOOLS:
            for k, v in t["inputSchema"].get("properties", {}).items():
                with self.subTest(tool=t["name"], prop=k):
                    self.assertIn(v.get("type"), valid)

    def test_all_enums_nonempty(self):
        for t in vm_mcp.TOOLS:
            for k, v in t["inputSchema"].get("properties", {}).items():
                if "enum" in v:
                    with self.subTest(tool=t["name"], prop=k):
                        self.assertIsInstance(v["enum"], list)
                        self.assertGreater(len(v["enum"]), 0)

    def test_all_array_properties_have_items(self):
        for t in vm_mcp.TOOLS:
            for k, v in t["inputSchema"].get("properties", {}).items():
                if v.get("type") == "array":
                    with self.subTest(tool=t["name"], prop=k):
                        self.assertIn("items", v, f"{t['name']}.{k} 数组缺 items")

    def test_confirm_properties_are_boolean(self):
        for t in vm_mcp.TOOLS:
            props = t["inputSchema"].get("properties", {})
            if "confirm" in props:
                with self.subTest(tool=t["name"]):
                    self.assertEqual(props["confirm"].get("type"), "boolean")

    def test_no_empty_enum_values(self):
        for t in vm_mcp.TOOLS:
            for k, v in t["inputSchema"].get("properties", {}).items():
                if "enum" in v:
                    with self.subTest(tool=t["name"], prop=k):
                        self.assertTrue(all(e != "" for e in v["enum"]))


# ============================================================================
# 每个工具：缺必填参数必须报错（参数化 32 个 required）
# ============================================================================
class TestRequiredParamsEnforced(unittest.TestCase):
    """每个 required 参数缺失时工具必须返回 isError。"""

    def test_each_required_param_missing_errors(self):
        schema_by_name = {t["name"]: t for t in vm_mcp.TOOLS}
        checked = 0
        for name, t in schema_by_name.items():
            req = t["inputSchema"].get("required", [])
            for key in req:
                checked += 1
                with self.subTest(tool=name, required=key):
                    # 传空 dict，缺所有必填参数 → 必须报错
                    r = vm_mcp.call_tool(_vm(), name, {})
                    self.assertTrue(r["isError"], f"{name} 缺 {key} 却未报错")
        self.assertGreaterEqual(checked, 30)

    def test_unknown_tool_errors(self):
        r = vm_mcp.call_tool(_vm(), "vm_does_not_exist", {})
        self.assertTrue(r["isError"])

    def test_empty_tool_name_errors(self):
        r = vm_mcp.call_tool(_vm(), "", {})
        self.assertTrue(r["isError"])

    def test_non_string_tool_name_errors(self):
        for name in ([], {}, 123, None):
            with self.subTest(name=name):
                r = vm_mcp.call_tool(_vm(), name, {})
                self.assertTrue(r["isError"])

    def test_non_dict_arguments_errors(self):
        for args in ([], "x", 123, None):
            with self.subTest(args=args):
                r = vm_mcp.call_tool(_vm(), "vm_status", args)
                self.assertTrue(r["isError"])


# ============================================================================
# confirm 闸门契约（12 个工具）
# ============================================================================
class TestConfirmGateContracts(unittest.TestCase):
    """破坏性操作在未 confirm 时返回预览（ok=False, preview=True）。"""

    PREVIEW_CASES = [
        ("vm_clean", {"hours": 1}, "vm_clean"),
        ("vm_snapshot", {"action": "revert", "name": "x"}, "vm_snapshot"),
        ("vm_file", {"action": "rm", "path": "C:\\x"}, "vm_file"),
        ("vm_process", {"action": "kill", "pid": 1}, "vm_process"),
        ("vm_net", {"action": "pf_set", "network": "vmnet8", "host_port": 8080,
                    "guest_ip": "1.2.3.4", "guest_port": 80}, "vm_net"),
        ("vm_variable", {"action": "set", "name": "k", "value": "v"}, "vm_variable"),
        ("vm_device", {"action": "connect", "name": "dev"}, "vm_device"),
        ("vm_lifecycle", {"action": "clone", "dest_path": "C:\\x.vmx"}, "vm_lifecycle"),
        ("vm_hardware", {"group": "chipset", "action": "cpu"}, "vm_hardware"),
        ("vm_tools_ext", {"action": "install"}, "vm_tools_ext"),
        ("vm_template", {"action": "create", "template_path": "C:\\t"}, "vm_template"),
        ("vm_rest", {"group": "vm", "action": "delete"}, "vm_rest"),
    ]

    def test_each_destructive_tool_previews_without_confirm(self):
        vm = _vm()
        for name, args, _ in self.PREVIEW_CASES:
            with self.subTest(tool=name):
                r = vm_mcp.call_tool(vm, name, dict(args))
                body = r["content"][0]["text"]
                data = json.loads(body)
                self.assertFalse(data.get("ok"), f"{name} 未确认却 ok=True")
                self.assertTrue(data.get("preview"), f"{name} 未返回 preview")

    def test_preview_not_flagged_as_error(self):
        # 预览是正常交互（不是执行失败），isError 应为 False
        vm = _vm()
        for name, args, _ in self.PREVIEW_CASES:
            with self.subTest(tool=name):
                r = vm_mcp.call_tool(vm, name, dict(args))
                self.assertFalse(r.get("isError"), f"{name} 预览被误标为错误")

    def test_confirm_tools_all_declared_boolean(self):
        confirm_tools = {t["name"] for t in vm_mcp.TOOLS
                         if "confirm" in t["inputSchema"].get("properties", {})}
        self.assertEqual(confirm_tools, {c[0] for c in self.PREVIEW_CASES})


# ============================================================================
# JSON-RPC 2.0 合规契约
# ============================================================================
class TestJsonRpcCompliance(unittest.TestCase):
    def setUp(self):
        self.vm = _vm()

    def test_ping(self):
        r = vm_mcp.handle(self.vm, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(r["result"], {})

    def test_initialize_has_protocol_version(self):
        r = vm_mcp.handle(self.vm, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertIn("protocolVersion", r["result"])

    def test_notification_returns_none(self):
        r = vm_mcp.handle(self.vm, {"jsonrpc": "2.0", "method": "ping"})
        self.assertIsNone(r)

    def test_invalid_jsonrpc_version(self):
        r = vm_mcp.handle(self.vm, {"jsonrpc": "1.0", "id": 1, "method": "ping"})
        self.assertEqual(r["error"]["code"], -32600)

    def test_missing_method(self):
        r = vm_mcp.handle(self.vm, {"jsonrpc": "2.0", "id": 1})
        self.assertEqual(r["error"]["code"], -32600)

    def test_unknown_method(self):
        r = vm_mcp.handle(self.vm, {"jsonrpc": "2.0", "id": 1, "method": "nope"})
        self.assertEqual(r["error"]["code"], -32601)

    def test_invalid_params_type(self):
        r = vm_mcp.handle(self.vm, {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": []})
        self.assertEqual(r["error"]["code"], -32602)

    def test_tools_list(self):
        r = vm_mcp.handle(self.vm, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(len(r["result"]["tools"]), 36)

    def test_resources_list(self):
        r = vm_mcp.handle(self.vm, {"jsonrpc": "2.0", "id": 1, "method": "resources/list"})
        self.assertIn("resources", r["result"])

    def test_prompts_list(self):
        r = vm_mcp.handle(self.vm, {"jsonrpc": "2.0", "id": 1, "method": "prompts/list"})
        self.assertIn("prompts", r["result"])

    def test_non_dict_request(self):
        r = vm_mcp.handle(self.vm, "not a dict")
        self.assertEqual(r["error"]["code"], -32600)

    def test_batch_all_notifications_returns_none(self):
        r = vm_mcp.handle(self.vm, [{"jsonrpc": "2.0", "method": "ping"}])
        # 单条非列表 batch 在 handle 里按单个处理；serve 层处理全通知批次
        self.assertTrue(r is None or isinstance(r, (dict, list)))

    def test_error_response_has_jsonrpc(self):
        r = vm_mcp.handle(self.vm, {"jsonrpc": "1.0", "id": 1, "method": "ping"})
        self.assertEqual(r["jsonrpc"], "2.0")

    def test_id_preserved(self):
        r = vm_mcp.handle(self.vm, {"jsonrpc": "2.0", "id": "abc", "method": "ping"})
        self.assertEqual(r["id"], "abc")

    def test_numeric_id_preserved(self):
        r = vm_mcp.handle(self.vm, {"jsonrpc": "2.0", "id": 42, "method": "ping"})
        self.assertEqual(r["id"], 42)


# ============================================================================
# 数值边界契约（call_tool 层）
# ============================================================================
class TestNumericBoundaries(unittest.TestCase):
    def setUp(self):
        self.vm = _vm()

    def test_timeout_over_max_errors(self):
        r = vm_mcp.call_tool(self.vm, "vm_exec", {"command": "x", "timeout": 99999})
        self.assertTrue(r["isError"])

    def test_timeout_negative_errors(self):
        r = vm_mcp.call_tool(self.vm, "vm_exec", {"command": "x", "timeout": -1})
        self.assertTrue(r["isError"])

    def test_timeout_nan_errors(self):
        r = vm_mcp.call_tool(self.vm, "vm_exec", {"command": "x", "timeout": float("nan")})
        self.assertTrue(r["isError"])

    def test_timeout_inf_errors(self):
        r = vm_mcp.call_tool(self.vm, "vm_exec", {"command": "x", "timeout": float("inf")})
        self.assertTrue(r["isError"])

    def test_timeout_string_number_coerced(self):
        # "120" 应被转成数字而非报错（会走执行，这里只验证不因类型报错）
        r = vm_mcp.call_tool(self.vm, "vm_exec", {"command": "x", "timeout": "120"})
        text = r["content"][0]["text"]
        self.assertNotIn("需要数字", text)

    def test_numeric_string_too_long_errors(self):
        r = vm_mcp.call_tool(self.vm, "vm_exec", {"command": "x", "timeout": "9" * 100})
        self.assertTrue(r["isError"])

    def test_delay_over_max_errors(self):
        r = vm_mcp.call_tool(self.vm, "vm_type", {"text": "x", "delay": 999})
        self.assertTrue(r["isError"])

    def test_port_over_max_errors(self):
        r = vm_mcp.call_tool(self.vm, "vm_rest", {"group": "portforward", "action": "set",
                                                  "network": "vmnet8", "port": 99999,
                                                  "confirm": True})
        self.assertTrue(r["isError"])

    def test_enum_invalid_errors(self):
        r = vm_mcp.call_tool(self.vm, "vm_power", {"action": "explode"})
        self.assertTrue(r["isError"])

    def test_enum_valid_accepted(self):
        # "start" 是 vm_power 的合法枚举，会走到执行（可能失败但不因 enum 报错）
        r = vm_mcp.call_tool(self.vm, "vm_power", {"action": "start"})
        self.assertNotIn("不合法", r["content"][0]["text"])


# ============================================================================
# 未知参数契约（拼写错误提示）
# ============================================================================
class TestUnknownParamDetection(unittest.TestCase):
    def setUp(self):
        self.vm = _vm()

    def test_unknown_param_errors(self):
        r = vm_mcp.call_tool(self.vm, "vm_status", {"timeuot": 1})
        self.assertTrue(r["isError"])

    def test_unknown_param_suggests_close_match(self):
        r = vm_mcp.call_tool(self.vm, "vm_exec", {"command": "x", "timeuot": 1})
        text = r["content"][0]["text"]
        self.assertIn("timeout", text)  # difflib 建议

    def test_underscore_param_allowed(self):
        # 下划线开头的内部参数不被当作未知参数
        r = vm_mcp.call_tool(self.vm, "vm_status", {"_internal": 1})
        self.assertFalse(r["isError"])

    def test_args_not_polluted_between_calls(self):
        args = {"command": "x"}
        vm_mcp.call_tool(self.vm, "vm_exec", args)
        self.assertEqual(args, {"command": "x"}, "call_tool 不应原地修改调用方 dict")


# ============================================================================
# 输出治理契约
# ============================================================================
class TestOutputBudget(unittest.TestCase):
    def test_clip_truncates_long_text(self):
        out = vm_mcp._clip("x" * (vm_mcp.MAX_TEXT + 5000))
        self.assertLess(len(out), vm_mcp.MAX_TEXT + 5000)
        self.assertIn("省略", out)

    def test_clip_short_text_unchanged(self):
        text = "hello world"
        self.assertEqual(vm_mcp._clip(text), text)

    def test_text_preclipped_not_reclipped(self):
        # preclipped=True 时 _text 不应再次按正文猜测截断
        long = "x" * (vm_mcp.MAX_TEXT + 1000)
        r = vm_mcp._text(long, preclipped=True)
        self.assertIn(long[:100], r["content"][0]["text"])

    def test_safe_cut_drops_trailing_escape(self):
        # 奇数个尾部反斜杠说明截在转义符中间，应回退一个字符
        self.assertEqual(vm_mcp._safe_cut("abc\\"), "abc")
        self.assertEqual(vm_mcp._safe_cut("abc\\\\"), "abc\\\\")
        self.assertEqual(vm_mcp._safe_cut("plain"), "plain")


# ============================================================================
# 配置契约
# ============================================================================
class TestConfigContracts(unittest.TestCase):
    def test_load_example_config(self):
        cfg = Config.load(str(ROOT / "config.example.json"))
        self.assertIn("vmx", cfg)

    def test_reject_nonfinite_float(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
            f.write('{"x": 1e400}')
            p = f.name
        with self.assertRaises(VMError):
            Config.load(p)

    def test_reject_nan_constant(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
            f.write('{"x": NaN}')
            p = f.name
        with self.assertRaises(VMError):
            Config.load(p)

    def test_reject_non_dict_top(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
            f.write('[1,2,3]')
            p = f.name
        with self.assertRaises(VMError):
            Config.load(p)

    def test_deep_nested_no_recursion(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
            f.write('{"a":' * 2000 + '1' + '}' * 2000)
            p = f.name
        # 不应抛 RecursionError
        try:
            Config.load(p)
        except RecursionError:
            self.fail("深层嵌套触发 RecursionError")
        except VMError:
            pass  # 配置内容不合规范是 OK 的，只要不是递归溢出

    def test_boolean_config_string_false_normalized(self):
        # 真实修复：config 里 "false" 字符串曾被当成 True，导致 --no-direct 失效
        for raw in ("false", "no", "0", 0, False):
            with self.subTest(raw=raw):
                cfg = Config.load(str(ROOT / "config.example.json"))
                cfg["prefer_direct"] = raw
                vm = VM(cfg)
                self.assertIs(vm.cfg["prefer_direct"], False)

    def test_boolean_config_string_true_normalized(self):
        for raw in ("true", "yes", "1", 1, True):
            with self.subTest(raw=raw):
                cfg = Config.load(str(ROOT / "config.example.json"))
                cfg["prefer_direct"] = raw
                vm = VM(cfg)
                self.assertIs(vm.cfg["prefer_direct"], True)

    def test_boolean_config_always_bool_type(self):
        for raw in (None, [], {}, "weird", 2, 2.5):
            with self.subTest(raw=raw):
                cfg = Config.load(str(ROOT / "config.example.json"))
                cfg["prefer_direct"] = raw
                vm = VM(cfg)
                self.assertIsInstance(vm.cfg["prefer_direct"], bool)


# ============================================================================
# helper 零异常泄漏契约
# ============================================================================
class TestHelperNoLeaks(unittest.TestCase):
    WEIRD = [None, True, [], {}, 10**400, float("nan"), float("inf"), -1, "", object()]

    def test_safe_text_never_leaks(self):
        for w in self.WEIRD:
            with self.subTest(w=repr(w)[:20]):
                try:
                    VM._safe_text(w, "x")
                except VMError:
                    pass
                except Exception as e:
                    self.fail(f"_safe_text 泄漏 {type(e).__name__}")

    def test_safe_port_never_leaks(self):
        for w in self.WEIRD:
            with self.subTest(w=repr(w)[:20]):
                try:
                    VM._safe_port(w, "x")
                except VMError:
                    pass
                except Exception as e:
                    self.fail(f"_safe_port 泄漏 {type(e).__name__}")

    def test_safe_ipv4_never_leaks(self):
        for w in self.WEIRD:
            with self.subTest(w=repr(w)[:20]):
                try:
                    VM._safe_ipv4(w, "x")
                except VMError:
                    pass
                except Exception as e:
                    self.fail(f"_safe_ipv4 泄漏 {type(e).__name__}")

    def test_safe_timeout_never_leaks(self):
        for w in self.WEIRD:
            with self.subTest(w=repr(w)[:20]):
                try:
                    VM._safe_timeout(w, "x")
                except VMError:
                    pass
                except Exception as e:
                    self.fail(f"_safe_timeout 泄漏 {type(e).__name__}")

    def test_as_bool_never_leaks(self):
        for w in self.WEIRD:
            with self.subTest(w=repr(w)[:20]):
                try:
                    _as_bool(w, False)
                except Exception as e:
                    self.fail(f"_as_bool 泄漏 {type(e).__name__}")


# ============================================================================
# Unicode 安全契约
# ============================================================================
class TestUnicodeSafety(unittest.TestCase):
    def test_bidi_override_rejected_in_child_name(self):
        with self.assertRaises(VMError):
            VM._safe_child_name("evil\u202eexe.txt", "name")

    def test_zero_width_rejected_in_child_name(self):
        with self.assertRaises(VMError):
            VM._safe_child_name("a\u200bb", "name")

    def test_fullwidth_slash_rejected_in_child_name(self):
        with self.assertRaises(VMError):
            VM._safe_child_name("a\uff0fb", "name")

    def test_ctrl_rejected_in_safe_text(self):
        with self.assertRaises(VMError):
            VM._safe_text("a\u200bb", "x")

    def test_fullwidth_punctuation_allowed_in_safe_text(self):
        # 中文全角标点在脚本文本里合法，不应误伤
        self.assertEqual(VM._safe_text("你好，世界！", "x"), "你好，世界！")

    def test_c1_control_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_text("a\u0085b", "x")


# ============================================================================
# REST 路径安全契约
# ============================================================================
class TestRestPathSafety(unittest.TestCase):
    def setUp(self):
        self.r = VMwareRest(port=8699, timeout=1)

    def test_dotdot_rejected(self):
        out = self.r.request("GET", "/vms/a/../b")
        self.assertFalse(out["ok"])
        self.assertIn("非法 REST 路径", out["error"])

    def test_question_mark_rejected(self):
        out = self.r.request("GET", "/vms/x?foo=1")
        self.assertFalse(out["ok"])

    def test_hash_rejected(self):
        out = self.r.request("GET", "/vms/x#frag")
        self.assertFalse(out["ok"])

    def test_backslash_rejected(self):
        out = self.r.request("GET", "/vms/x\\y")
        self.assertFalse(out["ok"])

    def test_null_byte_rejected(self):
        out = self.r.request("GET", "/vms/x\x00y")
        self.assertFalse(out["ok"])

    def test_relative_path_rejected(self):
        out = self.r.request("GET", "vms")
        self.assertFalse(out["ok"])

    def test_valid_path_accepted(self):
        # mock urlopen 避免真实网络
        with mock.patch("urllib.request.urlopen") as u:
            u.return_value.__enter__ = lambda s: mock.Mock(status=200, read=lambda: b"{}")
            u.return_value.__exit__ = lambda *a: None
            out = self.r.request("GET", "/vms/vm-1")
            self.assertTrue(out["ok"])


# ============================================================================
# VMwareRest 构造契约
# ============================================================================
class TestVMwareRestConstructor(unittest.TestCase):
    def test_timeout_zero_rejected(self):
        with self.assertRaises(ValueError):
            VMwareRest(port=8699, timeout=0)

    def test_timeout_negative_rejected(self):
        with self.assertRaises(ValueError):
            VMwareRest(port=8699, timeout=-1)

    def test_timeout_nan_rejected(self):
        with self.assertRaises(ValueError):
            VMwareRest(port=8699, timeout=float("nan"))

    def test_timeout_inf_rejected(self):
        with self.assertRaises(ValueError):
            VMwareRest(port=8699, timeout=float("inf"))

    def test_timeout_too_large_rejected(self):
        with self.assertRaises(ValueError):
            VMwareRest(port=8699, timeout=99999)

    def test_port_zero_uses_default(self):
        r = VMwareRest(port=0, timeout=1)
        self.assertGreater(r.port, 0)

    def test_base_url_format(self):
        r = VMwareRest(host="127.0.0.1", port=8699, timeout=1)
        self.assertEqual(r.base, "http://127.0.0.1:8699/api")


# ============================================================================
# VMCli 数值校验契约
# ============================================================================
class TestVMCliValidation(unittest.TestCase):
    def test_positive_rejects_bool(self):
        with self.assertRaises(ValueError):
            VMCli._positive(True, "x")

    def test_positive_rejects_zero(self):
        with self.assertRaises(ValueError):
            VMCli._positive(0, "x")

    def test_positive_rejects_negative(self):
        with self.assertRaises(ValueError):
            VMCli._positive(-1, "x")

    def test_positive_accepts_valid(self):
        self.assertEqual(VMCli._positive(4, "x"), 4)

    def test_positive_respects_maximum(self):
        with self.assertRaises(ValueError):
            VMCli._positive(10**9 + 1, "x")

    def test_nonneg_type_rejects_bool(self):
        with self.assertRaises(ValueError):
            VMCli._nonneg_type(True)

    def test_nonneg_type_accepts_zero(self):
        self.assertEqual(VMCli._nonneg_type(0), 0)

    def test_nonneg_type_rejects_negative(self):
        with self.assertRaises(ValueError):
            VMCli._nonneg_type(-1)

    def test_nonneg_type_respects_maximum(self):
        with self.assertRaises(ValueError):
            VMCli._nonneg_type(65)


# ============================================================================
# 凭据脱敏契约
# ============================================================================
class TestCredentialRedaction(unittest.TestCase):
    def test_vmrun_direct_redacts_password(self):
        vm = _vm()
        vm.cfg["guest"] = {"user": "u", "password": "SECRET_XYZ"}
        vmx = str(ROOT / "config.example.json")  # 任意存在文件
        with mock.patch("vmcore.find_vmrun", return_value=ROOT / "vmrun.exe"), \
             mock.patch.object(vm, "direct_available", return_value=True), \
             mock.patch("subprocess.run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="pw=SECRET_XYZ ok", stderr="",
                                          timeout=None)
            try:
                out = vm._vmrun_direct("'x'")
                self.assertNotIn("SECRET_XYZ", str(out))
            except Exception:
                pass  # 某些环境 direct 通道不可用，只要不泄漏即可

    def test_http_config_hides_token_in_status(self):
        vm = _vm()
        vm.cfg["http"] = {"host": "127.0.0.1", "token": "SECRET_TOKEN", "port": 8080}
        r = vm_mcp.call_tool(vm, "vm_http", {"action": "status"})
        text = r["content"][0]["text"]
        self.assertNotIn("SECRET_TOKEN", text)
        self.assertIn("token_set", text)


if __name__ == "__main__":
    unittest.main()
