# -*- coding: utf-8 -*-
"""
第 200 轮系统化加固回归测试（零依赖，标准库 unittest）。

覆盖本轮修复的真实缺陷与系统性契约：
  * _nonneg 超大整数 OverflowError / maximum 上限
  * Unicode 危险控制字符（双向覆盖、零宽、同形斜杠）分级拦截
  * _as_bool 对 NaN/Infinity 的处理
  * CLI stdin 读入上限、空批量命令拒绝
  * pid / head / tail / retries 上限
  * helper 拒绝非 VMError 异常泄漏
  * MCP 协议合规与数值/枚举边界
  * 破坏性操作确认闸门
  * 输出预算与凭据脱敏

运行：python -m unittest discover -s tests -v
"""
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import vm_mcp
import vmware_ext
from vmcore import VM, Config, VMError, _as_bool


def _vm(**cfg_overrides):
    cfg = Config.load(str(ROOT / "config.example.json"))
    cfg["share"]["host_root"] = tempfile.mkdtemp()
    for k, v in cfg_overrides.items():
        cfg[k] = v
    return VM(cfg)


class TestNonnegOverflowAndBounds(unittest.TestCase):
    """_nonneg 的 OverflowError 修复与 maximum 上限。"""

    def test_huge_positive_int_integer_no_overflow(self):
        # 10**400 曾触发 math.isfinite(int) 的 OverflowError
        r = VM._nonneg(10 ** 400, "x", integer=True)
        self.assertEqual(r, 10 ** 400)

    def test_huge_negative_int_integer_no_overflow(self):
        with self.assertRaises(VMError):
            VM._nonneg(-(10 ** 400), "x", integer=True)

    def test_huge_int_from_string_no_overflow(self):
        r = VM._nonneg("9" * 500, "x", integer=True)
        self.assertEqual(len(str(r)), 500)

    def test_huge_power_of_two_no_overflow(self):
        r = VM._nonneg(2 ** 2000, "x", integer=True)
        self.assertEqual(r, 2 ** 2000)

    def test_maximum_enforced(self):
        with self.assertRaises(VMError):
            VM._nonneg(100, "x", integer=True, maximum=50)

    def test_maximum_boundary_allowed(self):
        self.assertEqual(VM._nonneg(50, "x", integer=True, maximum=50), 50)

    def test_float_nan_rejected(self):
        with self.assertRaises(VMError):
            VM._nonneg(float("nan"), "x")

    def test_float_inf_rejected(self):
        with self.assertRaises(VMError):
            VM._nonneg(float("inf"), "x")

    def test_bool_rejected(self):
        with self.assertRaises(VMError):
            VM._nonneg(True, "x", integer=True)

    def test_fractional_float_rejected_when_integer(self):
        with self.assertRaises(VMError):
            VM._nonneg(1.5, "x", integer=True)

    def test_negative_rejected(self):
        with self.assertRaises(VMError):
            VM._nonneg(-1, "x")

    def test_zero_allowed(self):
        self.assertEqual(VM._nonneg(0, "x"), 0)


class TestPidBounds(unittest.TestCase):
    """guest_kill 的 PID 上限（曾把 400 位串传给 vmrun）。"""

    def test_huge_pid_rejected(self):
        vm = _vm()
        with self.assertRaises(VMError):
            vm.guest_kill(10 ** 400, confirm=True)

    def test_500_digit_pid_rejected(self):
        vm = _vm()
        with self.assertRaises(VMError):
            vm.guest_kill("9" * 500, confirm=True)

    def test_pid_above_u32_rejected(self):
        vm = _vm()
        with self.assertRaises(VMError):
            vm.guest_kill(2 ** 32, confirm=True)

    def test_pid_zero_rejected(self):
        vm = _vm()
        with self.assertRaises(VMError):
            vm.guest_kill(0, confirm=True)

    def test_negative_pid_rejected(self):
        vm = _vm()
        with self.assertRaises(VMError):
            vm.guest_kill(-1, confirm=True)


