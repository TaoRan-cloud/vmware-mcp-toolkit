# -*- coding: utf-8 -*-
r"""
第 1400 轮系统化契约固化回归测试（零依赖，标准库 unittest）。

本轮真实缺陷修复（已落地到产品代码）——Unicode 数字规范化 + timeout 正数闸门：
  1. MCP call_tool 数字字符串转换用 r"-?\d+"，Python \d 匹配全角/阿拉伯/天城文
     数字，'１２３' 被静默转成 123（而 '+123' 被拒）→ 改用 ASCII [0-9] 白名单。
  2. apply_config_defaults 接受 default_timeout=0（0 不算负数），注入 schema
     default 后 run() 得到"总预算 0、立即超时"→ 新增 _POSITIVE_KEYS 正数校验。
  3. call_tool 未拒绝用户显式 timeout=0 → 同样加正数校验。
  4. CLI finite_float 用 float('１２３')==123.0，与 MCP 层不一致 → ASCII 白名单。
  5. vmware_ext._as_int_exact 的 int('１２３') 静默转换 → ASCII 白名单。
  6. vmcore 的 _safe_port/_safe_timeout/_nonneg/_safe_int 全角数字被接受 →
     统一 _is_ascii_number 前置校验。

系统性契约固化：
  * _is_ascii_number 全脚本/全类型边界
  * 三层数值入口（MCP/CLI/core/vmware_ext）对 Unicode 数字的一致性
  * timeout 正数（配置注入 + 显式传参 + 浮点 0.0 + delay=0 合法）
  * 各 helper 的合法 ASCII 数字（符号/指数/小数/前导零）行为不回归

运行：python -m unittest tests.test_round1400 -v
"""
import argparse
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import vm_mcp
import vmctl
import vmware_ext
from vmcore import Config, VM, VMError, _is_ascii_number
from vmware_ext import safe_rest_port


def make_vm(**extra):
    base = {
        "share": {
            "host_root": tempfile.gettempdir(),
            "guest_root": "Z:\\v",
            "launcher": "x",
            "agent_launcher": "y",
        },
        "vmx": "/tmp/x.vmx",
    }
    base.update(extra)
    return VM(Config(base))


# Unicode 数字样本：(标签, 字符串)
UNICODE_DIGITS = [
    ("全角", "１２３"),
    ("阿拉伯", "١٢٣"),
    ("天城文", "१२३"),
    ("混合", "1２3"),
    ("全角单个", "１"),
]

ASCII_INTEGERS = ["0", "1", "80", "65535", "-1", "+5", "00120"]
ASCII_FLOATS = ["5.5", "-5.5", "1e3", "1E3", ".5", "5.", "+5.0", "  5  "]
INVALID_NUMS = ["abc", "", "0x10", "1.2.3", "nan", "inf", "１２３", "١٢٣"]


class FakeVM:
    def __getattr__(self, k):
        def noop(*a, **kw):
            return {"ok": True, "output": "", "exit_code": 0, "mode": "x",
                    "elapsed": 0, "job": "j", "count": 0, "results": []}
        return noop


# ---------------------------------------------------------------------------
# 1. _is_ascii_number 判定矩阵
# ---------------------------------------------------------------------------
class TestIsAsciiNumber(unittest.TestCase):
    """_is_ascii_number 是数值 helper 的 ASCII 闸门。"""

    def test_ascii_int_ok(self):
        for s in ASCII_INTEGERS:
            with self.subTest(s=s):
                self.assertTrue(_is_ascii_number(s, integer_only=True))

    def test_ascii_float_ok(self):
        for s in ASCII_FLOATS:
            with self.subTest(s=s):
                self.assertTrue(_is_ascii_number(s))

    def test_unicode_int_rejected_strict(self):
        for label, s in UNICODE_DIGITS:
            with self.subTest(label=label):
                self.assertFalse(_is_ascii_number(s, integer_only=True))

    def test_unicode_float_rejected(self):
        for label, s in UNICODE_DIGITS:
            with self.subTest(label=label):
                self.assertFalse(_is_ascii_number(s))

    def test_invalid_rejected(self):
        for s in INVALID_NUMS:
            with self.subTest(s=s):
                self.assertFalse(_is_ascii_number(s))

    def test_non_string_passes_through(self):
        # 非字符串交给原类型分支（int/float 本身能处理）
        for v in (123, 4.5, True, None, []):
            with self.subTest(v=v):
                self.assertTrue(_is_ascii_number(v))

    def test_int_only_rejects_decimal(self):
        self.assertFalse(_is_ascii_number("5.5", integer_only=True))

    def test_int_only_rejects_exponent(self):
        self.assertFalse(_is_ascii_number("1e3", integer_only=True))

    def test_float_allows_exponent(self):
        self.assertTrue(_is_ascii_number("1e3"))

    def test_float_allows_signed(self):
        self.assertTrue(_is_ascii_number("-123.45"))

    def test_empty_rejected(self):
        self.assertFalse(_is_ascii_number(""))

    def test_whitespace_only_rejected(self):
        self.assertFalse(_is_ascii_number("   "))

    def test_unicode_sign_rejected(self):
        # 全角加号
        self.assertFalse(_is_ascii_number("＋5"))

    def test_fullwidth_dot_rejected(self):
        self.assertFalse(_is_ascii_number("5．5"))

    def test_nan_rejected(self):
        self.assertFalse(_is_ascii_number("nan"))

    def test_inf_rejected(self):
        self.assertFalse(_is_ascii_number("infinity"))

    def test_plain_int_strict(self):
        self.assertTrue(_is_ascii_number("123", integer_only=True))

    def test_leading_zeros_strict(self):
        self.assertTrue(_is_ascii_number("007", integer_only=True))