class TestRetriesBounds(unittest.TestCase):
    """retries 上限（曾让 range(1, 10**9) 成事实死循环）。"""

    def test_huge_retries_rejected(self):
        vm = _vm()
        from unittest import mock
        with mock.patch.object(vm, "submit", return_value="j"), \
             mock.patch.object(vm, "direct_available", return_value=False), \
             mock.patch.object(vm, "agent_alive", return_value=False):
            with self.assertRaises(VMError):
                vm.run("'x'", retries=10 ** 9, timeout=1)

    def test_retries_just_above_cap_rejected(self):
        vm = _vm()
        with self.assertRaises(VMError):
            VM._nonneg(10001, "retries", integer=True, maximum=10000)


class TestHeadTailBounds(unittest.TestCase):
    """result 的 head/tail 上限。"""

    def test_huge_head_rejected(self):
        vm = _vm()
        with self.assertRaises(VMError):
            vm.result("j", head=10 ** 400)

    def test_huge_tail_rejected(self):
        vm = _vm()
        with self.assertRaises(VMError):
            vm.result("j", tail=10 ** 400)


class TestUnicodeSafety(unittest.TestCase):
    """危险 Unicode 字符分级拦截：控制类全场景拒绝，同形类仅路径场景拒绝。"""

    DANGER_CTRL = ["\u202e", "\u200b", "\u200d", "\ufeff", "\u2028", "\u2029",
                   "\u0085", "\u00ad", "\u2066", "\u2069"]
    CONFUSABLE = ["\uff0f", "\uff3c", "\u00a0"]

    def test_child_name_rejects_all_danger_ctrl(self):
        for ch in self.DANGER_CTRL:
            with self.subTest(ch=hex(ord(ch))), self.assertRaises(VMError):
                VM._safe_child_name("a" + ch + "b")

    def test_child_name_rejects_confusables(self):
        for ch in self.CONFUSABLE:
            with self.subTest(ch=hex(ord(ch))), self.assertRaises(VMError):
                VM._safe_child_name("a" + ch + "b")

    def test_vmrun_arg_rejects_all_danger_ctrl(self):
        for ch in self.DANGER_CTRL:
            with self.subTest(ch=hex(ord(ch))), self.assertRaises(VMError):
                VM._safe_vmrun_arg("a" + ch + "b", "n")

    def test_vmrun_arg_rejects_confusables(self):
        for ch in self.CONFUSABLE:
            with self.subTest(ch=hex(ord(ch))), self.assertRaises(VMError):
                VM._safe_vmrun_arg("a" + ch + "b", "n")

    def test_safe_text_rejects_danger_ctrl(self):
        for ch in self.DANGER_CTRL:
            with self.subTest(ch=hex(ord(ch))), self.assertRaises(VMError):
                VM._safe_text("a" + ch + "b", "t")

    def test_safe_text_allows_confusables_in_chinese_text(self):
        # 中文正文里的全角标点/不换行空格是合法的，不能误伤 paste/script
        for ch in self.CONFUSABLE:
            with self.subTest(ch=hex(ord(ch))):
                VM._safe_text("中文" + ch + "文本", "t")

    def test_error_message_contains_codepoint(self):
        with self.assertRaises(VMError) as cm:
            VM._safe_child_name("a\u202eb")
        self.assertIn("U+202E", str(cm.exception))

    def test_normal_unicode_names_allowed(self):
        for name in ["报告.txt", "测试_2026.ps1", "résumé.docx", "日本語.md"]:
            with self.subTest(name=name):
                self.assertEqual(VM._safe_child_name(name), name)


class TestAsBoolNonFinite(unittest.TestCase):
    """_as_bool 对 NaN/Infinity 的回退。"""

    def test_nan_falls_back_to_default_false(self):
        self.assertIs(_as_bool(float("nan"), False), False)

    def test_inf_falls_back_to_default_false(self):
        self.assertIs(_as_bool(float("inf"), False), False)

    def test_neg_inf_falls_back_to_default_true(self):
        self.assertIs(_as_bool(float("-inf"), True), True)

    def test_true_strings(self):
        for s in ("true", "TRUE", "1", "yes", "on", "enabled", " true "):
            with self.subTest(s=s):
                self.assertIs(_as_bool(s, False), True)

    def test_false_strings(self):
        for s in ("false", "FALSE", "0", "no", "off", "disabled", " 0 "):
            with self.subTest(s=s):
                self.assertIs(_as_bool(s, True), False)

    def test_unknown_falls_back(self):
        self.assertIs(_as_bool("maybe", False), False)
        self.assertIs(_as_bool("maybe", True), True)

    def test_bool_passthrough(self):
        self.assertIs(_as_bool(True, False), True)
        self.assertIs(_as_bool(False, True), False)

    def test_empty_falls_back(self):
        self.assertIs(_as_bool("", True), True)
        self.assertIs(_as_bool(None, False), False)


class TestUnboundedReadCaps(unittest.TestCase):
    """CLI stdin 读入上限与空批量拒绝（契约以源码常量验证）。"""

    def test_stdin_read_uses_capped_buffer(self):
        text = (ROOT / "vmctl.py").read_text(encoding="utf-8")
        self.assertIn("_MAX_SCRIPT_BYTES", text)
        self.assertIn("stdin.buffer.read(_MAX_SCRIPT_BYTES + 1)", text)

    def test_stdin_read_script_has_limit_error(self):
        text = (ROOT / "vmctl.py").read_text(encoding="utf-8")
        self.assertIn("stdin 脚本过大", text)

    def test_batch_stdin_has_limit_error(self):
        text = (ROOT / "vmctl.py").read_text(encoding="utf-8")
        self.assertIn("批量命令输入过大", text)

    def test_batch_empty_rejected(self):
        text = (ROOT / "vmctl.py").read_text(encoding="utf-8")
        self.assertIn("批量命令为空", text)

    def test_max_script_bytes_is_8mb(self):
        import vmctl
        self.assertEqual(vmctl._MAX_SCRIPT_BYTES, 8 * 1024 * 1024)


class TestNoExceptionLeaks(unittest.TestCase):
    """畸形输入下所有 core helper 只抛 VMError，不泄漏底层异常。"""

    WEIRD = [None, True, 10 ** 400, 2 ** 5000, float("nan"), float("inf"),
             -1, "", [], {}, "9" * 500]

    def test_safe_int_no_leak(self):
        for w in self.WEIRD:
            with self.subTest(w=repr(w)[:20]):
                try:
                    VM._safe_int(w, "x")
                except VMError:
                    pass
                except Exception as e:
                    self.fail(f"泄漏 {type(e).__name__}: {w!r}")

    def test_safe_port_no_leak(self):
        for w in self.WEIRD:
            with self.subTest(w=repr(w)[:20]):
                try:
                    VM._safe_port(w, "x")
                except VMError:
                    pass
                except Exception as e:
                    self.fail(f"泄漏 {type(e).__name__}: {w!r}")

    def test_safe_timeout_no_leak(self):
        for w in self.WEIRD:
            with self.subTest(w=repr(w)[:20]):
                try:
                    VM._safe_timeout(w, "x")
                except VMError:
                    pass
                except Exception as e:
                    self.fail(f"泄漏 {type(e).__name__}: {w!r}")

    def test_safe_text_no_leak(self):
        for w in self.WEIRD:
            with self.subTest(w=repr(w)[:20]):
                try:
                    VM._safe_text(w, "x")
                except VMError:
                    pass
                except Exception as e:
                    self.fail(f"泄漏 {type(e).__name__}: {w!r}")

    def test_safe_action_no_leak(self):
        for w in self.WEIRD:
            with self.subTest(w=repr(w)[:20]):
                try:
                    VM._safe_action(w, "x")
                except VMError:
                    pass
                except Exception as e:
                    self.fail(f"泄漏 {type(e).__name__}: {w!r}")

    def test_nonneg_no_leak(self):
        for w in self.WEIRD:
            with self.subTest(w=repr(w)[:20]):
                try:
                    VM._nonneg(w, "x", integer=True)
                except VMError:
                    pass
                except Exception as e:
                    self.fail(f"泄漏 {type(e).__name__}: {w!r}")

    def test_vmrun_arg_no_leak(self):
        for w in self.WEIRD:
            with self.subTest(w=repr(w)[:20]):
                try:
                    VM._safe_vmrun_arg(w, "x")
                except VMError:
                    pass
                except Exception as e:
                    self.fail(f"泄漏 {type(e).__name__}: {w!r}")

    def test_child_name_no_leak(self):
        for w in self.WEIRD:
            with self.subTest(w=repr(w)[:20]):
                try:
                    VM._safe_child_name(w)
                except VMError:
                    pass
                except Exception as e:
                    self.fail(f"泄漏 {type(e).__name__}: {w!r}")