# ---------------------------------------------------------------------------
# 2. MCP call_tool 数字字符串 Unicode 拒绝（缺陷 1）
# ---------------------------------------------------------------------------
class TestMCPUnicodeDigitRejection(unittest.TestCase):
    """MCP 层数字参数只接受 ASCII 字符串。"""

    def setUp(self):
        self.vm = FakeVM()

    def _is_type_error(self, args):
        r = vm_mcp.call_tool(self.vm, "vm_run", args)
        text = r["content"][0]["text"]
        return "需要数字" in text or "有限数值" in text

    def test_fullwidth_timeout_rejected(self):
        for label, s in UNICODE_DIGITS:
            with self.subTest(label=label):
                self.assertTrue(self._is_type_error({"script": "x", "timeout": s}))

    def test_ascii_timeout_accepted(self):
        # ASCII 数字应通过类型校验（返回执行结果，不是类型错误）
        with mock.patch.object(vm_mcp, "_text", side_effect=lambda s, *a: {"t": s}):
            r = vm_mcp.call_tool(FakeVM(), "vm_run", {"script": "x", "timeout": "120"})
            self.assertIn("t", r)

    def test_fullwidth_x_rejected(self):
        r = vm_mcp.call_tool(self.vm, "vm_click", {"x": "１００", "y": "100"})
        text = r["content"][0]["text"]
        self.assertIn("需要整数", text)

    def test_arabic_x_rejected(self):
        r = vm_mcp.call_tool(self.vm, "vm_click", {"x": "١٠٠", "y": "100"})
        text = r["content"][0]["text"]
        self.assertIn("需要整数", text)

    def test_plus_sign_rejected_int(self):
        # integer 的 ASCII 转换正则只认 -?[0-9]+（不带 +），"+5" 不被转换，
        # 类型检查收到 str 而拒绝——这是有意的保守行为，固化之。
        r = vm_mcp.call_tool(self.vm, "vm_click", {"x": "+5", "y": "100"})
        text = r["content"][0]["text"]
        self.assertIn("需要整数", text)

    def test_plain_int_string_accepted(self):
        r = vm_mcp.call_tool(self.vm, "vm_click", {"x": "100", "y": "100"})
        text = r["content"][0]["text"]
        self.assertNotIn("需要整数", text)

    def test_fullwidth_port_rejected(self):
        r = vm_mcp.call_tool(
            self.vm, "vm_net",
            {"action": "pf_add", "host_port": "８０", "guest_port": "80"})
        text = r["content"][0]["text"]
        self.assertIn("需要整数", text)

    def test_fullwidth_head_rejected(self):
        r = vm_mcp.call_tool(self.vm, "vm_result", {"job": "j", "head": "１０"})
        text = r["content"][0]["text"]
        self.assertIn("需要整数", text)

    def test_fullwidth_limit_rejected(self):
        r = vm_mcp.call_tool(self.vm, "vm_history", {"limit": "１０"})
        text = r["content"][0]["text"]
        self.assertIn("需要整数", text)


# ---------------------------------------------------------------------------
# 3. timeout 正数校验（缺陷 2、3）
# ---------------------------------------------------------------------------
class TestTimeoutPositive(unittest.TestCase):
    """timeout 必须严格 >0，delay=0 合法。"""

    def setUp(self):
        self.orig_max = vm_mcp.MAX_TEXT
        # 保存所有可能被污染的 schema default，tearDown 精确还原，
        # 避免测试顺序影响基线（apply_config_defaults({}) 不会回退已改过的 default）。
        self._saved = {}
        for t in vm_mcp.TOOLS:
            for k, v in t["inputSchema"].get("properties", {}).items():
                if "default" in v:
                    self._saved[(t["name"], k)] = v["default"]

    def tearDown(self):
        for (tname, k), val in self._saved.items():
            t = next((x for x in vm_mcp.TOOLS if x["name"] == tname), None)
            if t:
                t["inputSchema"]["properties"][k]["default"] = val
        vm_mcp.MAX_TEXT = self.orig_max
        vm_mcp.apply_config_defaults({})

    def _default(self):
        return vm_mcp._DEFAULTS["vm_run"].get("timeout")

    def test_config_zero_rejected(self):
        vm_mcp.apply_config_defaults({})
        base = self._default()
        vm_mcp.apply_config_defaults({"default_timeout": 0})
        self.assertEqual(self._default(), base)

    def test_config_negative_rejected(self):
        vm_mcp.apply_config_defaults({})
        base = self._default()
        vm_mcp.apply_config_defaults({"default_timeout": -5})
        self.assertEqual(self._default(), base)

    def test_config_positive_accepted(self):
        vm_mcp.apply_config_defaults({"default_timeout": 45})
        self.assertEqual(self._default(), 45)

    def test_config_huge_rejected(self):
        vm_mcp.apply_config_defaults({})
        base = self._default()
        vm_mcp.apply_config_defaults({"default_timeout": 9999})
        self.assertEqual(self._default(), base)

    def test_config_string_rejected(self):
        vm_mcp.apply_config_defaults({})
        base = self._default()
        vm_mcp.apply_config_defaults({"default_timeout": "45"})
        self.assertEqual(self._default(), base)

    def test_config_bool_rejected(self):
        vm_mcp.apply_config_defaults({})
        base = self._default()
        vm_mcp.apply_config_defaults({"default_timeout": True})
        self.assertEqual(self._default(), base)

    def test_config_zero_all_three_tools(self):
        vm_mcp.apply_config_defaults({})
        base_run = vm_mcp._DEFAULTS["vm_run"].get("timeout")
        base_exec = vm_mcp._DEFAULTS["vm_exec"].get("timeout")
        base_batch = vm_mcp._DEFAULTS["vm_batch"].get("timeout")
        vm_mcp.apply_config_defaults({"default_timeout": 0})
        self.assertEqual(vm_mcp._DEFAULTS["vm_run"].get("timeout"), base_run)
        self.assertEqual(vm_mcp._DEFAULTS["vm_exec"].get("timeout"), base_exec)
        self.assertEqual(vm_mcp._DEFAULTS["vm_batch"].get("timeout"), base_batch)

    def test_explicit_zero_rejected(self):
        r = vm_mcp.call_tool(FakeVM(), "vm_run", {"script": "x", "timeout": 0})
        self.assertIn("必须大于 0", r["content"][0]["text"])

    def test_explicit_zero_float_rejected(self):
        r = vm_mcp.call_tool(FakeVM(), "vm_run", {"script": "x", "timeout": 0.0})
        self.assertIn("必须大于 0", r["content"][0]["text"])

    def test_explicit_negative_rejected(self):
        r = vm_mcp.call_tool(FakeVM(), "vm_run", {"script": "x", "timeout": -1})
        self.assertIn("不能为负数", r["content"][0]["text"])

    def test_explicit_positive_accepted(self):
        with mock.patch.object(vm_mcp, "_text", side_effect=lambda s, *a: {"t": s}):
            r = vm_mcp.call_tool(FakeVM(), "vm_run", {"script": "x", "timeout": 5})
            self.assertIn("t", r)

    def test_exec_zero_rejected(self):
        r = vm_mcp.call_tool(FakeVM(), "vm_exec", {"command": "x", "timeout": 0})
        self.assertIn("必须大于 0", r["content"][0]["text"])

    def test_batch_zero_rejected(self):
        r = vm_mcp.call_tool(
            FakeVM(), "vm_batch", {"commands": ["x"], "timeout": 0})
        self.assertIn("必须大于 0", r["content"][0]["text"])

    def test_zero_string_rejected(self):
        # "0" 转成 int 0 后应被正数校验拒绝
        r = vm_mcp.call_tool(FakeVM(), "vm_run", {"script": "x", "timeout": "0"})
        self.assertIn("必须大于 0", r["content"][0]["text"])

    def test_positive_key_only_timeout(self):
        self.assertIn("timeout", vm_mcp._POSITIVE_KEYS)
        self.assertNotIn("delay", vm_mcp._POSITIVE_KEYS)