class TestMcpProtocolCompliance(unittest.TestCase):
    """JSON-RPC 2.0 合规边界。"""

    def setUp(self):
        self.vm = _vm()

    def _h(self, req):
        return vm_mcp.handle(self.vm, req)

    def test_invalid_jsonrpc_rejected(self):
        r = self._h({"jsonrpc": 2.0, "method": "ping", "id": 1})
        self.assertEqual(r["error"]["code"], -32600)

    def test_missing_method_rejected(self):
        r = self._h({"jsonrpc": "2.0", "id": 1})
        self.assertEqual(r["error"]["code"], -32600)

    def test_blank_method_rejected(self):
        r = self._h({"jsonrpc": "2.0", "method": "   ", "id": 1})
        self.assertEqual(r["error"]["code"], -32600)

    def test_bool_id_rejected(self):
        r = self._h({"jsonrpc": "2.0", "method": "ping", "id": True})
        self.assertEqual(r["error"]["code"], -32600)

    def test_array_id_rejected(self):
        r = self._h({"jsonrpc": "2.0", "method": "ping", "id": []})
        self.assertEqual(r["error"]["code"], -32600)

    def test_float_nan_id_rejected(self):
        r = self._h({"jsonrpc": "2.0", "method": "ping", "id": float("nan")})
        self.assertEqual(r["error"]["code"], -32600)

    def test_explicit_null_id_gets_response(self):
        r = self._h({"jsonrpc": "2.0", "method": "ping", "id": None})
        self.assertIsNotNone(r)
        self.assertIn("result", r)

    def test_notification_gets_no_response(self):
        r = self._h({"jsonrpc": "2.0", "method": "ping"})
        self.assertIsNone(r)

    def test_array_params_rejected(self):
        r = self._h({"jsonrpc": "2.0", "method": "ping", "id": 1, "params": [1, 2]})
        self.assertEqual(r["error"]["code"], -32602)

    def test_string_params_rejected(self):
        r = self._h({"jsonrpc": "2.0", "method": "ping", "id": 1, "params": "x"})
        self.assertEqual(r["error"]["code"], -32602)

    def test_unknown_method(self):
        r = self._h({"jsonrpc": "2.0", "method": "no_such", "id": 1})
        self.assertEqual(r["error"]["code"], -32601)

    def test_tools_call_empty_name(self):
        r = self._h({"jsonrpc": "2.0", "method": "tools/call", "id": 1,
                     "params": {"name": ""}})
        self.assertEqual(r["error"]["code"], -32602)

    def test_tools_call_array_arguments(self):
        r = self._h({"jsonrpc": "2.0", "method": "tools/call", "id": 1,
                     "params": {"name": "vm_status", "arguments": []}})
        self.assertEqual(r["error"]["code"], -32602)

    def test_tools_call_no_arguments_defaults_empty(self):
        r = self._h({"jsonrpc": "2.0", "method": "tools/call", "id": 1,
                     "params": {"name": "vm_status"}})
        self.assertIn("result", r)

    def test_initialize_defaults_protocol(self):
        r = self._h({"jsonrpc": "2.0", "method": "initialize", "id": 1, "params": {}})
        self.assertIn("protocolVersion", r["result"])

    def test_all_responses_serializable(self):
        reqs = [
            {"jsonrpc": "2.0", "method": "ping", "id": 1},
            {"jsonrpc": "2.0", "method": "tools/list", "id": 2},
            {"jsonrpc": "2.0", "method": "no_such", "id": 3},
            {"jsonrpc": "2.0", "method": "tools/call", "id": 4,
             "params": {"name": "vm_status"}},
        ]
        for req in reqs:
            with self.subTest(method=req["method"]):
                json.dumps(self._h(req))


class TestConfirmGates(unittest.TestCase):
    """破坏性操作在不确认时返回预览（直接调 VM 类）。"""

    def setUp(self):
        self.vm = _vm()

    def test_snapshot_revert_preview(self):
        r = self.vm.snapshot_revert("s")
        self.assertTrue(r.get("preview"))

    def test_snapshot_delete_preview(self):
        r = self.vm.snapshot_delete("s")
        self.assertTrue(r.get("preview"))

    def test_copy_to_preview(self):
        import tempfile
        p = tempfile.NamedTemporaryFile(delete=False)
        p.write(b"x"); p.close()
        r = self.vm.guest_copy_to(p.name, "C:\\b")
        self.assertTrue(r.get("preview"))

    def test_copy_from_preview(self):
        r = self.vm.guest_copy_from("C:\\a", tempfile.mktemp())
        self.assertTrue(r.get("preview"))

    def test_file_delete_preview(self):
        r = self.vm.guest_file_delete("C:\\a")
        self.assertTrue(r.get("preview"))

    def test_mkdir_preview(self):
        r = self.vm.guest_mkdir("C:\\a")
        self.assertTrue(r.get("preview"))

    def test_rmdir_preview(self):
        r = self.vm.guest_rmdir("C:\\a")
        self.assertTrue(r.get("preview"))

    def test_rename_preview(self):
        r = self.vm.guest_rename("C:\\a", "C:\\b")
        self.assertTrue(r.get("preview"))

    def test_kill_preview(self):
        r = self.vm.guest_kill(1)
        self.assertTrue(r.get("preview"))

    def test_variable_write_preview(self):
        r = self.vm.variable_write("n", "v")
        self.assertTrue(r.get("preview"))

    def test_device_switch_preview(self):
        r = self.vm.device_switch("dev")
        self.assertTrue(r.get("preview"))

    def test_clone_preview(self):
        r = self.vm.vm_clone("C:\\d.vmx")
        self.assertTrue(r.get("preview"))

    def test_upgrade_preview(self):
        r = self.vm.vm_upgrade()
        self.assertTrue(r.get("preview"))

    def test_create_preview(self):
        r = self.vm.vm_create("n", "C:\\d")
        self.assertTrue(r.get("preview"))

    def test_confirm_false_string_not_acknowledged(self):
        # bool("false") 是 True，_as_bool 必须把它当成"未确认"
        r = self.vm.guest_file_delete("C:\\a", confirm="false")
        self.assertTrue(r.get("preview"))

    def test_confirm_zero_not_acknowledged(self):
        r = self.vm.guest_file_delete("C:\\a", confirm=0)
        self.assertTrue(r.get("preview"))


class TestReadOnlyPathsNeedNoConfirm(unittest.TestCase):
    """只读查询不应误触发确认闸门。"""

    def setUp(self):
        self.vm = _vm()

    def test_snapshot_list_readonly(self):
        from unittest import mock
        with mock.patch.object(self.vm, "_vmrun_raw", return_value={"ok": True, "out": ""}):
            r = self.vm.snapshot_list()
            self.assertNotIn("preview", r)

    def test_hardware_query_readonly(self):
        from unittest import mock
        with mock.patch.object(self.vm, "vmcli") as cli:
            cli.return_value.chipset_query.return_value = {"ok": True}
            r = self.vm.hardware("chipset", "query")
            self.assertNotIn("preview", r)

    def test_power_status_readonly(self):
        from unittest import mock
        with mock.patch.object(self.vm, "_vmrun", return_value=(0, "")):
            r = self.vm.power("status")
            self.assertNotIn("preview", r)