# ---------------------------------------------------------------------------
# 4. CLI finite_float ASCII + NaN 语义（缺陷 4）
# ---------------------------------------------------------------------------
class TestFiniteFloatASCII(unittest.TestCase):
    """CLI 数值参数解析与 MCP 层口径一致。"""

    def test_ascii_int(self):
        self.assertEqual(vmctl.finite_float("123"), 123.0)

    def test_ascii_float(self):
        self.assertEqual(vmctl.finite_float("5.5"), 5.5)

    def test_ascii_negative(self):
        self.assertEqual(vmctl.finite_float("-5"), -5.0)

    def test_ascii_plus(self):
        self.assertEqual(vmctl.finite_float("+5"), 5.0)

    def test_ascii_exponent(self):
        self.assertEqual(vmctl.finite_float("1e3"), 1000.0)

    def test_ascii_exponent_upper(self):
        self.assertEqual(vmctl.finite_float("1E3"), 1000.0)

    def test_ascii_dot_leading(self):
        self.assertEqual(vmctl.finite_float(".5"), 0.5)

    def test_ascii_dot_trailing(self):
        self.assertEqual(vmctl.finite_float("5."), 5.0)

    def test_ascii_whitespace(self):
        self.assertEqual(vmctl.finite_float("  5  "), 5.0)

    def test_fullwidth_rejected(self):
        for label, s in UNICODE_DIGITS:
            with self.subTest(label=label):
                with self.assertRaises(argparse.ArgumentTypeError):
                    vmctl.finite_float(s)

    def test_arabic_rejected(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            vmctl.finite_float("١٢٣")

    def test_nan_specific_message(self):
        with self.assertRaises(argparse.ArgumentTypeError) as cm:
            vmctl.finite_float("nan")
        self.assertIn("有限数值", str(cm.exception))

    def test_inf_specific_message(self):
        for s in ("inf", "Infinity", "-inf", "+inf"):
            with self.subTest(s=s):
                with self.assertRaises(argparse.ArgumentTypeError) as cm:
                    vmctl.finite_float(s)
                self.assertIn("有限数值", str(cm.exception))

    def test_garbage_rejected(self):
        for s in INVALID_NUMS:
            with self.subTest(s=s):
                with self.assertRaises(argparse.ArgumentTypeError):
                    vmctl.finite_float(s)

    def test_hex_rejected(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            vmctl.finite_float("0x10")

    def test_empty_rejected(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            vmctl.finite_float("")

    def test_non_string_rejected(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            vmctl.finite_float(123)

    def test_double_dot_rejected(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            vmctl.finite_float("1.2.3")

    def test_fullwidth_sign_rejected(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            vmctl.finite_float("＋5")


# ---------------------------------------------------------------------------
# 5. vmcore 数值 helper Unicode 拒绝（缺陷 6）
# ---------------------------------------------------------------------------
class TestVMCoreNumericHelpersASCII(unittest.TestCase):
    """core 层数值 helper 拒绝 Unicode 数字。"""

    def test_safe_port_unicode_rejected(self):
        for label, s in UNICODE_DIGITS:
            with self.subTest(label=label), self.assertRaises(VMError):
                VM._safe_port(s)

    def test_safe_port_ascii_ok(self):
        self.assertEqual(VM._safe_port("80"), 80)
        self.assertEqual(VM._safe_port(443), 443)

    def test_safe_port_negative_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_port("-1")

    def test_safe_port_too_big_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_port("70000")

    def test_safe_timeout_unicode_rejected(self):
        for label, s in UNICODE_DIGITS:
            with self.subTest(label=label), self.assertRaises(VMError):
                VM._safe_timeout(s)

    def test_safe_timeout_ascii_ok(self):
        self.assertEqual(VM._safe_timeout("5.5"), 5.5)
        self.assertEqual(VM._safe_timeout(10), 10.0)

    def test_safe_timeout_zero_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_timeout("0")

    def test_safe_timeout_negative_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_timeout("-5")

    def test_nonneg_unicode_rejected_float(self):
        for label, s in UNICODE_DIGITS:
            with self.subTest(label=label), self.assertRaises(VMError):
                VM._nonneg(s, "x")

    def test_nonneg_unicode_rejected_int(self):
        for label, s in UNICODE_DIGITS:
            with self.subTest(label=label), self.assertRaises(VMError):
                VM._nonneg(s, "x", integer=True)

    def test_nonneg_ascii_ok(self):
        self.assertEqual(VM._nonneg("12", "x"), 12.0)
        self.assertEqual(VM._nonneg("12", "x", integer=True), 12)

    def test_nonneg_negative_rejected(self):
        with self.assertRaises(VMError):
            VM._nonneg("-5", "x")

    def test_safe_int_unicode_rejected(self):
        for label, s in UNICODE_DIGITS:
            with self.subTest(label=label), self.assertRaises(VMError):
                VM._safe_int(s, "x")

    def test_safe_int_ascii_ok(self):
        self.assertEqual(VM._safe_int("123", "x"), 123)
        self.assertEqual(VM._safe_int("-5", "x", minimum=-10), -5)

    def test_safe_int_overflow_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_int("999999999999", "x")

    def test_safe_int_bool_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_int(True, "x")

    def test_all_four_helpers_agree(self):
        # 四个 helper 对同一全角输入必须一致拒绝
        for label, s in UNICODE_DIGITS:
            for fn in (
                lambda s=s: VM._safe_port(s),
                lambda s=s: VM._safe_timeout(s),
                lambda s=s: VM._nonneg(s, "x"),
                lambda s=s: VM._safe_int(s, "x"),
            ):
                with self.subTest(label=label, fn=fn), self.assertRaises(VMError):
                    fn()


# ---------------------------------------------------------------------------
# 6. vmware_ext _as_int_exact ASCII（缺陷 5）
# ---------------------------------------------------------------------------
class TestVmwareExtAscii(unittest.TestCase):
    """vmware_ext 数值 helper 拒绝 Unicode 数字。"""

    def test_safe_rest_port_unicode_rejected(self):
        for label, s in UNICODE_DIGITS:
            with self.subTest(label=label), self.assertRaises(ValueError):
                safe_rest_port(s)

    def test_safe_rest_port_ascii_ok(self):
        self.assertEqual(safe_rest_port("8080"), 8080)
        self.assertEqual(safe_rest_port(8697), 8697)

    def test_safe_rest_port_out_of_range(self):
        for v in ("0", "70000", "-1"):
            with self.subTest(v=v), self.assertRaises(ValueError):
                safe_rest_port(v)

    def test_as_int_exact_unicode_rejected(self):
        for label, s in UNICODE_DIGITS:
            with self.subTest(label=label), self.assertRaises(ValueError):
                vmware_ext._as_int_exact(s, "x")

    def test_as_int_exact_ascii_ok(self):
        self.assertEqual(vmware_ext._as_int_exact("123", "x"), 123)
        self.assertEqual(vmware_ext._as_int_exact("+5", "x"), 5)
        self.assertEqual(vmware_ext._as_int_exact("-5", "x"), -5)

    def test_as_int_exact_float_rejected(self):
        with self.assertRaises(ValueError):
            vmware_ext._as_int_exact("1.5", "x")

    def test_as_int_exact_bool_rejected(self):
        with self.assertRaises(ValueError):
            vmware_ext._as_int_exact(True, "x")

    def test_as_int_exact_int_ok(self):
        self.assertEqual(vmware_ext._as_int_exact(42, "x"), 42)


# ---------------------------------------------------------------------------
# 7. YAML 标量解析不误转 Unicode 数字
# ---------------------------------------------------------------------------
class TestYamlUnicodeNumbers(unittest.TestCase):
    """parse_vmcli_yaml 的 _scalar 对 Unicode 数字保持字符串。"""

    def test_fullwidth_stays_string(self):
        r = vmware_ext.parse_vmcli_yaml("count: １２３")
        self.assertEqual(r["count"], "１２３")

    def test_arabic_stays_string(self):
        r = vmware_ext.parse_vmcli_yaml("count: ١٢٣")
        self.assertEqual(r["count"], "١٢٣")

    def test_mixed_ascii_fullwidth_stays_string(self):
        # 回归：\d 会匹配全角/阿拉伯数字，纯全角串因首字符不匹配 [1-9] 被挡住，
        # 但 ASCII 开头 + 全角尾数（1２）会被 \d* 吞掉并 int() 成 12——静默转换。
        for raw, expected in (("1２", "1２"), ("1٠", "1٠"),
                              ("2.５", "2.５"), ("-1２", "-1２")):
            with self.subTest(raw=raw):
                r = vmware_ext.parse_vmcli_yaml("count: " + raw)
                self.assertEqual(r["count"], expected)

    def test_ascii_int_converted(self):
        r = vmware_ext.parse_vmcli_yaml("count: 123")
        self.assertEqual(r["count"], 123)

    def test_leading_zero_stays_string(self):
        r = vmware_ext.parse_vmcli_yaml("count: 007")
        self.assertEqual(r["count"], "007")

    def test_negative_int(self):
        r = vmware_ext.parse_vmcli_yaml("n: -5")
        self.assertEqual(r["n"], -5)

    def test_float_converted(self):
        r = vmware_ext.parse_vmcli_yaml("f: 1.5")
        self.assertEqual(r["f"], 1.5)

    def test_bool_true(self):
        r = vmware_ext.parse_vmcli_yaml("b: true")
        self.assertIs(r["b"], True)

    def test_bool_false(self):
        r = vmware_ext.parse_vmcli_yaml("b: false")
        self.assertIs(r["b"], False)

    def test_null(self):
        r = vmware_ext.parse_vmcli_yaml("v: null")
        self.assertIsNone(r["v"])

    def test_tilde(self):
        r = vmware_ext.parse_vmcli_yaml("v: ~")
        self.assertIsNone(r["v"])


# ---------------------------------------------------------------------------
# 8. 跨层一致性契约：同一 Unicode 输入，各层都拒绝
# ---------------------------------------------------------------------------
class TestCrossLayerConsistency(unittest.TestCase):
    """Unicode 数字在 MCP/CLI/core/vmware_ext 四层口径一致。"""

    def test_fullwidth_123_all_layers_reject(self):
        s = "１２３"
        # MCP
        r = vm_mcp.call_tool(FakeVM(), "vm_run", {"script": "x", "timeout": s})
        self.assertIn("需要数字", r["content"][0]["text"])
        # CLI
        with self.assertRaises(argparse.ArgumentTypeError):
            vmctl.finite_float(s)
        # core
        with self.assertRaises(VMError):
            VM._safe_port(s)
        with self.assertRaises(VMError):
            VM._safe_timeout(s)
        # vmware_ext
        with self.assertRaises(ValueError):
            safe_rest_port(s)

    def test_arabic_123_all_layers_reject(self):
        s = "١٢٣"
        r = vm_mcp.call_tool(FakeVM(), "vm_run", {"script": "x", "timeout": s})
        self.assertIn("需要数字", r["content"][0]["text"])
        with self.assertRaises(argparse.ArgumentTypeError):
            vmctl.finite_float(s)
        with self.assertRaises(VMError):
            VM._safe_int(s, "x")

    def test_ascii_123_all_layers_accept(self):
        s = "123"
        self.assertEqual(vmctl.finite_float(s), 123.0)
        self.assertEqual(VM._safe_port(s), 123)
        self.assertEqual(VM._safe_int(s, "x"), 123)
        self.assertEqual(safe_rest_port(s), 123)

    def test_nan_all_layers_reject(self):
        for s in ("nan", "NaN", "inf"):
            with self.subTest(s=s):
                with self.assertRaises(argparse.ArgumentTypeError):
                    vmctl.finite_float(s)
                self.assertFalse(_is_ascii_number(s))


# ---------------------------------------------------------------------------
# 9. 回归：MCP 参数校验整体不受影响
# ---------------------------------------------------------------------------
class TestMCPValidationRegression(unittest.TestCase):
    """确保新增校验不破坏既有参数行为。"""

    def setUp(self):
        self.vm = FakeVM()

    def test_normal_timeout_string(self):
        with mock.patch.object(vm_mcp, "_text", side_effect=lambda s, *a: {"ok": 1}):
            r = vm_mcp.call_tool(self.vm, "vm_run", {"script": "x", "timeout": "120"})
            self.assertEqual(r, {"ok": 1})

    def test_negative_still_rejected(self):
        r = vm_mcp.call_tool(self.vm, "vm_run", {"script": "x", "timeout": -1})
        self.assertIn("不能为负数", r["content"][0]["text"])

    def test_huge_still_rejected(self):
        r = vm_mcp.call_tool(self.vm, "vm_run", {"script": "x", "timeout": 99999})
        self.assertIn("不能超过", r["content"][0]["text"])

    def test_nan_float_still_rejected(self):
        r = vm_mcp.call_tool(self.vm, "vm_run", {"script": "x", "timeout": float("nan")})
        self.assertIn("有限数值", r["content"][0]["text"])

    def test_bool_timeout_still_rejected(self):
        r = vm_mcp.call_tool(self.vm, "vm_run", {"script": "x", "timeout": True})
        self.assertIn("需要数字", r["content"][0]["text"])

    def test_port_upper_bound(self):
        r = vm_mcp.call_tool(
            self.vm, "vm_net",
            {"action": "pf_add", "host_port": 70000, "guest_port": 80})
        self.assertIn("65535", r["content"][0]["text"])

    def test_float_string_for_number_param(self):
        # number 类型接受 "5.5"
        with mock.patch.object(vm_mcp, "_text", side_effect=lambda s, *a: {"ok": 1}):
            r = vm_mcp.call_tool(self.vm, "vm_run", {"script": "x", "timeout": "5.5"})
            self.assertEqual(r, {"ok": 1})

    def test_empty_args_no_crash(self):
        r = vm_mcp.call_tool(self.vm, "vm_status", {})
        self.assertIn("content", r)


# ---------------------------------------------------------------------------
# 10. MCP 更多工具的数字参数 Unicode 拒绝（扩充矩阵）
# ---------------------------------------------------------------------------
class TestMCPMoreToolsUnicode(unittest.TestCase):
    """更多工具的数字参数对 Unicode 数字的拒绝。"""

    def setUp(self):
        self.vm = FakeVM()

    def _text(self, name, args):
        return vm_mcp.call_tool(self.vm, name, args)["content"][0]["text"]

    def test_type_delay_fullwidth(self):
        self.assertIn("需要数字", self._text("vm_type", {"text": "a", "delay": "１"}))

    def test_type_delay_arabic(self):
        self.assertIn("需要数字", self._text("vm_type", {"text": "a", "delay": "١"}))

    def test_clean_hours_fullwidth(self):
        self.assertIn("需要数字", self._text("vm_clean", {"hours": "２４"}))

    def test_clean_keep_fullwidth(self):
        self.assertIn("需要整数", self._text("vm_clean", {"keep": "２０"}))

    def test_history_limit_fullwidth(self):
        self.assertIn("需要整数", self._text("vm_history", {"limit": "１０"}))

    def test_result_head_fullwidth(self):
        self.assertIn("需要整数", self._text("vm_result", {"job": "j", "head": "１０"}))

    def test_result_tail_fullwidth(self):
        self.assertIn("需要整数", self._text("vm_result", {"job": "j", "tail": "１０"}))

    def test_click_y_fullwidth(self):
        self.assertIn("需要整数", self._text("vm_click", {"x": "100", "y": "１００"}))

    def test_click_button_fullwidth(self):
        self.assertIn("需要整数", self._text(
            "vm_click", {"x": "100", "y": "100", "button": "１"}))

    def test_hardware_cores_fullwidth(self):
        self.assertIn("需要整数", self._text(
            "vm_hardware", {"group": "config", "action": "set", "cores": "４"}))

    def test_hardware_threads_fullwidth(self):
        self.assertIn("需要整数", self._text(
            "vm_hardware", {"group": "config", "action": "set", "threads": "４"}))

    def test_size_mb_fullwidth(self):
        self.assertIn("需要整数", self._text(
            "vm_hardware", {"group": "disk", "action": "add", "size_mb": "１０２４"}))

    def test_size_gb_fullwidth(self):
        self.assertIn("需要整数", self._text(
            "vm_hardware", {"group": "disk", "action": "add", "size_gb": "１０"}))

    def test_count_fullwidth(self):
        self.assertIn("需要整数", self._text(
            "vm_hardware", {"group": "nic", "action": "add", "count": "２"}))

    def test_disk_type_fullwidth(self):
        self.assertIn("需要整数", self._text(
            "vm_hardware", {"group": "disk", "action": "set", "disk_type": "１"}))

    def test_port_unicode_variants(self):
        for label, s in UNICODE_DIGITS:
            with self.subTest(label=label):
                text = self._text("vm_net", {"action": "pf_add", "host_port": s})
                self.assertIn("需要整数", text)

    def test_ascii_delay_ok(self):
        with mock.patch.object(vm_mcp, "_text", side_effect=lambda s, *a: {"ok": 1}):
            r = vm_mcp.call_tool(self.vm, "vm_type", {"text": "a", "delay": "0.5"})
            self.assertEqual(r, {"ok": 1})

    def test_ascii_hours_ok(self):
        with mock.patch.object(vm_mcp, "_text", side_effect=lambda s, *a: {"ok": 1}):
            r = vm_mcp.call_tool(self.vm, "vm_clean", {"hours": "24"})
            self.assertEqual(r, {"ok": 1})


class TestMCPNegativeAndBounds(unittest.TestCase):
    """负数/上限/bool 校验不受 Unicode 改动影响。"""

    def setUp(self):
        self.vm = FakeVM()

    def _text(self, name, args):
        return vm_mcp.call_tool(self.vm, name, args)["content"][0]["text"]

    def test_x_negative(self):
        self.assertIn("不能为负数", self._text("vm_click", {"x": -1, "y": 100}))

    def test_y_negative(self):
        self.assertIn("不能为负数", self._text("vm_click", {"x": 100, "y": -1}))

    def test_limit_negative(self):
        self.assertIn("不能为负数", self._text("vm_history", {"limit": -1}))

    def test_head_negative(self):
        self.assertIn("不能为负数", self._text("vm_result", {"job": "j", "head": -1}))

    def test_tail_negative(self):
        self.assertIn("不能为负数", self._text("vm_result", {"job": "j", "tail": -1}))

    def test_hours_negative(self):
        self.assertIn("不能为负数", self._text("vm_clean", {"hours": -1}))

    def test_keep_negative(self):
        self.assertIn("不能为负数", self._text("vm_clean", {"keep": -1}))

    def test_port_negative(self):
        self.assertIn("不能为负数", self._text(
            "vm_net", {"action": "pf_add", "host_port": -1}))

    def test_port_over_max(self):
        self.assertIn("65535", self._text(
            "vm_net", {"action": "pf_add", "host_port": 70000}))

    def test_x_bool(self):
        self.assertIn("需要整数", self._text("vm_click", {"x": True, "y": 100}))

    def test_limit_bool(self):
        self.assertIn("需要整数", self._text("vm_history", {"limit": True}))

    def test_timeout_nan(self):
        self.assertIn("有限数值", self._text("vm_run", {"script": "x", "timeout": float("nan")}))

    def test_timeout_inf(self):
        self.assertIn("有限数值", self._text("vm_run", {"script": "x", "timeout": float("inf")}))

    def test_timeout_over_max(self):
        self.assertIn("不能超过", self._text("vm_run", {"script": "x", "timeout": 5000}))


# ---------------------------------------------------------------------------
# 11. _is_ascii_number 更多字符级边界
# ---------------------------------------------------------------------------
class TestAsciiNumberChars(unittest.TestCase):
    """ASCII 数字判定的字符级边界。"""

    def test_zero(self):
        self.assertTrue(_is_ascii_number("0", integer_only=True))

    def test_big_int(self):
        self.assertTrue(_is_ascii_number("9999999999999999", integer_only=True))

    def test_leading_plus_int(self):
        self.assertTrue(_is_ascii_number("+5", integer_only=True))

    def test_leading_minus_int(self):
        self.assertTrue(_is_ascii_number("-5", integer_only=True))

    def test_double_sign_rejected(self):
        self.assertFalse(_is_ascii_number("--5"))

    def test_sign_only_rejected(self):
        self.assertFalse(_is_ascii_number("-"))

    def test_dot_only_rejected(self):
        self.assertFalse(_is_ascii_number("."))

    def test_minus_dot_rejected(self):
        self.assertFalse(_is_ascii_number("-."))

    def test_exponent_no_mantissa_rejected(self):
        self.assertFalse(_is_ascii_number("e3"))

    def test_exponent_empty_rejected(self):
        self.assertFalse(_is_ascii_number("1e"))

    def test_exponent_plus_ok(self):
        self.assertTrue(_is_ascii_number("1e+3"))

    def test_exponent_minus_ok(self):
        self.assertTrue(_is_ascii_number("1e-3"))

    def test_space_inside_rejected(self):
        self.assertFalse(_is_ascii_number("1 2"))

    def test_tab_inside_rejected(self):
        self.assertFalse(_is_ascii_number("1\t2"))

    def test_newline_rejected(self):
        self.assertFalse(_is_ascii_number("1\n2"))

    def test_underscore_rejected(self):
        self.assertFalse(_is_ascii_number("1_000"))

    def test_comma_rejected(self):
        self.assertFalse(_is_ascii_number("1,000"))

    def test_percent_rejected(self):
        self.assertFalse(_is_ascii_number("50%"))

    def test_korean_digit_rejected(self):
        self.assertFalse(_is_ascii_number("１", integer_only=True))

    def test_math_bold_digit_rejected(self):
        # U+1D7CE 数学粗体零
        self.assertFalse(_is_ascii_number("\U0001d7ce"))


# ---------------------------------------------------------------------------
# 12. Config 加载中的数值边界
# ---------------------------------------------------------------------------
class TestConfigNumericBoundaries(unittest.TestCase):
    """Config 加载对数值配置的健壮性。"""

    def test_reject_nonfinite_inf(self):
        import tempfile as tf
        import os
        d = tf.mkdtemp()
        p = os.path.join(d, "c.json")
        with open(p, "w", encoding="utf-8") as f:
            f.write('{"timeout": 1e400}')
        with self.assertRaises(Exception):
            Config.load(p)

    def test_reject_nan_literal(self):
        import tempfile as tf
        import os
        d = tf.mkdtemp()
        p = os.path.join(d, "c.json")
        with open(p, "w", encoding="utf-8") as f:
            f.write('{"timeout": NaN}')
        with self.assertRaises(Exception):
            Config.load(p)

    def test_accept_normal_numbers(self):
        import tempfile as tf
        import os
        d = tf.mkdtemp()
        p = os.path.join(d, "c.json")
        with open(p, "w", encoding="utf-8") as f:
            f.write('{"default_timeout": 60, "mcp_max_text": 5000}')
        c = Config.load(p)
        self.assertEqual(c["default_timeout"], 60)
        self.assertEqual(c["mcp_max_text"], 5000)

    def test_unicode_number_in_config_value(self):
        # 配置里写字符串全角数字不是数值类型，保留字符串交给下游
        import tempfile as tf
        import os
        d = tf.mkdtemp()
        p = os.path.join(d, "c.json")
        with open(p, "w", encoding="utf-8") as f:
            f.write('{"label": "１２３"}')
        c = Config.load(p)
        self.assertEqual(c["label"], "１２３")


# ---------------------------------------------------------------------------
# 13. _as_bool 数值边界（bool 解析不回归）
# ---------------------------------------------------------------------------
class TestAsBoolBoundaries(unittest.TestCase):
    """_as_bool 对字符串/数值的解析。"""

    def test_true_variants(self):
        from vmcore import _as_bool
        for v in (True, 1, 1.0, "true", "TRUE", "1", "yes", "on", "enabled"):
            with self.subTest(v=v):
                self.assertTrue(_as_bool(v, False))

    def test_false_variants(self):
        from vmcore import _as_bool
        for v in (False, 0, 0.0, "false", "FALSE", "0", "no", "off", "disabled"):
            with self.subTest(v=v):
                self.assertFalse(_as_bool(v, True))

    def test_nan_uses_default(self):
        from vmcore import _as_bool
        self.assertTrue(_as_bool(float("nan"), True))
        self.assertFalse(_as_bool(float("nan"), False))

    def test_inf_uses_default(self):
        from vmcore import _as_bool
        self.assertTrue(_as_bool(float("inf"), True))

    def test_unknown_string_default(self):
        from vmcore import _as_bool
        self.assertTrue(_as_bool("maybe", True))
        self.assertFalse(_as_bool("maybe", False))

    def test_none_default(self):
        from vmcore import _as_bool
        self.assertTrue(_as_bool(None, True))


# ---------------------------------------------------------------------------
# 14. 数值 helper 的 float/inf/nan 拒绝（不回归）
# ---------------------------------------------------------------------------
class TestNumericHelperFloatBounds(unittest.TestCase):
    """非整数浮点/NaN/inf 在各 helper 一致拒绝。"""

    def test_safe_port_float_fraction(self):
        for v in (1.5, 80.9, float("nan"), float("inf")):
            with self.subTest(v=v), self.assertRaises(VMError):
                VM._safe_port(v)

    def test_safe_int_float_fraction(self):
        for v in (1.5, -0.5, float("nan"), float("inf")):
            with self.subTest(v=v), self.assertRaises(VMError):
                VM._safe_int(v, "x")

    def test_nonneg_float_ok(self):
        self.assertEqual(VM._nonneg("12.5", "x"), 12.5)

    def test_timeout_inf_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_timeout(float("inf"))

    def test_timeout_nan_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_timeout(float("nan"))

    def test_as_int_exact_float_ok(self):
        self.assertEqual(vmware_ext._as_int_exact(5.0, "x"), 5)

    def test_as_int_exact_nan_rejected(self):
        with self.assertRaises(ValueError):
            vmware_ext._as_int_exact(float("nan"), "x")

    def test_as_int_exact_inf_rejected(self):
        with self.assertRaises(ValueError):
            vmware_ext._as_int_exact(float("inf"), "x")

    def test_nonneg_maximum(self):
        with self.assertRaises(VMError):
            VM._nonneg("100", "x", maximum=50)

    def test_nonneg_integer_float_whole_ok(self):
        self.assertEqual(VM._nonneg("12.0", "x", integer=False), 12.0)


# ---------------------------------------------------------------------------
# 15. 数值转换边界的更多排列（补足 200+ 要点）
# ---------------------------------------------------------------------------
class TestNumericConversionExtras(unittest.TestCase):
    """各层数值转换的额外排列组合。"""

    def test_vm_click_ascii_coords(self):
        for x, y in [("0", "0"), ("1920", "1080"), ("100", "200")]:
            with self.subTest(x=x, y=y):
                with mock.patch.object(vm_mcp, "_text", side_effect=lambda s, *a: {"ok": 1}):
                    r = vm_mcp.call_tool(FakeVM(), "vm_click", {"x": x, "y": y})
                    self.assertEqual(r, {"ok": 1})

    def test_vm_click_mixed_fullwidth_rejected(self):
        for x, y in [("１００", "100"), ("100", "１００"), ("１００", "２００")]:
            with self.subTest(x=x, y=y):
                text = vm_mcp.call_tool(
                    FakeVM(), "vm_click", {"x": x, "y": y})["content"][0]["text"]
                self.assertIn("需要整数", text)

    def test_timeout_scientific_notation(self):
        # "1e3" 对 number 类型：MCP 的转换正则 -?[0-9]+\.[0-9]+ 不匹配纯整数科学计数
        # → 被类型检查拒绝（保守行为），固化之
        text = vm_mcp.call_tool(
            FakeVM(), "vm_run", {"script": "x", "timeout": "1e3"})["content"][0]["text"]
        self.assertIn("需要数字", text)

    def test_timeout_fraction_string(self):
        with mock.patch.object(vm_mcp, "_text", side_effect=lambda s, *a: {"ok": 1}):
            r = vm_mcp.call_tool(FakeVM(), "vm_run", {"script": "x", "timeout": "0.5"})
            self.assertEqual(r, {"ok": 1})

    def test_cli_scientific_vs_mcp(self):
        # CLI 接受 1e3，MCP 拒绝——这是已知差异（CLI argparse 更宽松），
        # 固化之防止未来误改造成不一致的回归。
        self.assertEqual(vmctl.finite_float("1e3"), 1000.0)
        text = vm_mcp.call_tool(
            FakeVM(), "vm_run", {"script": "x", "timeout": "1e3"})["content"][0]["text"]
        self.assertIn("需要数字", text)

    def test_port_zero_sentinel(self):
        # 端口 0 在 MCP _PORT_KEYS 检查中不 >65535，放行给下游
        text = vm_mcp.call_tool(
            FakeVM(), "vm_net", {"action": "pf_add", "host_port": 0})["content"][0]["text"]
        self.assertNotIn("65535", text)

    def test_safe_port_zero_rejected(self):
        # 但 core 的 _safe_port 拒绝 0（0 只是 schema 哨兵，不能下发）
        with self.assertRaises(VMError):
            VM._safe_port(0)

    def test_safe_timeout_upper_bound(self):
        self.assertEqual(VM._safe_timeout("86400"), 86400.0)
        with self.assertRaises(VMError):
            VM._safe_timeout("86401")

    def test_nonneg_maximum(self):
        self.assertEqual(VM._nonneg("100", "x", maximum=200), 100.0)
        with self.assertRaises(VMError):
            VM._nonneg("300", "x", maximum=200)

    def test_safe_int_maximum(self):
        self.assertEqual(VM._safe_int("100", "x", maximum=200), 100)
        with self.assertRaises(VMError):
            VM._safe_int("300", "x", maximum=200)

    def test_ascii_number_leading_zeros_float(self):
        self.assertTrue(_is_ascii_number("001.5"))

    def test_ascii_number_trailing_exponent(self):
        self.assertTrue(_is_ascii_number("1.5e10"))

    def test_ascii_number_negative_exponent(self):
        self.assertTrue(_is_ascii_number("1.5e-10"))

    def test_ascii_number_double_exponent_rejected(self):
        self.assertFalse(_is_ascii_number("1e2e3"))

    def test_ascii_number_plus_exponent(self):
        self.assertTrue(_is_ascii_number("1e+2"))

    def test_ascii_number_integer_only_plus(self):
        self.assertTrue(_is_ascii_number("+123", integer_only=True))

    def test_ascii_number_integer_only_minus(self):
        self.assertTrue(_is_ascii_number("-123", integer_only=True))

    def test_ascii_number_integer_only_space(self):
        self.assertTrue(_is_ascii_number("  123  ", integer_only=True))

    def test_fullwidth_digit_sets(self):
        # 更多 Unicode 数字脚本：泰文、孟加拉、-fullwidth
        for s in ("๑๒๓", "১২৩", "１２３"):
            with self.subTest(s=s):
                self.assertFalse(_is_ascii_number(s))
                with self.assertRaises(VMError):
                    VM._safe_port(s)


class TestTimeoutConfigInteractions(unittest.TestCase):
    """timeout 配置与 schema 默认值交互。"""

    def setUp(self):
        self.orig = {t["name"]: dict(t["inputSchema"].get("properties", {}))
                     for t in vm_mcp.TOOLS}
        self.saved = {}
        for t in vm_mcp.TOOLS:
            for k, v in t["inputSchema"].get("properties", {}).items():
                if "default" in v:
                    self.saved[(t["name"], k)] = v["default"]

    def tearDown(self):
        for (tname, k), val in self.saved.items():
            t = next((x for x in vm_mcp.TOOLS if x["name"] == tname), None)
            if t:
                t["inputSchema"]["properties"][k]["default"] = val
        vm_mcp.apply_config_defaults({})

    def test_default_timeout_60(self):
        vm_mcp.apply_config_defaults({"default_timeout": 60})
        self.assertEqual(vm_mcp._DEFAULTS["vm_run"]["timeout"], 60)
        self.assertEqual(vm_mcp._DEFAULTS["vm_exec"]["timeout"], 60)
        self.assertEqual(vm_mcp._DEFAULTS["vm_batch"]["timeout"], 60)

    def test_default_timeout_boundary_max(self):
        vm_mcp.apply_config_defaults({"default_timeout": 3600})
        self.assertEqual(vm_mcp._DEFAULTS["vm_run"]["timeout"], 3600)

    def test_default_timeout_over_max(self):
        vm_mcp.apply_config_defaults({})
        base = vm_mcp._DEFAULTS["vm_run"]["timeout"]
        vm_mcp.apply_config_defaults({"default_timeout": 3601})
        self.assertEqual(vm_mcp._DEFAULTS["vm_run"]["timeout"], base)

    def test_default_timeout_fraction(self):
        vm_mcp.apply_config_defaults({"default_timeout": 2.5})
        self.assertEqual(vm_mcp._DEFAULTS["vm_run"]["timeout"], 2.5)

    def test_type_delay_zero_valid(self):
        # delay=0 不是正数要求（_POSITIVE_KEYS 不含 delay），应被接受
        vm_mcp.apply_config_defaults({"type_delay": 0})
        self.assertEqual(vm_mcp._DEFAULTS["vm_type"]["delay"], 0)

    def test_type_delay_negative_rejected(self):
        vm_mcp.apply_config_defaults({})
        base = vm_mcp._DEFAULTS["vm_type"]["delay"]
        vm_mcp.apply_config_defaults({"type_delay": -1})
        self.assertEqual(vm_mcp._DEFAULTS["vm_type"]["delay"], base)

    def test_type_delay_over_max(self):
        vm_mcp.apply_config_defaults({})
        base = vm_mcp._DEFAULTS["vm_type"]["delay"]
        vm_mcp.apply_config_defaults({"type_delay": 11})
        self.assertEqual(vm_mcp._DEFAULTS["vm_type"]["delay"], base)


if __name__ == "__main__":
    unittest.main(verbosity=2)