class TestJsonRpcConstantsRejected(unittest.TestCase):
    """非标准 JSON 常量在入口被拒绝。"""

    def test_config_rejects_nan_constant(self):
        import tempfile
        p = Path(tempfile.mktemp(suffix=".json"))
        p.write_text('{"vmx": NaN}', encoding="utf-8")
        with self.assertRaises(VMError):
            Config.load(str(p))

    def test_config_rejects_infinity(self):
        import tempfile
        p = Path(tempfile.mktemp(suffix=".json"))
        p.write_text('{"vmx": Infinity}', encoding="utf-8")
        with self.assertRaises(VMError):
            Config.load(str(p))

    def test_config_rejects_overflow_number(self):
        import tempfile
        p = Path(tempfile.mktemp(suffix=".json"))
        p.write_text('{"default_timeout": 1e400}', encoding="utf-8")
        with self.assertRaises(VMError):
            Config.load(str(p))

    def test_config_rejects_non_dict_top(self):
        import tempfile
        p = Path(tempfile.mktemp(suffix=".json"))
        p.write_text('[1,2,3]', encoding="utf-8")
        with self.assertRaises(VMError):
            Config.load(str(p))

    def test_deeply_nested_config_no_recursion_error(self):
        # 2000 层嵌套曾让 _reject_nonfinite/_expand 递归抛 RecursionError
        import tempfile
        p = Path(tempfile.mktemp(suffix=".json"))
        depth = 2000
        p.write_text('{"a":' * depth + '1' + '}' * depth, encoding="utf-8")
        try:
            Config.load(str(p))
        except RecursionError:
            self.fail("深层嵌套配置泄漏 RecursionError")
        except VMError:
            pass  # 也可能因结构不符合业务校验而被拒，但不应是 RecursionError

    def test_expand_iterative_preserves_structure(self):
        import os
        os.environ["_VMMCP_TEST_EXPAND"] = "EXPANDED"
        try:
            src = {"a": "${_VMMCP_TEST_EXPAND}",
                   "list": ["x", {"b": "${_VMMCP_TEST_EXPAND}", "c": [1, 2]}]}
            out = Config._expand(src)
            self.assertEqual(out["a"], "EXPANDED")
            self.assertEqual(out["list"][0], "x")
            self.assertEqual(out["list"][1]["b"], "EXPANDED")
            self.assertEqual(out["list"][1]["c"], [1, 2])
        finally:
            os.environ.pop("_VMMCP_TEST_EXPAND", None)

    def test_expand_deep_no_recursion(self):
        src = {"a": {}}
        cur = src["a"]
        for _ in range(2000):
            cur["a"] = {}
            cur = cur["a"]
        try:
            Config._expand(src)
        except RecursionError:
            self.fail("_expand 递归溢出")

    def test_config_error_log_truncates_huge_value(self):
        # 手滑写 10**400 时启动日志不该刷几 KB
        import io, contextlib
        c = Config.load(str(ROOT / "config.example.json"))
        c["mcp_max_text"] = 10 ** 400
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            vm_mcp.apply_config_defaults(c)
        self.assertLess(len(buf.getvalue()), 400)
        self.assertIn("共 401 字符", buf.getvalue())

    def test_short_repr_helper(self):
        self.assertEqual(vm_mcp._short_repr("abc"), "'abc'")
        out = vm_mcp._short_repr("x" * 100)
        self.assertIn("...(", out)
        self.assertLess(len(out), 100)


class TestResultHeadTail(unittest.TestCase):
    """result 的 head/tail 字符切片边界。"""

    def setUp(self):
        self.vm = _vm()
        self.vm.ensure_layout()
        job = "jheadtail"
        (self.vm.out_dir / (job + ".done")).write_text("0", encoding="utf-8")
        (self.vm.out_dir / (job + ".txt")).write_text("0123456789", encoding="utf-8")

    def test_no_slice_returns_full(self):
        r = self.vm.result("jheadtail")
        self.assertEqual(r["output"], "0123456789")
        self.assertFalse(r["truncated"])

    def test_head_only(self):
        r = self.vm.result("jheadtail", head=3)
        self.assertEqual(r["output"], "012")
        self.assertTrue(r["truncated"])

    def test_tail_only(self):
        r = self.vm.result("jheadtail", tail=3)
        self.assertEqual(r["output"], "789")
        self.assertTrue(r["truncated"])

    def test_head_tail_no_overlap(self):
        r = self.vm.result("jheadtail", head=3, tail=3)
        self.assertIn("中间省略", r["output"])
        self.assertTrue(r["output"].startswith("012"))
        self.assertTrue(r["output"].endswith("789"))

    def test_head_tail_overlap_returns_full(self):
        # head+tail >= total 时返回全文、不标记截断（避免重复输出中间段）
        r = self.vm.result("jheadtail", head=8, tail=8)
        self.assertEqual(r["output"], "0123456789")
        self.assertFalse(r["truncated"])

    def test_head_exceeds_total(self):
        r = self.vm.result("jheadtail", head=100)
        self.assertEqual(r["output"], "0123456789")
        self.assertFalse(r["truncated"])

    def test_total_chars_reported(self):
        r = self.vm.result("jheadtail", head=3)
        self.assertEqual(r["total_chars"], 10)


class TestOutputBudget(unittest.TestCase):
    """输出截断与序列化安全。"""

    def test_clip_truncates_long_text(self):
        # 用超过 MAX_TEXT 的文本，确保触发截断
        out = vm_mcp._clip("x" * (vm_mcp.MAX_TEXT + 10000))
        self.assertLess(len(out), vm_mcp.MAX_TEXT + 10000)
        self.assertIn("中间省略", out)

    def test_clip_handles_surrogates(self):
        r = vm_mcp._text("\ud800" * 100)
        json.dumps(r)  # 不应抛异常

    def test_clip_safe_cut_odd_backslash(self):
        self.assertEqual(vm_mcp._safe_cut("abc\\"), "abc")

    def test_clip_safe_cut_even_backslash(self):
        self.assertEqual(vm_mcp._safe_cut("abc\\\\"), "abc\\\\")

    def test_text_preclipped_skips_clip(self):
        long = "x" * (vm_mcp.MAX_TEXT + 1000)
        r = vm_mcp._text(long, preclipped=True)
        self.assertEqual(len(r["content"][0]["text"]), len(long))

    def test_is_error_flag(self):
        self.assertTrue(vm_mcp._text("x", True)["isError"])
        self.assertFalse(vm_mcp._text("x", False)["isError"])


class TestCredentialRedaction(unittest.TestCase):
    """凭据不得出现在日志/输出。"""

    def test_vmrun_direct_redacts_password(self):
        from unittest import mock
        vm = _vm()
        vm.cfg["guest"] = {"user": "u", "password": "SECRET123"}
        vm.cfg["vmx"] = tempfile.mktemp(suffix=".vmx")
        Path(vm.cfg["vmx"]).write_text("", encoding="utf-8")
        fake_vmrun = tempfile.mktemp(suffix=".exe")
        Path(fake_vmrun).write_text("", encoding="utf-8")
        with mock.patch("vmcore.find_vmrun", return_value=Path(fake_vmrun)), \
             mock.patch("subprocess.run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="pw=SECRET123 ok", stderr="")
            rc, out = vm._vmrun_direct("'x'")
            self.assertNotIn("SECRET123", out)
            self.assertIn("***", out)

    def test_http_config_token_not_in_status(self):
        vm = _vm()
        vm.cfg["http"] = {"host": "127.0.0.1", "port": 8080, "token": "TOK123"}
        import unittest.mock as mock
        r = vm_mcp.call_tool(vm, "vm_http", {"action": "status"})
        text = r["content"][0]["text"]
        self.assertNotIn("TOK123", text)
        self.assertIn("token_set", text)


class TestCliSplitCommands(unittest.TestCase):
    """CLI 分号切分的引号/转义处理。"""

    def test_simple_split(self):
        import vmctl
        self.assertEqual(vmctl._split_ps_commands("a;b;c"), ["a", "b", "c"])

    def test_semicolon_in_single_quote(self):
        import vmctl
        self.assertEqual(vmctl._split_ps_commands("Write-Output 'a;b'; whoami"),
                         ["Write-Output 'a;b'", "whoami"])

    def test_escaped_semicolon(self):
        import vmctl
        # 反引号转义的分号不是分隔符，只有裸分号切分
        self.assertEqual(vmctl._split_ps_commands("a`;b;c"), ["a`;b", "c"])

    def test_unclosed_quote_raises(self):
        import vmctl
        with self.assertRaises(ValueError):
            vmctl._split_ps_commands("Write-Output 'abc")

    def test_trailing_backtick_raises(self):
        import vmctl
        with self.assertRaises(ValueError):
            vmctl._split_ps_commands("abc`")

    def test_empty_segments_skipped(self):
        import vmctl
        self.assertEqual(vmctl._split_ps_commands("a;;;b"), ["a", "b"])


class TestGuestScriptContracts(unittest.TestCase):
    """guest PowerShell 脚本的关键安全约束（静态校验）。"""

    def test_http_server_token_ordinal_compare(self):
        t = (ROOT / "guest" / "http_server.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("[StringComparison]::Ordinal", t)

    def test_http_server_get_only_probe(self):
        t = (ROOT / "guest" / "http_server.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("HttpMethod -eq 'GET'", t)

    def test_http_server_body_cap(self):
        t = (ROOT / "guest" / "http_server.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("MaxBodyKB", t)
        self.assertIn("413", t)

    def test_http_server_child_process_isolation(self):
        t = (ROOT / "guest" / "http_server.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("ProcessStartInfo", t)
        self.assertIn("$proc.ExitCode", t)

    def test_agent_clamps_interval(self):
        t = (ROOT / "guest" / "agent.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("-lt 1", t)
        self.assertIn("-gt 3600", t)

    def test_agent_lock_cleanup(self):
        t = (ROOT / "guest" / "agent.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("Remove-Item -LiteralPath $LockF", t)

    def test_r_uses_last_exitcode(self):
        t = (ROOT / "guest" / "r.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("$global:LASTEXITCODE", t)

    def test_all_ps1_have_bom(self):
        for p in (ROOT / "guest").glob("*.ps1"):
            with self.subTest(file=p.name):
                self.assertTrue(p.read_bytes().startswith(b"\xef\xbb\xbf"),
                                f"{p.name} 缺少 UTF-8 BOM")

    def test_r_ps1_atomic_done_publish(self):
        # .done 原子发布 + 先清 run 再写 done，消除主机读到半截退出码/同名误判
        t = (ROOT / "guest" / "r.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("$doneTmp", t)
        self.assertIn("Move-Item -LiteralPath $doneTmp", t)
        self.assertLess(t.index("Remove-Item -LiteralPath $run"),
                        t.index("Move-Item -LiteralPath $doneTmp"),
                        "应先清 run 再发布 .done")

    def test_setup_tools_atomic_report(self):
        t = (ROOT / "guest" / "setup_tools.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("function Write-ReportAtomic", t)
        self.assertIn("Write-ReportAtomic $ShareReport", t)
        self.assertNotIn("ConvertTo-Json -Depth 6 | Out-File -LiteralPath $ShareReport", t)


class TestRestAndExtValidation(unittest.TestCase):
    """vmware_ext 的数值/枚举校验。"""

    def test_rest_port_rejects_bool(self):
        with self.assertRaises(ValueError):
            vmware_ext.safe_rest_port(True)

    def test_rest_port_rejects_overflow(self):
        with self.assertRaises(ValueError):
            vmware_ext.safe_rest_port(70000)

    def test_rest_port_accepts_float_string(self):
        self.assertEqual(vmware_ext.safe_rest_port("8080"), 8080)

    def test_rest_port_rejects_huge(self):
        with self.assertRaises(ValueError):
            vmware_ext.safe_rest_port("9" * 500)

    def test_vmcli_positive_rejects_zero(self):
        with self.assertRaises(ValueError):
            vmware_ext.VMCli._positive(0, "x")

    def test_vmcli_positive_rejects_bool(self):
        with self.assertRaises(ValueError):
            vmware_ext.VMCli._positive(True, "x")

    def test_vmcli_positive_rejects_huge(self):
        with self.assertRaises(ValueError):
            vmware_ext.VMCli._positive(10 ** 400, "x")

    def test_vmcli_nonneg_type_allows_zero(self):
        self.assertEqual(vmware_ext.VMCli._nonneg_type(0), 0)

    def test_vmcli_nonneg_type_rejects_negative(self):
        with self.assertRaises(ValueError):
            vmware_ext.VMCli._nonneg_type(-1)

    def test_vmcli_nonneg_type_rejects_over_64(self):
        with self.assertRaises(ValueError):
            vmware_ext.VMCli._nonneg_type(65)

    def test_rest_power_state_validation(self):
        r = vmware_ext.VMwareRest().power_set("vm-1", "bogus")
        self.assertFalse(r["ok"])
        self.assertIn("state", r["error"])

    def test_rest_update_requires_param(self):
        r = vmware_ext.VMwareRest().vm_update("vm-1")
        self.assertFalse(r["ok"])

    def test_rest_update_rejects_zero_cpu(self):
        r = vmware_ext.VMwareRest().vm_update("vm-1", cpu=0)
        self.assertFalse(r["ok"])

    def test_portforward_rejects_bad_protocol(self):
        rest = vmware_ext.VMwareRest()
        with self.assertRaises(ValueError):
            rest.portforward_set("vmnet8", "icmp", 80, "1.2.3.4", 80)


if __name__ == "__main__":
    unittest.main()
